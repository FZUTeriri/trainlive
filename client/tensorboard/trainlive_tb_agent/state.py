import os
import sqlite3
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sources (key TEXT PRIMARY KEY, cutoff INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, project TEXT NOT NULL, name TEXT NOT NULL,
    started INTEGER NOT NULL, session TEXT NOT NULL, remote_id TEXT
);
CREATE TABLE IF NOT EXISTS streams (
    run TEXT NOT NULL, stream TEXT NOT NULL, seq INTEGER NOT NULL, PRIMARY KEY (run, stream)
);
CREATE TABLE IF NOT EXISTS files (id TEXT PRIMARY KEY, offset INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS pending (
    id INTEGER PRIMARY KEY, run TEXT NOT NULL, seq_hi INTEGER NOT NULL, payload BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS pending_run ON pending (run, id);
CREATE TABLE IF NOT EXISTS rejected (
    id INTEGER PRIMARY KEY, run TEXT NOT NULL, payload BLOB NOT NULL, details BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS launches (
    run TEXT PRIMARY KEY, source TEXT NOT NULL, relative TEXT NOT NULL,
    finished INTEGER, status TEXT, exit_code INTEGER, queued INTEGER NOT NULL DEFAULT 0
);
"""


@contextmanager
def lock_state(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(path.suffix + ".lock").open("ab+") as lock:
        if os.name == "nt":
            import msvcrt
            if not lock.tell():
                lock.write(b"\0")
                lock.flush()
            lock.seek(0)
            acquire = lambda: msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            acquire = lambda: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            acquire()
        except OSError as error:
            raise ValueError(f"state is locked by another agent: {path}") from error
        yield


@contextmanager
def open_state(config):
    with lock_state(config.state):
        with connect_state(config) as db:
            yield db


@contextmanager
def connect_state(config):
    config.state.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(config.state, timeout=15)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        db.executescript(SCHEMA)
        with db:
            for key, value in (("endpoint", config.endpoint), ("node_id", config.node_id)):
                db.execute("INSERT OR IGNORE INTO settings VALUES (?, ?)", (key, value))
                saved = db.execute("SELECT value FROM settings WHERE name=?", (key,)).fetchone()[0]
                if saved != value:
                    raise ValueError(f"state belongs to a different {key}; set a new state path")
        yield db
    finally:
        db.close()
