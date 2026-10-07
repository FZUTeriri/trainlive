"""内存队列 + 优先级丢弃 + 批聚合（docs/02 §3.3/§3.5）。

**这是「绝不阻塞训练」的结构保证**：
- 训练线程只调用 `submit()` → `queue.put_nowait()`（微秒级），绝不碰 socket/磁盘；
- 所有序列化、gzip、落盘在 `Pipeline` 自己的 daemon writer 线程里做；
- 队列满按优先级丢弃并计数，**绝不 `put()` 阻塞**。

优先级（docs/02 §3.5）：
- **P0 不可丢**：run.register / run.finish / event(severity=error) / clock_skew / asset.register
- **P1 尽量不丢**：metrics（train/val）、heartbeat
- **P2 可丢**：hw.sample
- **P3 可丢**：debug / parser_miss 样本
"""

from __future__ import annotations

import queue
import threading
import time
from typing import Any, Callable, Optional

from .parser import json_dumps_strict

P0, P1, P2, P3 = 0, 1, 2, 3

PRIORITY_NAMES = {P0: "P0", P1: "P1", P2: "P2", P3: "P3"}

# 立即可发的流（不攒批）；其余按 max_records/max_wait 聚合
IMMEDIATE_STREAMS = ("run", "events", "asset", "dataset", "sys")

# 明确不可丢的记录类型（P0 队列满时也不许丢）
ANCHOR_TYPES = ("run.register", "run.finish")


class Counters:
    """线程安全计数器（心跳/FINISH 原样上报）。

    同时支持 `counters.inc(k)` 与 `counters[k] = v` / `counters.get(k)` 两种用法
    （WAL / 采集器 / 传输层都用 dict 风格）。
    """

    def __init__(self) -> None:
        self._d: dict = {}
        self._lock = threading.Lock()

    def inc(self, key: str, n: int = 1) -> None:
        with self._lock:
            self._d[key] = self._d.get(key, 0) + n

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            self._d[key] = value

    def get(self, key: str, default: Any = 0) -> Any:
        with self._lock:
            return self._d.get(key, default)

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._d)

    # --- dict 风格 ---
    def __getitem__(self, key: str) -> Any:
        return self.get(key, 0)

    def __setitem__(self, key: str, value: Any) -> None:
        self.set(key, value)

    def __contains__(self, key: str) -> bool:
        with self._lock:
            return key in self._d

    def keys(self):
        with self._lock:
            return list(self._d.keys())


def priority_for(record: dict) -> int:
    rtype = record.get("type")
    if rtype in ANCHOR_TYPES:
        return P0
    if rtype == "event":
        return P0 if record.get("severity") in ("error", "warn") else P3
    if rtype == "asset.register":
        return P0
    if rtype in ("run.heartbeat",):
        return P1
    if rtype == "metrics":
        return P1
    if rtype == "hw.sample":
        return P2
    if rtype == "sys.snapshot":
        return P1
    return P2


