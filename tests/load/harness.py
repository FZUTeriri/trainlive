"""tests/load 公共脚手架：真实 uvicorn 子进程 + 真实 HTTP 并发 + PG 观测。

设计原则（与 tests/server 一致）：
- **不用 TestClient 做压测**：它在同一个进程里跑 portal，测不出真实 HTTP/连接池/线程池行为。
  这里起一个真实 `uvicorn` 子进程，客户端用 `httpx` 连接池，走 TCP。
- **不用 SQLite**：保留演练要用 `pg_total_relation_size` / `pg_stat_user_tables` / `pg_locks`。
- 采集的时间戳是**客户端观测到的端到端耗时**（含 HTTP），因为要回答的是"UI 会不会被拖慢"。
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

import httpx
import psycopg
from psycopg.rows import dict_row

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVER_DIR = REPO_ROOT / "server"

DEFAULT_DSN = "postgresql://trainlive:trainlive@127.0.0.1:15432/trainlive"

# ---------------------------------------------------------------------------
# 通道模型（docs/03 §2 F3 v1.1 的三级通道）
# ---------------------------------------------------------------------------
T1_FIELDS = ("temp_celsius", "power_watts", "hbm_used_mb", "hbm_total_mb", "hbm_used_pct",
             "health", "bus_id", "npu_id", "chip_id")
T2_FIELDS = ("util_pct", "aicore_pct", "hbm_bw_pct")
T3_FIELDS = ("aivector_pct", "ctrlcpu_pct")

CHANNEL_INTERVAL_S = {"T1": 5.0, "T2": 12.0, "T3": 600.0}
STEP_SECONDS = 45.0
METRIC_KEYS = ("train/loss", "train/lr", "train/grad_norm", "train/iteration_time_ms",
               "train/consumed_samples", "train/global_batch_size", "val/loss")


def dsn() -> str:
    return os.environ.get("TRAINLIVE_TEST_DSN", DEFAULT_DSN)


# ---------------------------------------------------------------------------
# 统计
# ---------------------------------------------------------------------------
def percentile(values: Sequence[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * q
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    frac = position - low
    return ordered[low] * (1 - frac) + ordered[high] * frac


class LatencyRecorder:
    """线程安全的分组延迟记录器（秒）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._data: dict[str, list[float]] = {}
        self._errors: dict[str, int] = {}

    def add(self, name: str, seconds: float, ok: bool = True) -> None:
        with self._lock:
            if ok:
                self._data.setdefault(name, []).append(seconds)
            else:
                self._errors[name] = self._errors.get(name, 0) + 1

    def merge(self, other: "LatencyRecorder") -> None:
        with other._lock:
            for name, values in other._data.items():
                self._data.setdefault(name, []).extend(values)
            for name, count in other._errors.items():
                self._errors[name] = self._errors.get(name, 0) + count

    def summary(self, name: str) -> dict:
        values = self._data.get(name, [])
        return {
            "n": len(values),
            "errors": self._errors.get(name, 0),
            "p50_ms": round(1000 * percentile(values, 0.50), 2) if values else None,
            "p95_ms": round(1000 * percentile(values, 0.95), 2) if values else None,
            "p99_ms": round(1000 * percentile(values, 0.99), 2) if values else None,
            "max_ms": round(1000 * max(values), 2) if values else None,
            "mean_ms": round(1000 * statistics.fmean(values), 2) if values else None,
        }

    def summary_all(self) -> dict[str, dict]:
        names = sorted(set(self._data) | set(self._errors))
        return {name: self.summary(name) for name in names}


class Counter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.values: dict[str, float] = {}

    def add(self, key: str, value: float = 1) -> None:
        with self._lock:
            self.values[key] = self.values.get(key, 0) + value

    def get(self, key: str, default: float = 0) -> float:
        with self._lock:
            return self.values.get(key, default)

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self.values)


