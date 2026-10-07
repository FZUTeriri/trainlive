#!/usr/bin/env python3
"""契约参照服务端（verifier 自建，**不是产品代码**）。

为什么需要它：验收项 2/3/6/7 有一部分是"客户端侧"的行为（同一 batch_id 重放、
WAL 回放不重复、val 缺失不发假数据、时钟字段是否带 tz）。要独立验证这些，
verifier 必须有一个**自己写的、按 docs/02 §2.9 幂等语义实现**的参照服务端，
而不是用实现方的 server（那会变成拿被测物验证被测物）。

幂等语义严格照 docs/02 §2.9 的"写入语义"表：
  batch_id            → PK，已存在 ⇒ duplicate=true 且**不解析 records**
  runs                → UNIQUE(project, client_run_id) ⇒ 返回既有 run_id
  metric_points       → PK(run_id,stream,step,metric)，仅当 excluded.seq > 现值才覆盖（LWW）
  hw_samples          → PK(run_id,node_id,sample_seq)，冲突什么都不做
  events              → PK(run_id,event_id)，冲突什么都不做

另暴露控制面（验证脚本用）：
  GET  /__state        → 各表行数 + 关键内容（含 metric_points 明细、ingest_batches）
  GET  /__ctl/reset    → 清空
  GET  /healthz
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import sqlite3
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY, client_run_id TEXT NOT NULL, project TEXT NOT NULL,
  run_name TEXT NOT NULL, status TEXT NOT NULL, started_at_ms BIGINT NOT NULL,
  finished_at_ms BIGINT, last_heartbeat_ms BIGINT, last_step INTEGER, total_steps INTEGER,
  nodes TEXT NOT NULL DEFAULT '[]', counters TEXT NOT NULL DEFAULT '{}',
  finish_count INTEGER NOT NULL DEFAULT 0, provisional INTEGER NOT NULL DEFAULT 0,
  UNIQUE (project, client_run_id));
CREATE TABLE IF NOT EXISTS metric_points (
  run_id TEXT NOT NULL, stream TEXT NOT NULL, step INTEGER NOT NULL, metric TEXT NOT NULL,
  value REAL NOT NULL, seq BIGINT NOT NULL, ts_ms BIGINT NOT NULL,
  PRIMARY KEY (run_id, stream, step, metric));
CREATE TABLE IF NOT EXISTS events (
  run_id TEXT NOT NULL, event_id TEXT NOT NULL, kind TEXT NOT NULL, severity TEXT NOT NULL DEFAULT 'info',
  step INTEGER, ts_ms BIGINT NOT NULL, seq BIGINT NOT NULL, message TEXT, payload TEXT NOT NULL DEFAULT '{}',
  PRIMARY KEY (run_id, event_id));
CREATE TABLE IF NOT EXISTS hw_samples (
  run_id TEXT NOT NULL, node_id TEXT NOT NULL, sample_seq BIGINT NOT NULL, ts_ms BIGINT NOT NULL,
  interval_s REAL NOT NULL, partial INTEGER NOT NULL DEFAULT 0, cards TEXT NOT NULL, host TEXT NOT NULL DEFAULT '{}',
  PRIMARY KEY (run_id, node_id, sample_seq));
CREATE TABLE IF NOT EXISTS ingest_batches (
  batch_id TEXT PRIMARY KEY, run_id TEXT, session_id TEXT, stream TEXT, seq_lo BIGINT, seq_hi BIGINT,
  n_records INTEGER NOT NULL, n_applied INTEGER NOT NULL, is_replay INTEGER NOT NULL DEFAULT 0,
  received_at_ms BIGINT NOT NULL);
CREATE TABLE IF NOT EXISTS nodes (
  node_id TEXT PRIMARY KEY, hostname TEXT, last_seen_ms BIGINT, npu_count INTEGER);
CREATE TABLE IF NOT EXISTS sys_snapshots (
  run_id TEXT NOT NULL, node_id TEXT NOT NULL, snapshot_id TEXT NOT NULL, ts_ms BIGINT NOT NULL,
  doc TEXT NOT NULL DEFAULT '{}', PRIMARY KEY (run_id, node_id, snapshot_id));
CREATE TABLE IF NOT EXISTS assets (
  asset_id TEXT PRIMARY KEY, run_id TEXT, node_id TEXT NOT NULL, kind TEXT NOT NULL,
  name TEXT, step INTEGER, path TEXT NOT NULL, size_bytes BIGINT, file_count INTEGER,
  archive TEXT NOT NULL DEFAULT '{"state":"none"}', UNIQUE (node_id, path));
CREATE TABLE IF NOT EXISTS datasets (
  dataset_id TEXT PRIMARY KEY, node_id TEXT NOT NULL, name TEXT NOT NULL, role TEXT NOT NULL,
  path TEXT NOT NULL, sha256 TEXT, file_count INTEGER, size_bytes BIGINT,
  UNIQUE (node_id, path, sha256));
CREATE TABLE IF NOT EXISTS rejected (
  batch_id TEXT, idx INTEGER, reason TEXT, received_at_ms BIGINT);
"""

