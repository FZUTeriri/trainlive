"""故障注入用 mock HTTP(S) 服务端（测试专用，不属于产品代码）。

支持注入（对应验收要求的 5 种故障）：
- `ok`            正常 2xx
- `http_500`      返回 500
- `timeout`       收到请求后不响应（客户端读超时）
- `slow`          延迟 N 秒后返回 2xx（"响应巨大延迟"）
- `close`         直接关闭连接（等价于连接被重置）
- `tls_bad`       自签证书 HTTPS（客户端 CA 不匹配 → 证书错误）
- `partial`       200 但带 rejected[]

同时记录收到的**已解压信封**，供断言批次数/记录数。
"""

from __future__ import annotations

import gzip
import json
import os
import socket
import ssl
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, List, Optional
from urllib.parse import urlparse


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def make_selfsigned_cert(dir_path: str, cn: str = "127.0.0.1") -> tuple:
    """用 openssl 生成自签证书（测试用；失败抛异常由调用方 skip）。"""
    key = os.path.join(dir_path, "server.key")
    crt = os.path.join(dir_path, "server.crt")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", key, "-out", crt, "-days", "1", "-subj", "/CN=%s" % cn,
                    "-addext", "subjectAltName=IP:127.0.0.1,DNS:localhost"],
                   check=True, capture_output=True, timeout=60)
    return crt, key


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "trainlive-mock/1.0"

    # 静音
    def log_message(self, fmt, *args):        # noqa: A003
        pass

    # ------------------------------------------------------------------
    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        if (self.headers.get("Content-Encoding") or "").lower() == "gzip" and body:
            try:
                body = gzip.decompress(body)
            except Exception:
                pass
        return body

    def _record(self, body: bytes) -> None:
        srv = self.server                                       # type: ignore[attr-defined]
        rec = {
            "method": self.command,
            "path": self.path,
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "body": body,
            "ts": time.time(),
        }
        with srv.record_lock:                                   # type: ignore[attr-defined]
            srv.requests.append(rec)                            # type: ignore[attr-defined]

    def _send_json(self, status: int, obj: Any, extra_headers: Optional[dict] = None) -> None:
        payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(payload)
        except Exception:
            pass

    # ------------------------------------------------------------------
    def _handle(self, method: str) -> None:
        srv = self.server                                       # type: ignore[attr-defined]
        body = self._read_body()
        self._record(body)
        mode = srv.state["mode"]                                # type: ignore[attr-defined]
        path = urlparse(self.path).path
        if (srv.state["require_auth"] and path.startswith("/api/v1")     # type: ignore
                and path != "/api/v1/time"):
            if not (self.headers.get("Authorization") or "").startswith("Bearer "):
                self._send_json(401, {"error": {"code": "unauthorized",
                                                "message": "Bearer token required"}})
                return

        if mode == "close":
            try:
                self.connection.close()
            except Exception:
                pass
            return
        if mode == "timeout":
            time.sleep(srv.state["delay_s"])                    # 超过客户端读超时
            return
        if mode == "http_500":
            self._send_json(500, {"error": {"code": "internal_error",
                                            "message": "injected 500"}})
            return
        if mode == "http_500_batches" and path.endswith("/batches"):
            self._send_json(500, {"error": {"code": "internal_error",
                                            "message": "injected 500 on batches"}})
            return
        if mode == "http_404" and path != "/api/v1/time":
            self._send_json(404, {"error": {"code": "not_found",
                                            "message": "injected 404"}})
            return
        if mode == "slow":
            time.sleep(srv.state["delay_s"])
            self._send_json(200, {"ok": True, "duplicate": False, "applied": {},
                                  "rejected": [], "hints": {}})
            return

        if path == "/healthz":
            self._send_json(200, {"ok": True, "db": "ok", "version": "mock"})
            return
        if path == "/api/v1/time":
            now_ms = int(time.time() * 1000)
            self._send_json(200, {"ts": time.strftime("%Y-%m-%dT%H:%M:%S+00:00",
                                                      time.gmtime()),
                                  "ts_unix_ms": now_ms,
                                  "server_mono_ns": time.monotonic_ns()})
            return
        if path == "/api/v1/capabilities":
            self._send_json(200, {"schema_version": "1.0", "features": ["hw.sample"],
                                  "limits": {"max_batch_records": 1000,
                                             "max_batch_bytes": 1048576},
                                  "server_ts_unix_ms": int(time.time() * 1000)})
            return
        if path == "/api/v1/runs" and method == "POST":
            try:
                rec = json.loads(body.decode("utf-8"))
            except Exception:
                rec = {}
            self._send_json(201, {"run_id": srv.state["run_id"], "created": True,
                                  "client_run_id": rec.get("client_run_id"),
                                  "server_ts_unix_ms": int(time.time() * 1000)})
            return
        if path.startswith("/api/v1/runs/") and path.endswith("/batches"):
            try:
                env = json.loads(body.decode("utf-8"))
            except Exception:
                env = {}
            records = env.get("records") or []
            applied: dict = {}
            for r in records:
                t = r.get("type", "unknown")
                applied[t] = applied.get(t, 0) + 1
            with srv.record_lock:                               # type: ignore[attr-defined]
                srv.envelopes.append(env)                       # type: ignore[attr-defined]
            rejected = []
            if srv.state["reject_index"] is not None and \
                    len(records) > srv.state["reject_index"]:
                rejected = [{"index": srv.state["reject_index"],
                             "reason": "invalid_unit_field: temp"}]
            self._send_json(200, {
                "ok": True, "duplicate": False, "applied": applied,
                "rejected": rejected,
                "server_ts_unix_ms": int(time.time() * 1000),
                "acked_seq_hi": env.get("seq_hi"),
                "hints": {"hw_interval_s": srv.state["hint_hw_interval"] or 15,
                          "max_batch_records": 1000, "max_batch_bytes": 1048576,
                          "retry_after_ms": None, "schema_version": "1.0"},
            })
            return
        if path.startswith("/api/v1/runs/") and path.endswith("/heartbeat"):
            with srv.record_lock:                               # type: ignore[attr-defined]
                srv.heartbeats.append(body)                     # type: ignore[attr-defined]
            self._send_json(200, {"ok": True, "hints": {}})
            return
        if path.startswith("/api/v1/runs/") and path.endswith("/finish"):
            try:
                rec = json.loads(body.decode("utf-8"))
            except Exception:
                rec = {}
            with srv.record_lock:                               # type: ignore[attr-defined]
                srv.finishes.append(rec)                        # type: ignore[attr-defined]
            self._send_json(200, {"ok": True, "run_id": srv.state["run_id"],
                                  "status": rec.get("status", "finished")})
            return
        self._send_json(404, {"error": {"code": "not_found", "message": path}})

    def do_GET(self):        # noqa: N802
        self._handle("GET")

    def do_POST(self):       # noqa: N802
        self._handle("POST")

    def do_PUT(self):        # noqa: N802
        self._handle("PUT")


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    """TLS 握手失败等异常不打印到 stderr（测试输出要干净）。"""

    daemon_threads = True

    def handle_error(self, request, client_address):        # noqa: D102
        pass