# ---------------------------------------------------------------------------
# 真实服务进程
# ---------------------------------------------------------------------------
class ServerProcess:
    """在子进程里起真实 uvicorn（走 TCP，不是 TestClient）。"""

    def __init__(self, port: int = 18002, host: str = "127.0.0.1",
                 dsn_value: str | None = None, workers: int = 1):
        self.port = port
        self.host = host
        self.dsn_value = dsn_value or dsn()
        self.workers = max(1, int(workers))
        self.proc: subprocess.Popen | None = None
        self.log_path = Path(f"/tmp/trainlive-load-uvicorn-{port}.log")

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self, timeout_s: float = 30.0) -> "ServerProcess":
        env = dict(os.environ)
        env["TRAINLIVE_DB_DSN"] = self.dsn_value
        env["PYTHONPATH"] = str(SERVER_DIR)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        log = open(self.log_path, "wb")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app",
             "--host", self.host, "--port", str(self.port),
             "--workers", str(self.workers), "--log-level", "warning"],
            cwd=str(SERVER_DIR), env=env, stdout=log, stderr=subprocess.STDOUT,
        )
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            try:
                response = httpx.get(f"{self.base_url}/healthz", timeout=2.0)
                if response.status_code == 200 and response.json().get("ok"):
                    return self
            except Exception:
                time.sleep(0.2)
        raise RuntimeError(f"uvicorn 未在 {timeout_s}s 内就绪；日志见 {self.log_path}")

    def tail_log(self, lines: int = 40) -> list[str]:
        """服务端日志尾部（慢请求 / 连接池等待 / 异常都在这里）。"""
        try:
            content = self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        return content[-lines:]

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:  # pragma: no cover
                self.proc.kill()

    def __enter__(self) -> "ServerProcess":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()


# ---------------------------------------------------------------------------
# HTTP 客户端
# ---------------------------------------------------------------------------
class Api:
    def __init__(self, base_url: str, token: str | None = None, timeout: float = 20.0):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self.client = httpx.Client(base_url=base_url, headers=headers, timeout=timeout,
                                   limits=httpx.Limits(max_connections=16,
                                                       max_keepalive_connections=16))

    @classmethod
    def for_node(cls, base_url: str, node: dict, timeout: float = 20.0) -> "Api":
        """节点身份的客户端（上报类端点必须用 Bearer token）。"""
        return cls(base_url, token=node["token"], timeout=timeout)

    def close(self) -> None:
        self.client.close()

    def post(self, path: str, body: dict, recorder: LatencyRecorder | None = None,
             name: str | None = None) -> tuple[int, dict]:
        started = time.perf_counter()
        ok = True
        try:
            response = self.client.post(path, json=body)
            code = response.status_code
            payload = response.json() if response.headers.get(
                "content-type", "").startswith("application/json") else {}
        except Exception as exc:  # noqa: BLE001
            code, payload, ok = 0, {"error": str(exc)}, False
        if recorder is not None:
            recorder.add(name or f"POST {path}", time.perf_counter() - started, ok and code < 400)
        return code, payload

    def get(self, path: str, params: dict | None = None,
            recorder: LatencyRecorder | None = None, name: str | None = None) -> tuple[int, dict]:
        started = time.perf_counter()
        ok = True
        try:
            response = self.client.get(path, params=params)
            code = response.status_code
            payload = response.json() if response.headers.get(
                "content-type", "").startswith("application/json") else {}
        except Exception as exc:  # noqa: BLE001
            code, payload, ok = 0, {"error": str(exc)}, False
        if recorder is not None:
            recorder.add(name or f"GET {path}", time.perf_counter() - started, ok and code < 400)
        return code, payload


# ---------------------------------------------------------------------------
# 数据工厂（与客户端上报语义一致）
# ---------------------------------------------------------------------------
def new_id() -> str:
    return str(uuid.uuid4())


def make_node(api: Api, admin_token: str, node_id: str, *, cards: int, hostname: str = "") -> dict:
    client = httpx.Client(base_url=str(api.client.base_url), timeout=20)
    response = client.post("/api/v1/nodes", json={"node_id": node_id, "hostname": hostname or node_id},
                           headers={"X-TL-Admin-Token": admin_token})
    client.close()
    if response.status_code != 200:
        raise RuntimeError(f"create node {node_id} failed: {response.status_code} {response.text}")
    token = response.json()["token"]
    return {"node_id": node_id, "token": token, "cards": cards}


