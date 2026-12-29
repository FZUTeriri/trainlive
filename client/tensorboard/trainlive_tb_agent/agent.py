import hashlib
import logging
import os
import time
from collections import defaultdict
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5

from google.protobuf.message import DecodeError
from tensorboard.compat.proto.event_pb2 import Event

from .events import read_record, scalar_values
from .protocol import TrainLiveError, envelope, json_bytes, record

LOG = logging.getLogger(__name__)
RECORDS_PER_FILE = 128
RECORDS_PER_BATCH = 64
BATCH_BYTES = 256 * 1024


def run_id(config, source, relative):
    return str(uuid5(NAMESPACE_URL, json_bytes([
        "trainlive-tb", config.node_id, source.project, source.name, relative.as_posix(),
    ]).decode("utf-8")))


def discover(source):
    if not source.root.is_dir():
        raise ValueError(f"log root is not a directory: {source.root}")
    found = defaultdict(list)

    def fail(error):
        raise error

    for directory, folders, filenames in os.walk(source.root, onerror=fail):
        folder = Path(directory)
        relative = folder.relative_to(source.root)
        if len(relative.parts) < source.run_depth:
            continue
        run = Path(*relative.parts[:source.run_depth])
        for name in filenames:
            path = folder / name
            if name.startswith("events.out.tfevents.") and not path.is_symlink() and path.is_file():
                found[run].append(path)
    return {run: sorted(paths, key=lambda path: (path.name, path)) for run, paths in sorted(found.items())}


def event_rows(event, cutoff):
    if not 1_600_000_000 <= event.wall_time < 253_402_300_799 or event.step < 0:
        return
    ms = int(event.wall_time * 1000)
    if ms < cutoff:
        return
    streams = defaultdict(dict)
    for _, tag, value in scalar_values(event):
        stream = "val" if tag.startswith("val/") else "train"
        streams[stream][tag] = value
    for stream, values in streams.items():
        items = list(values.items())
        for start in range(0, len(items), 16):
            yield stream, event.step, ms, dict(items[start:start + 16])