class Pipeline:
    def __init__(
        self,
        *,
        wal: Any,
        counters: Counters,
        logger: Any,
        session_id: str,
        node_id: str,
        clock_provider: Optional[Callable[[], dict]] = None,
        replay_provider: Optional[Callable[[], bool]] = None,
        metric_max_records: int = 20,
        metric_max_wait_s: float = 2.0,
        hw_max_records: int = 8,
        hw_max_wait_s: float = 5.0,
        max_batch_records: int = 1000,
        max_batch_bytes: int = 1024 * 1024,
        queue_sizes: Optional[dict] = None,
        tick_s: float = 0.1,
        role: str = "sidecar",
        local_rank: Optional[int] = None,
        hostname: Optional[str] = None,
        client_version: str = "0.1.0",
        on_batch: Optional[Callable[[str, dict], None]] = None,
    ):
        self.wal = wal
        self.counters = counters
        self.logger = logger
        self.session_id = session_id
        self.node_id = node_id
        self.clock_provider = clock_provider or (lambda: {})
        self.replay_provider = replay_provider or (lambda: False)
        self.metric_max_records = max(1, int(metric_max_records))
        self.metric_max_wait_s = max(0.05, float(metric_max_wait_s))
        self.hw_max_records = max(1, int(hw_max_records))
        self.hw_max_wait_s = max(0.05, float(hw_max_wait_s))
        self.max_batch_records = max(1, int(max_batch_records))
        self.max_batch_bytes = max(4096, int(max_batch_bytes))
        self.tick_s = max(0.02, float(tick_s))
        self.role = role
        self.local_rank = local_rank
        self.hostname = hostname
        self.client_version = client_version
        self.on_batch = on_batch

        sizes = queue_sizes or {}
        self.queues = {
            P0: queue.Queue(maxsize=int(sizes.get(P0, 512))),
            P1: queue.Queue(maxsize=int(sizes.get(P1, 2000))),
            P2: queue.Queue(maxsize=int(sizes.get(P2, 1000))),
            P3: queue.Queue(maxsize=int(sizes.get(P3, 256))),
        }
        self._seq: dict = {}
        self._seq_lock = threading.Lock()
        self._groups: dict = {}           # stream -> list[record]
        self._group_first_ts: dict = {}
        self._stop = threading.Event()
        self._lock = threading.RLock()      # 保护 _groups：writer 线程与 flush() 会并发
        self._thread: Optional[threading.Thread] = None
        self._wake = threading.Event()
        self._drop_notice_pending = 0
        self._last_notice_ts = 0.0
        self._started_at = time.time()

    # ------------------------------------------------------------------
    # 调用方路径（必须极快）
    # ------------------------------------------------------------------
    def next_seq(self, stream: str) -> int:
        with self._seq_lock:
            n = self._seq.get(stream, 0) + 1
            self._seq[stream] = n
            return n

    def seq_watermark(self) -> dict:
        with self._seq_lock:
            return dict(self._seq)

    def submit(self, record: dict, priority: Optional[int] = None) -> bool:
        """入队。永不阻塞、永不抛异常。返回 False 表示被丢弃。"""
        prio = priority_for(record) if priority is None else int(priority)
        q = self.queues.get(prio)
        if q is None:
            q = self.queues[P2]
            prio = P2
        try:
            q.put_nowait(record)
        except queue.Full:
            if prio == P0:
                return self._evict_and_put(q, record)
            self._count_drop(prio, 1)
            return False
        except Exception:
            self._count_drop(prio, 1)
            return False
        self.counters.inc("records_enqueued_total")
        if self._wake is not None:
            self._wake.set()
        return True

    def _evict_and_put(self, q: queue.Queue, record: dict) -> bool:
        """P0 队列满：优先淘汰最老的「非锚点」记录（锚点 = run.register/finish）。"""
        victim = None
        try:
            items = []
            while True:
                try:
                    items.append(q.get_nowait())
                except queue.Empty:
                    break
            for i, it in enumerate(items):
                if it.get("type") not in ANCHOR_TYPES:
                    victim = items.pop(i)
                    break
            if victim is None and items:
                victim = items.pop(0)           # 极端情况（全锚点）：丢最老
                self.counters.inc("p0_anchor_evicted_total")
            for it in items:
                try:
                    q.put_nowait(it)
                except queue.Full:
                    pass
            q.put_nowait(record)
        except Exception:
            self._count_drop(P0, 1)
            return False
        if victim is not None:
            self._count_drop(P0, 1)
            if self.logger:
                self.logger.warn("P0 队列满：淘汰最老非锚点记录 %s" % victim.get("type"))
        return True

    def _count_drop(self, prio: int, n: int) -> None:
        self.counters.inc("records_dropped_total", n)
        self.counters.inc("queue_full_dropped_total", n)
        self.counters.inc("queue_full_%s" % PRIORITY_NAMES.get(prio, "P?").lower(), n)
        self._drop_notice_pending += n

    # ------------------------------------------------------------------
    # writer 线程
    # ------------------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="trainlive-writer",
                                        daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._drain()
                self._maybe_flush(force=False)
                self._emit_drop_notice()
                self._check_quota()
            except Exception as exc:                  # noqa: BLE001
                self.counters.inc("writer_errors_total")
                if self.logger:
                    self.logger.warn("writer 线程异常（已忽略）: %s: %s"
                                     % (type(exc).__name__, exc))
            self._wake.wait(self.tick_s)
            self._wake.clear()
        # 收尾：把剩下的全部落 WAL
        try:
            self._drain()
            self._maybe_flush(force=True)
        except Exception:
            pass

    def _drain(self) -> None:
        got = 0
        with self._lock:
            self._drain_locked()
        return

    def _drain_locked(self) -> None:
        got = 0
        for _prio, q in self.queues.items():
            while True:
                try:
                    rec = q.get_nowait()
                except queue.Empty:
                    break
                except Exception:
                    break
                got += 1
                stream = rec.get("stream") or ("run" if rec.get("type", "").startswith("run.")
                                               else "events")
                self._groups.setdefault(stream, []).append(rec)
                self._group_first_ts.setdefault(stream, time.time())
        if got:
            self._wake.set()

    def _limits(self, stream: str) -> tuple:
        if stream in ("train", "val"):
            return self.metric_max_records, self.metric_max_wait_s
        if stream == "hw":
            return self.hw_max_records, self.hw_max_wait_s
        if stream in IMMEDIATE_STREAMS:
            return 1, 0.0
        return 10, 2.0

    def _maybe_flush(self, force: bool) -> int:
        with self._lock:
            return self._maybe_flush_locked(force)

    def _maybe_flush_locked(self, force: bool) -> int:
        wrote = 0
        for stream in list(self._groups.keys()):
            recs = self._groups.get(stream) or []
            if not recs:
                self._groups.pop(stream, None)
                self._group_first_ts.pop(stream, None)
                continue
            max_records, max_wait = self._limits(stream)
            age = time.time() - self._group_first_ts.get(stream, time.time())
            if force or len(recs) >= max_records or age >= max_wait:
                if self._flush_group(stream):
                    wrote += 1
        return wrote

    def _flush_group(self, stream: str) -> bool:
        recs = self._groups.get(stream) or []
        if not recs:
            return False
        # 按「流自身的批上限」与「服务端硬限」切批（服务端 1000 条 / 1 MiB）
        stream_limit, _wait = self._limits(stream)
        chunk_limit = max(1, min(int(stream_limit), self.max_batch_records))
        chunk: list = []
        wrote_any = False
        for rec in recs:
            chunk.append(rec)
            blob_probe = json_dumps_strict({"records": chunk})
            if len(chunk) >= chunk_limit or len(blob_probe) > self.max_batch_bytes:
                self._write_one(stream, chunk)
                wrote_any = True
                chunk = []
        if chunk:
            self._write_one(stream, chunk)
            wrote_any = True
        self._groups[stream] = []
        self._group_first_ts.pop(stream, None)
        return wrote_any

    def _write_one(self, stream: str, recs: list) -> Optional[str]:
        from .records import envelope            # 局部导入避免环
        # --- 客户端预检：服务端是"整批拒绝"语义，一条毒丸会带走同批所有好数据 ---
        recs, rejected = _preflight_filter(recs, self.counters, self.logger)
        if not recs:
            return None
        seqs = [int(r.get("seq", 0)) for r in recs]
        batch_id = None
        try:
            env = envelope(
                session_id=self.session_id,
                node_id=self.node_id,
                stream=stream,
                records=recs,
                seq_lo=min(seqs) if seqs else 0,
                seq_hi=max(seqs) if seqs else 0,
                clock=self.clock_provider(),
                role=self.role,
                local_rank=self.local_rank,
                hostname=self.hostname,
                is_replay=bool(self.replay_provider()),
                client_version=self.client_version,
            )
            batch_id = env["batch_id"]
            blob = json_dumps_strict(env)
            payload = _gzip(blob)
        except Exception as exc:                      # noqa: BLE001
            self.counters.inc("serialize_errors_total")
            if self.logger:
                self.logger.warn("批次序列化失败（已丢弃该批）: %s: %s"
                                 % (type(exc).__name__, exc))
            return None
        path = None
        try:
            path = self.wal.write_batch(stream, min(seqs) if seqs else 0, batch_id, payload)
        except Exception:
            path = None
        if path is None:
            self.counters.inc("buffer_write_fail_total")
            self._spill_append(env)
            return None
        self.counters.inc("batches_written_total")
        self.counters.inc("records_written_total", len(recs))
        if self.logger:
            self.logger.debug("批落 WAL: stream=%s records=%d bytes=%d seq=%d..%d "
                              "batch_id=%s replay=%s"
                              % (stream, len(recs), len(payload),
                                 min(seqs) if seqs else 0, max(seqs) if seqs else 0,
                                 batch_id, env.get("is_replay")))
        if self.on_batch:
            try:
                self.on_batch(stream, {"batch_id": batch_id, "records": len(recs),
                                       "bytes": len(payload), "path": path})
            except Exception:
                pass
        return path

    # --- WAL 写失败时的内存兜底（有界，不清空则不丢）---
    def _spill_append(self, env: dict) -> None:
        spill = getattr(self, "_spill", None)
        if spill is None:
            spill = []
            self._spill = spill
        if len(spill) >= 64:
            spill.pop(0)
            self.counters.inc("spill_dropped_total")
        spill.append(env)

    def _check_quota(self) -> None:
        try:
            if self.wal is not None:
                self.wal.enforce_quota()
        except Exception:
            pass

    # --- 丢弃留痕：合并成一条 P0 事件（docs/02 §3.5）---
    def _emit_drop_notice(self) -> None:
        n = self._drop_notice_pending
        if not n:
            return
        now = time.time()
        if now - self._last_notice_ts < 5.0:
            return
        self._drop_notice_pending = 0
        self._last_notice_ts = now
        try:
            from .records import event as event_record
            rec = event_record(
                seq=self.next_seq("events"),
                kind="client.buffer_dropped",
                severity="warn",
                payload={"count": n, "reason": "queue_full",
                         "stream": "mixed", "oldest_ts": None},
                message="内存队列满，已按优先级丢弃 %d 条记录" % n,
            )
            self.queues[P0].put_nowait(rec)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 收尾
    # ------------------------------------------------------------------
    def pending_records(self) -> int:
        with self._lock:
            groups = sum(len(v) for v in self._groups.values())
        return groups + sum(q.qsize() for q in self.queues.values())

    def flush(self, timeout_s: float = 2.0, force: bool = True) -> bool:
        """把内存队列全部落 WAL（**只写盘，不发送**）。返回是否清空。"""
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        self._wake.set()
        while time.monotonic() < deadline:
            try:
                with self._lock:
                    self._drain_locked()
                    self._maybe_flush_locked(force=True)
            except Exception:
                pass
            if self.pending_records() == 0:
                return True
            time.sleep(0.01)
        return self.pending_records() == 0

    def stop(self, timeout_s: float = 2.0) -> bool:
        self._stop.set()
        self._wake.set()
        t = self._thread
        if t is not None:
            t.join(timeout=max(0.0, float(timeout_s)))
        return not (t is not None and t.is_alive())


def _preflight_filter(recs: list, counters: "Counters", logger: Any) -> tuple:
    """过滤掉服务端一定会拒的记录（只计数+告警，不让它进批）。

    返回 (合格记录, 被拒列表)。异常全部吞掉：预检本身绝不能成为故障点。
    """
    try:
        from . import preflight
    except Exception:
        return recs, []
    good: list = []
    bad: list = []
    for rec in recs:
        ok, reason = preflight.check(rec)
        if ok:
            good.append(rec)
        else:
            bad.append({"type": rec.get("type"), "reason": reason,
                        "record_id": rec.get("record_id")})
    if bad:
        counters.inc("preflight_rejected_total", len(bad))
        for item in bad:
            counters.inc("preflight_rejected_%s" % str(item["type"]).replace(".", "_"))
        if logger:
            for item in bad[:5]:
                logger.warn("预检拒绝记录（不入批，避免整批 400）：type=%s reason=%s id=%s"
                            % (item["type"], item["reason"], item["record_id"]))
    return good, bad


def _gzip(blob: bytes, level: int = 6) -> bytes:
    import gzip as _g
    return _g.compress(blob, compresslevel=level)