def make_run(api: Api, node: dict, *, project: str, run_name: str, total_steps: int,
             hw_interval_s: float = 5.0) -> dict:
    """注册 run。**必须用节点自己的 Bearer token**（A2 是上报类端点，不认 X-TL-User）。"""
    body = {
        "type": "run.register", "record_id": new_id(), "seq": 1,
        "ts": iso_now(), "ts_unix_ms": now_ms(), "mono_ns": 1,
        "client_run_id": run_name, "run_name": run_name, "project": project,
        "status": "running",
        "started_at": iso_now(), "started_at_unix_ms": now_ms(),
        "nodes": [{"node_id": node["node_id"], "role": "trainer", "world_size": node["cards"]}],
        "framework": {"name": "MindSpeed-MM", "parallel": "FSDP"},
        "config": {"path": "cfg.yaml", "sha256": "a" * 64, "size_bytes": 8192,
                   "key_params": {"val_interval": 0, "train_iters": total_steps,
                                  "global_batch_size": 128, "lr": 1e-5}},
        "expected": {"total_steps": total_steps, "hw_interval_s": hw_interval_s},
        "tags": {"loadtest": "true"},
        "launcher": {"script_path": f"/home/finetune/{run_name}.sh"},
    }
    node_api = Api(str(api.client.base_url), token=node["token"])
    try:
        code, payload = node_api.post("/api/v1/runs", body)
    finally:
        node_api.close()
    if code not in (200, 201):
        raise RuntimeError(f"register run failed: {code} {payload}")
    return {"run_id": payload["run_id"], "project": project, "run_name": run_name,
            "total_steps": total_steps}


def now_ms() -> int:
    return int(time.time() * 1000)


def iso_now(offset_ms: int = 0) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp((now_ms() + offset_ms) / 1000, tz=timezone.utc).isoformat(
        timespec="milliseconds")


def hw_cards(card_count: int, channel: str, *, tick: int, card_offset: int = 0) -> list[dict]:
    """按通道返回 cards[]：**未覆盖的字段为 None**（F3：字段级最后已知值由服务端合并）。"""
    fields = {"T1": T1_FIELDS, "T2": T2_FIELDS, "T3": T3_FIELDS}[channel]
    if channel == "T3":                     # T3 轮转：每 tick 只覆盖 2 张卡
        selected = {(tick * 2 + i) % card_count for i in range(2)}
    else:
        selected = set(range(card_count))
    cards = []
    for card_id in range(card_count):
        card: dict[str, Any] = {"card_id": card_id, "npu_id": card_id, "chip_id": 0,
                                "health": "OK", "bus_id": f"0000:{0x81 + card_id:02x}:00.0"}
        covered = card_id in selected
        for field in T1_FIELDS + T2_FIELDS + T3_FIELDS:
            if field in ("health", "bus_id", "npu_id", "chip_id"):
                continue
            if covered and field in fields:
                card[field] = _value_for(field, tick, card_id)
            else:
                card[field] = None
        cards.append(card)
    return cards


def _value_for(field: str, tick: int, card_id: int) -> float:
    base = {
        "temp_celsius": 58.0, "power_watts": 380.0, "hbm_used_mb": 28750.0,
        "hbm_total_mb": 32768.0, "hbm_used_pct": 87.7, "util_pct": 88.0,
        "aicore_pct": 85.0, "hbm_bw_pct": 60.0, "aivector_pct": 12.0, "ctrlcpu_pct": 7.0,
    }[field]
    return round(base + (tick % 7) + card_id * 0.5, 2)


def hw_record(node: dict, *, channel: str, tick: int, sample_seq: int, seq: int,
              ts_ms: int | None = None, interval_s: float | None = None) -> dict:
    ts = ts_ms if ts_ms is not None else now_ms()
    return {
        "type": "hw.sample", "record_id": new_id(), "seq": seq,
        "ts": iso_now(), "ts_unix_ms": ts, "mono_ns": seq * 1000,
        "stream": "hw", "node_id": node["node_id"], "sample_seq": sample_seq,
        "interval_s": interval_s if interval_s is not None else CHANNEL_INTERVAL_S[channel],
        "sample_duration_ms": 1100.0, "partial": channel == "T3",
        "cards": hw_cards(node["cards"], channel, tick=tick),
        "host": {"cpu_util_pct": 41.2, "mem_used_mb": 183500.0, "load1": 34.7,
                 "buffer_dir_free_bytes": 536870912},
    }