class MockHTTPServer:
    def __init__(self, mode: str = "ok", delay_s: float = 0.0, port: int = 0,
                 tls: bool = False, certfile: Optional[str] = None,
                 keyfile: Optional[str] = None, run_id: str = "run-00000000-0000-4000-8000-000000000001",
                 reject_index: Optional[int] = None,
                 hint_hw_interval: Optional[float] = None,
                 require_auth: bool = False):
        self.state = {
            "mode": mode,
            "delay_s": float(delay_s),
            "run_id": run_id,
            "reject_index": reject_index,
            "hint_hw_interval": hint_hw_interval,
            "require_auth": bool(require_auth),   # 镜像 nginx：/api/v1/* 需 Bearer（/time 豁免）
        }
        self.tls = tls
        self.port = port or free_port()
        self.requests: List[dict] = []
        self.envelopes: List[dict] = []
        self.heartbeats: List[bytes] = []
        self.finishes: List[dict] = []
        self.record_lock = threading.Lock()
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.certfile = certfile
        self.keyfile = keyfile

    # ------------------------------------------------------------------
    def start(self) -> "MockHTTPServer":
        self._httpd = _QuietThreadingHTTPServer(("127.0.0.1", self.port), _Handler)
        self._httpd.daemon_threads = True
        # 让 handler 能访问 server 上的属性（state 是**可变共享对象**：
        # 测试中途改 mode 必须立刻生效）
        self._httpd.state = self.state                          # type: ignore[attr-defined]
        self._httpd.requests = self.requests                    # type: ignore[attr-defined]
        self._httpd.envelopes = self.envelopes                  # type: ignore[attr-defined]
        self._httpd.heartbeats = self.heartbeats                # type: ignore[attr-defined]
        self._httpd.finishes = self.finishes                    # type: ignore[attr-defined]
        self._httpd.record_lock = self.record_lock              # type: ignore[attr-defined]

        if self.tls:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(self.certfile, self.keyfile)
            self._httpd.socket = ctx.wrap_socket(self._httpd.socket, server_side=True)
        self._thread = threading.Thread(target=self._httpd.serve_forever,
                                        name="mock-http", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

    # ------------------------------------------------------------------
    # 运行中可改（写进共享 state，立刻对 handler 生效）
    @property
    def mode(self) -> str:
        return self.state["mode"]

    @mode.setter
    def mode(self, value: str) -> None:
        self.state["mode"] = value

    @property
    def delay_s(self) -> float:
        return self.state["delay_s"]

    @delay_s.setter
    def delay_s(self, value: float) -> None:
        self.state["delay_s"] = float(value)

    @property
    def run_id(self) -> str:
        return self.state["run_id"]

    @property
    def reject_index(self) -> Optional[int]:
        return self.state["reject_index"]

    @reject_index.setter
    def reject_index(self, value: Optional[int]) -> None:
        self.state["reject_index"] = value

    @property
    def hint_hw_interval(self) -> Optional[float]:
        return self.state["hint_hw_interval"]

    @property
    def scheme(self) -> str:
        return "https" if self.tls else "http"

    @property
    def url(self) -> str:
        return "%s://127.0.0.1:%d" % (self.scheme, self.port)

    # --- 断言辅助 ---
    def batch_envelopes(self) -> list:
        with self.record_lock:
            return list(self.envelopes)

    def all_records(self) -> list:
        out = []
        for env in self.batch_envelopes():
            out.extend(env.get("records") or [])
        return out

    def records_of_type(self, rtype: str) -> list:
        return [r for r in self.all_records() if r.get("type") == rtype]

    def request_count(self) -> int:
        with self.record_lock:
            return len(self.requests)

    def find(self, predicate) -> Optional[dict]:
        with self.record_lock:
            for r in self.requests:
                if predicate(r):
                    return r
        return None