REQUIRED = {
    "metrics": ("stream", "step", "values", "ts_unix_ms"),
    "hw.sample": ("stream", "node_id", "sample_seq", "interval_s", "cards", "ts_unix_ms"),
    "event": ("event_id", "kind", "ts_unix_ms"),
    "run.register": ("client_run_id", "project", "run_name"),
    "run.heartbeat": ("status",),
    "run.finish": ("status",),
    # docs/02 §2.6–2.8：这三种也要接受，否则参照服务端会把合法记录判成 unknown_type，
    # 反而让 verifier 误判"客户端发错"。
    "sys.snapshot": ("snapshot_id", "ts_unix_ms"),
    "asset.register": ("asset_id", "node_id", "kind", "path"),
    "dataset.register": ("node_id", "name", "role", "path"),
}


class Store:
    def __init__(self, path=":memory:"):
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript(SCHEMA)
        self.db.commit()

    def reset(self):
        with self.lock:
            for t in ("runs", "metric_points", "events", "hw_samples", "ingest_batches", "nodes",
                      "sys_snapshots", "assets", "datasets", "rejected"):
                self.db.execute(f"DELETE FROM {t}")
            self.db.commit()

    # ---- 写入 -------------------------------------------------------------
    def upsert_run(self, rec, envelope):
        client_run_id = rec["client_run_id"]
        project = rec.get("project") or "default"
        row = self.db.execute("SELECT run_id FROM runs WHERE project=? AND client_run_id=?",
                              (project, client_run_id)).fetchone()
        if row:
            self.db.execute("UPDATE runs SET last_heartbeat_ms=? WHERE run_id=?",
                            (int(time.time() * 1000), row[0]))
            return row[0], False
        run_id = rec.get("run_id") or ("01J" + uuid.uuid4().hex[:22].upper())
        self.db.execute(
            "INSERT INTO runs(run_id,client_run_id,project,run_name,status,started_at_ms,nodes,"
            "last_heartbeat_ms,total_steps) VALUES(?,?,?,?,?,?,?,?,?)",
            (run_id, client_run_id, project, rec.get("run_name") or client_run_id,
             rec.get("status") or "running",
             int(rec.get("started_at_unix_ms") or time.time() * 1000),
             json.dumps(rec.get("nodes") or []), int(time.time() * 1000),
             (rec.get("expected") or {}).get("total_steps")))
        return run_id, True

    def apply_batch(self, run_id, envelope):
        """返回 (n_applied, rejected, applied_by_type, duplicate)"""
        batch_id = envelope["batch_id"]
        if self.db.execute("SELECT 1 FROM ingest_batches WHERE batch_id=?", (batch_id,)).fetchone():
            return None  # 调用方处理 duplicate
        records = envelope.get("records") or []
        rejected, applied = [], {}
        for i, rec in enumerate(records):
            rtype = rec.get("type")
            if rtype not in REQUIRED:
                rejected.append({"index": i, "reason": f"unknown_type: {rtype}"})
                self.db.execute("INSERT INTO rejected VALUES(?,?,?,?)",
                                (batch_id, i, f"unknown_type: {rtype}", int(time.time() * 1000)))
                continue
            missing = [f for f in REQUIRED[rtype] if rec.get(f) is None]
            if missing:
                rejected.append({"index": i, "reason": "missing_field: " + ",".join(missing)})
                self.db.execute("INSERT INTO rejected VALUES(?,?,?,?)",
                                (batch_id, i, "missing_field: " + ",".join(missing),
                                 int(time.time() * 1000)))
                continue
            if rtype == "metrics":
                for metric, value in (rec.get("values") or {}).items():
                    self.db.execute(
                        "INSERT INTO metric_points(run_id,stream,step,metric,value,seq,ts_ms) VALUES(?,?,?,?,?,?,?) "
                        "ON CONFLICT(run_id,stream,step,metric) DO UPDATE SET value=excluded.value,"
                        "ts_ms=excluded.ts_ms, seq=excluded.seq WHERE metric_points.seq < excluded.seq",
                        (run_id, rec["stream"], int(rec["step"]), metric, float(value),
                         int(rec.get("seq") or 0), int(rec["ts_unix_ms"])))
            elif rtype == "hw.sample":
                self.db.execute(
                    "INSERT INTO hw_samples(run_id,node_id,sample_seq,ts_ms,interval_s,partial,cards,host) "
                    "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                    (run_id, rec["node_id"], int(rec["sample_seq"]), int(rec["ts_unix_ms"]),
                     float(rec["interval_s"]), 1 if rec.get("partial") else 0,
                     json.dumps(rec["cards"]), json.dumps(rec.get("host") or {})))
                self.db.execute("INSERT INTO nodes(node_id,hostname,last_seen_ms,npu_count) VALUES(?,?,?,?) "
                                "ON CONFLICT(node_id) DO UPDATE SET last_seen_ms=excluded.last_seen_ms,"
                                "npu_count=excluded.npu_count",
                                (rec["node_id"], (envelope.get("client") or {}).get("hostname"),
                                 int(rec["ts_unix_ms"]), len(rec["cards"])))
            elif rtype == "event":
                self.db.execute(
                    "INSERT INTO events(run_id,event_id,kind,severity,step,ts_ms,seq,message,payload) "
                    "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                    (run_id, rec["event_id"], rec["kind"], rec.get("severity") or "info",
                     rec.get("step"), int(rec["ts_unix_ms"]), int(rec.get("seq") or 0),
                     rec.get("message"), json.dumps(rec.get("payload") or {})))
            elif rtype == "run.heartbeat":
                self.db.execute("UPDATE runs SET last_heartbeat_ms=?, status=?, last_step=?, total_steps=?,"
                                "counters=? WHERE run_id=?",
                                (int(rec.get("ts_unix_ms") or time.time() * 1000), rec.get("status"),
                                 (rec.get("progress") or {}).get("last_step"),
                                 (rec.get("progress") or {}).get("total_steps"),
                                 json.dumps(rec.get("counters") or {}), run_id))
            elif rtype == "run.finish":
                self.db.execute("UPDATE runs SET status=?, finished_at_ms=?, finish_count=finish_count+1 "
                                "WHERE run_id=?",
                                (rec.get("status") or "finished",
                                 int(rec.get("finished_at_unix_ms") or time.time() * 1000), run_id))
            elif rtype == "sys.snapshot":
                self.db.execute(
                    "INSERT INTO sys_snapshots(run_id,node_id,snapshot_id,ts_ms,doc) VALUES(?,?,?,?,?) "
                    "ON CONFLICT DO NOTHING",
                    (run_id, rec.get("node_id") or "?", rec["snapshot_id"],
                     int(rec["ts_unix_ms"]), json.dumps(rec.get("doc") or rec)))
            elif rtype == "asset.register":
                self.db.execute(
                    "INSERT INTO assets(asset_id,run_id,node_id,kind,name,step,path,size_bytes,file_count) "
                    "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT (node_id,path) DO UPDATE SET "
                    "size_bytes=excluded.size_bytes, file_count=excluded.file_count",
                    (rec["asset_id"], run_id, rec["node_id"], rec["kind"], rec.get("name"),
                     rec.get("step"), rec["path"], rec.get("size_bytes"), rec.get("file_count")))
            elif rtype == "dataset.register":
                self.db.execute(
                    "INSERT INTO datasets(dataset_id,node_id,name,role,path,sha256,file_count,size_bytes) "
                    "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                    ("ds-" + str(abs(hash((rec["node_id"], rec["path"], rec.get("sha256")))) % 10**12),
                     rec["node_id"], rec["name"], rec["role"], rec["path"], rec.get("sha256"),
                     rec.get("file_count"), rec.get("size_bytes")))
            applied[rtype] = applied.get(rtype, 0) + 1
        self.db.execute(
            "INSERT INTO ingest_batches(batch_id,run_id,session_id,stream,seq_lo,seq_hi,n_records,"
            "n_applied,is_replay,received_at_ms) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (batch_id, run_id, envelope.get("session_id"), envelope.get("stream"),
             envelope.get("seq_lo"), envelope.get("seq_hi"), len(records), sum(applied.values()),
             1 if envelope.get("is_replay") else 0, int(time.time() * 1000)))
        return sum(applied.values()), rejected, applied

    # ---- 读取（__state 用） ----------------------------------------------
    def state(self):
        with self.lock:
            g = lambda q: self.db.execute(q).fetchall()  # noqa: E731
            return {
                "counts": {t: g(f"SELECT count(*) FROM {t}")[0][0] for t in
                           ("runs", "metric_points", "events", "hw_samples", "ingest_batches",
                            "nodes", "sys_snapshots", "assets", "datasets", "rejected")},
                "runs": [dict(zip(("run_id", "client_run_id", "project", "run_name", "status",
                                   "started_at_ms", "finished_at_ms", "finish_count"), r))
                         for r in g("SELECT run_id,client_run_id,project,run_name,status,started_at_ms,"
                                    "finished_at_ms,finish_count FROM runs")],
                "metric_points": [dict(zip(("run_id", "stream", "step", "metric", "value", "seq", "ts_ms"), r))
                                  for r in g("SELECT run_id,stream,step,metric,value,seq,ts_ms FROM metric_points "
                                             "ORDER BY step,metric")],
                "hw_samples": [dict(zip(("run_id", "node_id", "sample_seq", "ts_ms", "interval_s",
                                         "partial", "n_cards"), r))
                               for r in g("SELECT run_id,node_id,sample_seq,ts_ms,interval_s,partial,"
                                          "json_array_length(cards) FROM hw_samples ORDER BY node_id,sample_seq")],
                "batches": [dict(zip(("batch_id", "stream", "seq_lo", "seq_hi", "n_records",
                                      "n_applied", "is_replay"), r))
                            for r in g("SELECT batch_id,stream,seq_lo,seq_hi,n_records,n_applied,is_replay "
                                       "FROM ingest_batches ORDER BY received_at_ms")],
                "nodes": [dict(zip(("node_id", "hostname", "npu_count"), r))
                          for r in g("SELECT node_id,hostname,npu_count FROM nodes")],
                "events": [dict(zip(("event_id", "kind", "step"), r))
                           for r in g("SELECT event_id,kind,step FROM events")],
                "rejected": [dict(zip(("batch_id", "idx", "reason"), r))
                             for r in g("SELECT batch_id,idx,reason FROM rejected")],
            }