def metrics_record(*, step: int, seq: int, ts_ms: int | None = None,
                   val_enabled: bool = True) -> dict:
    """一条 metrics 记录 = 一个 step 的 7 个键（`val/loss` 按 val_interval 出现）。

    注意：值为 `None` 的键**必须从 values 里删掉**（服务端 schema 要求数值；
    "未启用验证"是"没有该键"，不是"值是 null"）。
    """
    ts = ts_ms if ts_ms is not None else now_ms()
    values: dict[str, float] = {
        "train/loss": round(1.2 / (step + 1) ** 0.5, 6),
        "train/lr": 1e-5,
        "train/grad_norm": round(1.5 + (step % 11) * 0.05, 4),
        "train/iteration_time_ms": 45000.0,
        "train/consumed_samples": step * 128,
        "train/global_batch_size": 128,
    }
    if val_enabled and step % 50 == 0 and step > 0:
        values["val/loss"] = round(1.0 / (step + 1) ** 0.5, 6)
    return {
        "type": "metrics", "record_id": new_id(), "seq": seq,
        "ts": iso_now(), "ts_unix_ms": ts, "mono_ns": seq * 1000,
        "stream": "train", "step": step, "values": values,
    }


def envelope(stream: str, records: list[dict], *, node_id: str, session_id: str,
             seq_lo: int, seq_hi: int, batch_id: str | None = None) -> dict:
    return {
        "schema_version": "1.0", "batch_id": batch_id or new_id(), "session_id": session_id,
        "client": {"name": "trainlive", "version": "0.2.0-loadtest", "python": "3.12",
                   "node_id": node_id, "role": "sidecar"},
        "sent_at": iso_now(), "sent_at_unix_ms": now_ms(), "mono_ns": seq_hi * 1000,
        "clock": {"offset_ms": 0.0, "rtt_ms": 1.0, "synced_at_unix_ms": now_ms()},
        "stream": stream, "seq_lo": seq_lo, "seq_hi": seq_hi, "is_replay": False,
        "records": records,
    }