class Agent:
    def __init__(self, config, db, api):
        self.config = config
        self.db = db
        self.api = api
        self.capabilities_checked = False
        self.retry_at = 0.0
        self.retry_delay = 1
        self.blocked = {}

    def cutoff(self, source):
        if source.history == "all":
            return 0
        key = json_bytes([source.name, source.project]).decode("utf-8")
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO sources VALUES (?, ?)", (key, time.time_ns() // 1_000_000))
        return self.db.execute("SELECT cutoff FROM sources WHERE key=?", (key,)).fetchone()[0]

    def queued_bytes(self):
        return self.db.execute("SELECT COALESCE(SUM(length(payload)), 0) FROM pending").fetchone()[0]

    def scan(self):
        finished = self.db.execute("SELECT * FROM launches WHERE finished IS NOT NULL AND queued=0").fetchall()
        available = self.config.max_queue_bytes - self.queued_bytes()
        for source in self.config.sources:
            try:
                found = discover(source)
                cutoff = self.cutoff(source)
            except (OSError, ValueError) as error:
                LOG.error("Cannot discover %s: %s", source.name, error)
                continue
            incomplete = set()
            for relative, paths in found.items():
                for path in paths:
                    if available <= 0:
                        incomplete.add(relative)
                        break
                    try:
                        more, added = self.capture(source, relative, path, cutoff, available)
                        available -= added or 0
                        if more:
                            incomplete.add(relative)
                            break
                    except (OSError, DecodeError, ValueError, KeyError, OverflowError) as error:
                        incomplete.add(relative)
                        LOG.error("Cannot read %s: %s", path, error)
            for item in finished:
                relative = Path(item["relative"])
                if item["source"] != source.name or relative in incomplete:
                    continue
                if item["run"] != run_id(self.config, source, relative):
                    continue
                with self.db:
                    self.stage_lifecycle(item["run"], "run.finish", item["finished"],
                                         status=item["status"], finished_at_unix_ms=item["finished"],
                                         exit_code=item["exit_code"])
                    self.db.execute("UPDATE launches SET queued=1 WHERE run=?", (item["run"],))

    def capture(self, source, relative, path, cutoff, available, stop=None):
        key = run_id(self.config, source, relative)
        with path.open("rb") as stream:
            stat = os.fstat(stream.fileno())
            first = read_record(stream)
            if first is None:
                return False, 0
            file_id = hashlib.sha256(json_bytes([
                key, path.relative_to(source.root).as_posix(), stat.st_dev, stat.st_ino,
                hashlib.sha256(first).hexdigest(),
            ])).hexdigest()
            saved = self.db.execute("SELECT offset FROM files WHERE id=?", (file_id,)).fetchone()
            offset = saved[0] if saved and saved[0] <= stat.st_size else 0
            stream.seek(offset)
            end = offset
            rows = []
            more = True
            for _ in range(RECORDS_PER_FILE):
                if stop is not None and end >= stop:
                    more = False
                    break
                payload = read_record(stream)
                if payload is None or (stop is not None and stream.tell() > stop):
                    more = False
                    break
                rows.extend(event_rows(Event.FromString(payload), cutoff))
                end = stream.tell()

        if end == offset:
            return False, 0
        name = relative.as_posix() if relative.parts else source.root.name
        with self.db:
            added = self.stage_rows(key, source.project, name, rows) if rows else 0
            if added > available:
                self.db.rollback()
                if available == self.config.max_queue_bytes:
                    raise ValueError("one capture exceeds max_queue_bytes; increase the queue limit")
                return True, None
            self.db.execute("INSERT OR REPLACE INTO files VALUES (?, ?)", (file_id, end))
        return more, added

    def stage_rows(self, key, project, name, rows):
        self.db.execute("INSERT OR IGNORE INTO runs (id, project, name, started, session) VALUES (?, ?, ?, ?, ?)",
                        (key, project, name, min(row[2] for row in rows), str(uuid4())))
        session = self.db.execute("SELECT session FROM runs WHERE id=?", (key,)).fetchone()[0]
        by_stream = defaultdict(list)
        for stream, step, ms, values in rows:
            by_stream[stream].append((step, ms, values))

        total = 0
        for stream, items in by_stream.items():
            saved = self.db.execute("SELECT seq FROM streams WHERE run=? AND stream=?", (key, stream)).fetchone()
            seq = saved[0] if saved else 0
            records, size = [], 0
            for step, ms, values in items:
                seq += 1
                metric = record("metrics", seq, ms, stream=stream, step=step, values=values)
                encoded_size = len(json_bytes(metric)) + 1
                if records and (len(records) == RECORDS_PER_BATCH or size + encoded_size > BATCH_BYTES - 2048):
                    total += self.stage_batch(key, session, stream, records)
                    records, size = [], 0
                records.append(metric)
                size += encoded_size
            total += self.stage_batch(key, session, stream, records)
            self.db.execute("INSERT OR REPLACE INTO streams VALUES (?, ?, ?)", (key, stream, seq))
        return total

    def stage_batch(self, key, session, stream, records):
        batch = json_bytes(envelope(self.config.node_id, session, stream, records))
        self.db.execute("INSERT INTO pending (run, seq_hi, payload) VALUES (?, ?, ?)",
                        (key, records[-1]["seq"], batch))
        return len(batch)

    def stage_lifecycle(self, key, kind, ms, **fields):
        session = self.db.execute("SELECT session FROM runs WHERE id=?", (key,)).fetchone()[0]
        self.db.execute("INSERT OR IGNORE INTO streams VALUES (?, 'run', 0)", (key,))
        self.db.execute("UPDATE streams SET seq=seq+1 WHERE run=? AND stream='run'", (key,))
        seq = self.db.execute("SELECT seq FROM streams WHERE run=? AND stream='run'", (key,)).fetchone()[0]
        self.stage_batch(key, session, "run", [record(kind, seq, ms, **fields)])

    def drain(self, only=None, limit=16, strict=False):
        now = time.monotonic()
        if not strict and now < self.retry_at:
            return
        items = self.db.execute("SELECT id, run FROM pending WHERE (? IS NULL OR run=?) ORDER BY id",
                                (only, only)).fetchall()
        sent = 0
        for batch_id, key in items:
            if not strict and now < self.blocked.get(key, 0):
                continue
            item = self.db.execute("""
                SELECT pending.*, runs.project, runs.name, runs.started, runs.remote_id
                FROM pending JOIN runs ON pending.run=runs.id WHERE pending.id=?
            """, (batch_id,)).fetchone()
            try:
                if not self.capabilities_checked:
                    self.api.capabilities()
                    self.capabilities_checked = True
                remote_id = item["remote_id"]
                if not remote_id:
                    run = dict(item)
                    run["id"] = key
                    remote_id = self.api.register(run)
                    with self.db:
                        self.db.execute("UPDATE runs SET remote_id=? WHERE id=?", (remote_id, key))
                rejected = self.api.send(remote_id, item["payload"], item["seq_hi"])
            except (TrainLiveError, OSError, ValueError) as error:
                if strict:
                    raise
                LOG.warning("Upload pending for %s: %s", item["name"], error)
                if isinstance(error, TrainLiveError) and error.status in (400, 404, 413, 422):
                    self.blocked[key] = now + 30
                    continue
                self.retry_at = time.monotonic() + self.retry_delay
                self.retry_delay = min(self.retry_delay * 2, 30)
                break
            with self.db:
                if rejected:
                    self.db.execute("INSERT INTO rejected (run, payload, details) VALUES (?, ?, ?)",
                                    (key, item["payload"], json_bytes(rejected)))
                    LOG.error("TrainLive rejected %d record(s) for %s; saved in state", len(rejected), item["name"])
                self.db.execute("DELETE FROM pending WHERE id=?", (item["id"],))
            self.retry_delay = 1
            sent += 1
            if sent == limit:
                break
        if strict and self.db.execute("SELECT 1 FROM rejected WHERE run=? LIMIT 1", (only,)).fetchone():
            raise TrainLiveError("TrainLive rejected some records; see the rejected table in the state database")

    def backfill(self, source, relative):
        files = discover(source).get(relative)
        if not files:
            raise ValueError(f"no TensorBoard event files found for {relative}")
        snapshot = [(path, path.stat().st_size) for path in files]
        key = run_id(self.config, source, relative)
        for path, size in snapshot:
            more = True
            while more:
                self.drain(only=key, limit=None, strict=True)
                available = self.config.max_queue_bytes - self.queued_bytes()
                more, added = self.capture(source, relative, path, 0, available, stop=size)
                if added is None:
                    raise ValueError("queue limit reached; drain other runs with the run command first")
        self.drain(only=key, limit=None, strict=True)
        result = self.db.execute("SELECT remote_id FROM runs WHERE id=?", (key,)).fetchone()
        return result[0] if result else None