STORE = Store()


def _err(code, message, status, detail=None):
    return status, {"error": {"code": code, "message": message, "detail": detail or {},
                              "request_id": "ref-" + uuid.uuid4().hex[:8]}}


def dispatch(method, path, query, headers, body):
    """纯函数核心，便于单测；返回 (status, obj)。"""
    if path == "/healthz":
        return 200, {"ok": True, "db": "ok", "version": "ref-0.1.0"}
    if path == "/api/v1/capabilities":
        return 200, {"schema_version": "1.0",
                     "features": ["hw.sample", "archive.push-upload", "files.preview", "incremental"],
                     "limits": {"max_batch_records": 1000, "max_batch_bytes": 1048576,
                                "max_blob_bytes": 67108864, "max_points": 5000},
                     "server_ts_unix_ms": int(time.time() * 1000)}
    if path == "/__state":
        return 200, STORE.state()
    if path == "/__ctl/reset":
        STORE.reset()
        return 200, {"ok": True}
    if path == "/api/v1/time":
        return 200, {"ts": _iso(time.time() * 1000), "ts_unix_ms": int(time.time() * 1000),
                     "server_mono_ns": time.monotonic_ns()}

    ctype = headers.get("content-encoding", "")
    if "gzip" in ctype.lower():
        try:
            body = gzip.decompress(body)
        except Exception as e:  # noqa: BLE001
            return _err("invalid_json", f"gzip decode failed: {e}", 400)

    if method == "POST" and path == "/api/v1/runs":
        try:
            rec = json.loads(body or b"{}")
        except Exception:
            return _err("invalid_json", "body is not JSON", 400)
        with STORE.lock:
            run_id, created = STORE.upsert_run(rec, rec)
            STORE.db.commit()
        return (201 if created else 200), {"run_id": run_id, "client_run_id": rec.get("client_run_id"),
                                           "created": created,
                                           "server_ts_unix_ms": int(time.time() * 1000)}

    if method == "POST" and path.startswith("/api/v1/runs/by-client-id/"):
        client_run_id = path.split("/by-client-id/")[1].split("/")[0]
        try:
            env = json.loads(body or b"{}")
        except Exception:
            return _err("invalid_json", "body is not JSON", 400)
        with STORE.lock:
            row = STORE.db.execute("SELECT run_id FROM runs WHERE client_run_id=?", (client_run_id,)).fetchone()
            if row:
                run_id = row[0]
            else:
                run_id, _ = STORE.upsert_run({"client_run_id": client_run_id,
                                              "run_name": client_run_id,
                                              "project": (env.get("client") or {}).get("project", "default"),
                                              "status": "running"}, env)
                STORE.db.execute("UPDATE runs SET provisional=1 WHERE run_id=?", (run_id,))
            return _apply(run_id, env, method, path)

    if method == "POST" and path.endswith("/batches") and "/api/v1/runs/" in path:
        run_id = path.split("/api/v1/runs/")[1].rsplit("/batches", 1)[0]
        try:
            env = json.loads(body or b"{}")
        except Exception:
            return _err("invalid_json", "body is not JSON", 400)
        with STORE.lock:
            if not STORE.db.execute("SELECT 1 FROM runs WHERE run_id=?", (run_id,)).fetchone():
                return _err("not_found", f"run {run_id} not found", 404)
            return _apply(run_id, env, method, path)

    if method == "POST" and path.endswith("/heartbeat"):
        run_id = path.split("/api/v1/runs/")[1].rsplit("/heartbeat", 1)[0]
        try:
            rec = json.loads(body or b"{}")
        except Exception:
            return _err("invalid_json", "body is not JSON", 400)
        with STORE.lock:
            if not STORE.db.execute("SELECT 1 FROM runs WHERE run_id=?", (run_id,)).fetchone():
                return _err("not_found", "run not found", 404)
            STORE.db.execute("UPDATE runs SET last_heartbeat_ms=?, status=?, last_step=?, total_steps=?,"
                             "counters=? WHERE run_id=?",
                             (int(time.time() * 1000), rec.get("status") or "running",
                              (rec.get("progress") or {}).get("last_step", rec.get("last_step")),
                              (rec.get("progress") or {}).get("total_steps", rec.get("total_steps")),
                              json.dumps(rec.get("counters") or {}), run_id))
            STORE.db.commit()
        return 200, {"ok": True, "hints": {"hw_interval_s": 15, "schema_version": "1.0"}}

    if method == "POST" and path.endswith("/finish"):
        run_id = path.split("/api/v1/runs/")[1].rsplit("/finish", 1)[0]
        try:
            rec = json.loads(body or b"{}")
        except Exception:
            return _err("invalid_json", "body is not JSON", 400)
        with STORE.lock:
            if not STORE.db.execute("SELECT 1 FROM runs WHERE run_id=?", (run_id,)).fetchone():
                return _err("not_found", "run not found", 404)
            STORE.db.execute("UPDATE runs SET status=?, finished_at_ms=?, finish_count=finish_count+1 "
                             "WHERE run_id=?",
                             (rec.get("status") or "finished",
                              int(rec.get("finished_at_unix_ms") or time.time() * 1000), run_id))
            STORE.db.commit()
        return 200, {"ok": True, "run_id": run_id, "status": rec.get("status") or "finished"}

    # ---- 查询（Q9/state 相关的最小集合） ----
    if method == "GET" and path.startswith("/api/v1/runs/") and path.endswith("/incremental"):
        run_id = path.split("/api/v1/runs/")[1].rsplit("/incremental", 1)[0]
        since = int(query.get("since_seq", ["0"])[0])
        with STORE.lock:
            metrics = [dict(zip(("stream", "step", "metric", "value", "seq", "ts_ms"), r))
                       for r in STORE.db.execute(
                           "SELECT stream,step,metric,value,seq,ts_ms FROM metric_points WHERE run_id=? AND seq>? "
                           "ORDER BY seq", (run_id, since))]
            hw = [dict(zip(("node_id", "sample_seq", "ts_ms"), r))
                  for r in STORE.db.execute("SELECT node_id,sample_seq,ts_ms FROM hw_samples WHERE run_id=? AND "
                                            "sample_seq>? ORDER BY sample_seq", (run_id, since))]
        nxt = max([m["seq"] for m in metrics] + [h["sample_seq"] for h in hw] + [since])
        return 200, {"next_seq": nxt, "server_ts_unix_ms": int(time.time() * 1000),
                     "metrics": metrics, "hw": hw, "events": []}

    if method == "GET" and path.startswith("/api/v1/runs/"):
        run_id = path.split("/api/v1/runs/")[1].split("/")[0]
        with STORE.lock:
            row = STORE.db.execute("SELECT run_id,client_run_id,project,run_name,status,last_step,total_steps "
                                   "FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if not row:
            return _err("not_found", "run not found", 404)
        return 200, dict(zip(("run_id", "client_run_id", "project", "run_name", "status",
                              "last_step", "total_steps"), row))

    if method == "GET" and path == "/api/v1/nodes":
        with STORE.lock:
            rows = STORE.db.execute("SELECT node_id,hostname,npu_count FROM nodes").fetchall()
        return 200, {"nodes": [dict(zip(("node_id", "hostname", "npu_count"), r)) for r in rows]}

    return _err("not_found", f"no route {method} {path}", 404)


def _apply(run_id, env, method, path):
    batch_id = env.get("batch_id")
    if not batch_id:
        return _err("invalid_schema", "batch_id required", 400)
    got = STORE.apply_batch(run_id, env)
    if got is None:
        STORE.db.commit()
        return 200, {"ok": True, "duplicate": True, "applied": {}, "rejected": [],
                     "server_ts_unix_ms": int(time.time() * 1000),
                     "acked_seq_hi": env.get("seq_hi"),
                     "hints": {"hw_interval_s": 15, "max_batch_records": 1000,
                               "max_batch_bytes": 1048576, "retry_after_ms": None,
                               "schema_version": "1.0"}}
    n_applied, rejected, applied = got
    STORE.db.commit()
    return 200, {"ok": True, "duplicate": False, "applied": applied, "rejected": rejected,
                 "server_ts_unix_ms": int(time.time() * 1000), "acked_seq_hi": env.get("seq_hi"),
                 "hints": {"hw_interval_s": 15, "max_batch_records": 1000,
                           "max_batch_bytes": 1048576, "retry_after_ms": None,
                           "schema_version": "1.0"}}


def _iso(ms):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ms / 1000)) + "+00:00"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # noqa: A003
        pass

    def _go(self, method):
        from urllib.parse import parse_qs, urlparse
        u = urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        try:
            status, obj = dispatch(method, u.path, parse_qs(u.query), self.headers, body)
        except Exception as e:  # noqa: BLE001
            status, obj = 500, {"error": {"code": "internal_error", "message": repr(e)}}
        raw = json.dumps(obj, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):  # noqa: N802
        self._go("GET")

    def do_POST(self):  # noqa: N802
        self._go("POST")

    def do_PUT(self):  # noqa: N802
        self._go("PUT")


def close(httpd):
    """shutdown() 只停循环，不释放监听套接字；重启同端口必须 server_close()。"""
    if httpd is None:
        return
    try:
        httpd.shutdown()
    except Exception:  # noqa: BLE001
        pass
    try:
        httpd.server_close()
    except Exception:  # noqa: BLE001
        pass


def serve(host="127.0.0.1", port=0, db_path=":memory:"):
    global STORE
    STORE = Store(db_path)
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    real = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, real


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=18090)
    ap.add_argument("--db", default=":memory:")
    ap.add_argument("--ready-file", default=None)
    a = ap.parse_args(argv)
    httpd, port = serve(a.host, a.port, a.db)
    print(json.dumps({"port": port, "role": "contract-ref-server"}), flush=True)
    if a.ready_file:
        with open(a.ready_file, "w") as f:
            json.dump({"port": port}, f)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        httpd.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