# ---------------------------------------------------------------------------
# PG 观测
# ---------------------------------------------------------------------------
class PgMonitor:
    def __init__(self, dsn_value: str | None = None):
        self.dsn = dsn_value or dsn()
        self.samples: list[dict] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def conn(self):
        """一条 autocommit 连接（演练脚本用它做批量播种/查询）。"""
        return psycopg.connect(self.dsn, autocommit=True, row_factory=dict_row)

    _conn = conn   # 向后兼容别名

    def snapshot(self) -> dict:
        with self._conn() as conn, conn.cursor() as cur:
            locks = cur.execute(
                "SELECT count(*) AS n FROM pg_locks WHERE NOT granted").fetchone()["n"]
            waiting = cur.execute(
                """SELECT count(*) AS n FROM pg_stat_activity
                   WHERE wait_event_type = 'Lock' AND state <> 'idle'""").fetchone()["n"]
            active = cur.execute(
                "SELECT count(*) AS n FROM pg_stat_activity WHERE state = 'active'"
            ).fetchone()["n"]
            deadlocks = cur.execute(
                "SELECT deadlocks, xact_rollback FROM pg_stat_database WHERE datname = current_database()"
            ).fetchone()
            size = cur.execute("SELECT pg_database_size(current_database()) AS n").fetchone()["n"]
        return {"ungranted_locks": locks, "lock_waiting_sessions": waiting, "active_sessions": active,
                "deadlocks": deadlocks["deadlocks"], "xact_rollback": deadlocks["xact_rollback"],
                "db_size_bytes": int(size), "at_unix_ms": now_ms()}

    def start(self, interval_s: float = 0.25) -> None:
        self.samples.append(self.snapshot())

        def loop() -> None:
            while not self._stop.wait(interval_s):
                try:
                    self.samples.append(self.snapshot())
                except Exception:  # pragma: no cover
                    pass

        self._thread = threading.Thread(target=loop, daemon=True)
        self._thread.start()

    def stop(self) -> dict:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        self.samples.append(self.snapshot())
        return {
            "samples": len(self.samples),
            "max_ungranted_locks": max((s["ungranted_locks"] for s in self.samples), default=0),
            "max_lock_waiting_sessions": max((s["lock_waiting_sessions"] for s in self.samples),
                                             default=0),
            "max_active_sessions": max((s["active_sessions"] for s in self.samples), default=0),
            "lock_wait_sample_ratio": round(
                sum(1 for s in self.samples if s["lock_waiting_sessions"] > 0) / max(1, len(self.samples)), 4),
            "deadlocks": self.samples[-1]["deadlocks"] if self.samples else 0,
            "xact_rollback": self.samples[-1]["xact_rollback"] if self.samples else 0,
            "db_size_before": self.samples[0]["db_size_bytes"] if self.samples else 0,
            "db_size_after": self.samples[-1]["db_size_bytes"] if self.samples else 0,
        }

    def db_size(self) -> int:
        with self._conn() as conn, conn.cursor() as cur:
            return int(cur.execute("SELECT pg_database_size(current_database()) AS n").fetchone()["n"])

    def table_sizes(self, tables: Iterable[str] | None = None) -> dict:
        names = list(tables or ["runs", "metric_points", "events", "hw_samples", "hw_rollup_1m",
                                "assets", "datasets", "archive_jobs", "ingest_batches",
                                "sys_snapshots", "blobs", "nodes"])
        with self._conn() as conn, conn.cursor() as cur:
            rows = cur.execute(
                """SELECT relname,
                          pg_total_relation_size(relid) AS total_bytes,
                          pg_relation_size(relid)       AS heap_bytes,
                          n_live_tup, n_tup_ins, n_tup_upd, n_tup_del
                   FROM pg_stat_user_tables WHERE relname = ANY(%s::text[])
                   ORDER BY total_bytes DESC""",
                (names,),
            ).fetchall()
        return {r["relname"]: {"total_bytes": int(r["total_bytes"]),
                               "heap_bytes": int(r["heap_bytes"]),
                               "n_live_tup": int(r["n_live_tup"]),
                               "n_tup_ins": int(r["n_tup_ins"]),
                               "n_tup_upd": int(r["n_tup_upd"]),
                               "n_tup_del": int(r["n_tup_del"])} for r in rows}

    def query(self, sql: str, params: tuple = ()) -> list[dict]:
        with self._conn() as conn, conn.cursor() as cur:
            return cur.execute(sql, params).fetchall()

    def execute(self, sql: str, params: tuple = ()) -> None:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(sql, params)


# ---------------------------------------------------------------------------
# 并发执行
# ---------------------------------------------------------------------------
@contextmanager
def running_threads(targets: Sequence[Callable[[], None]], name: str = "load"):
    stop = threading.Event()
    threads = [threading.Thread(target=target, args=(stop,), name=f"{name}-{i}", daemon=True)
               for i, target in enumerate(targets)]
    for thread in threads:
        thread.start()
    try:
        yield stop
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=30)


def emit(payload: dict, json_path: str | None = None) -> None:
    text = json.dumps(payload, indent=2, ensure_ascii=False, default=str)
    if json_path:
        Path(json_path).write_text(text, encoding="utf-8")
        print(f"\n[json] 已写入 {json_path}")
    print(text)


def base_argparser(description: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--dsn", default=dsn())
    parser.add_argument("--port", type=int, default=18002)
    parser.add_argument("--factor", type=float, default=100.0,
                        help="时间加速倍数（真实 5 s ↔ 5/factor s）")
    parser.add_argument("--hours", type=float, default=2.0, help="等价真实小时数")
    parser.add_argument("--json", default=None, help="把结果写入该 JSON 文件")
    parser.add_argument("--admin-token", default=os.environ.get("TRAINLIVE_ADMIN_TOKEN",
                                                                "load-admin-token"))
    return parser
