#!/usr/bin/env python3
"""故障注入服务器 —— verifier 自写，独立于实现方测试。

用途（验收项 4：上报不阻塞训练）：对客户端上报通道注入 5 类故障：
  ① 500       服务端内部错误
  ② slow      极慢响应（先读完请求体，再拖 --delay 秒才回）
  ③ hang      读超时（收下请求后永不回包，客户端必须自己超时）
  ④ tls       证书错误（自签证书，客户端校验必然失败）
  ⑤ refused   连接拒绝（纯客户端行为：端口没人监听）

另有 `ok` 模式作对照基线。

控制面（始终是明文 HTTP，避免证书故障时连不上）：
  GET /__ctl/stats   → {"mode":..,"requests":N,"by_path":{..},"first_ts":..,"last_ts":..}
  GET /__ctl/reset   → 清零计数

单进程用法：
  python3 -m lib.faultinject --mode 500 --port 18081 --ctl-port 19081
可被 tests 直接 import： serve(mode, port, ctl_port, delay=..., cert=..., key=...)
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import ssl
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_LCK = threading.Lock()
STATS = {"mode": None, "requests": 0, "connections": 0, "by_path": {}, "first_ts": None,
         "last_ts": None, "bodies": [], "methods": {}}


def _record_conn():
    """在 TLS 握手**之前**计数：证书错误场景下请求永远到不了 handler，
    只有连接级计数才能证明"客户端确实尝试过"，否则无法区分
    "证书错误" 与 "客户端压根没发" 。"""
    with _LCK:
        STATS["connections"] += 1


def _record(path, method, body_len):
    now = time.time()
    with _LCK:
        STATS["requests"] += 1
        STATS["by_path"][path] = STATS["by_path"].get(path, 0) + 1
        STATS["methods"][method] = STATS["methods"].get(method, 0) + 1
        if STATS["first_ts"] is None:
            STATS["first_ts"] = now
        STATS["last_ts"] = now
        if len(STATS["bodies"]) < 200:
            STATS["bodies"].append({"path": path, "len": body_len, "ts": now})


def reset_stats():
    with _LCK:
        STATS.update({"requests": 0, "connections": 0, "by_path": {}, "first_ts": None,
                      "last_ts": None, "bodies": [], "methods": {}})


class CountingServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def server_close(self):
        try:
            super().server_close()
        except Exception:
            pass

    def get_request(self):
        # 必须在 accept **之前**计数：TLS 模式下 listening socket 被 wrap 过，
        # `super().get_request()` 里会顺带完成握手，握手失败就抛异常，
        # 放在后面计数会让"证书错误"场景永远读到 0 连接（无法与"客户端没发"区分）。
        _record_conn()
        return super().get_request()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "faultinject/1.0"

    # 静默：默认 BaseHTTPRequestHandler 会把每条请求打到 stderr，脚本里太吵
    def log_message(self, fmt, *args):  # noqa: A003
        pass

    def _send(self, code, obj, extra=None):
        payload = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(payload)

    def _read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _handle(self, method):
        path = self.path.split("?")[0]
        body = self._read_body()
        mode = self.server.fault_mode  # type: ignore[attr-defined]

        if path == "/__ctl/stats":
            with _LCK:
                self._send(200, dict(STATS, mode=mode))
            return
        if path == "/__ctl/reset":
            reset_stats()
            self._send(200, {"ok": True})
            return

        if mode == "hang":
            # 关键：先记账再挂住 —— 客户端必须靠自己的超时脱身
            _record(path, method, len(body))
            time.sleep(self.server.hang_s)  # type: ignore[attr-defined]
            try:
                self._send(200, {"ok": True, "duplicate": False, "late": True})
            except Exception:
                pass
            return

        if mode == "reset":
            _record(path, method, len(body))
            try:
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                           b"\x01\x00\x00\x00\x00\x00\x00\x00")
                self.connection.close()
            except Exception:
                pass
            return

        if mode == "slow":
            _record(path, method, len(body))
            time.sleep(self.server.slow_s)  # type: ignore[attr-defined]
            self._send(200, {"ok": True, "duplicate": False})
            return

        if mode == "500":
            _record(path, method, len(body))
            self._send(500, {"error": {"code": "internal_error",
                                       "message": "fault-injected 500",
                                       "detail": {}, "request_id": "fi-500"}})
            return

        # ok / tls：返回契约形状的成功响应
        _record(path, method, len(body))
        if path == "/api/v1/time":
            self._send(200, {"ts": "2026-10-08T00:00:00.000+08:00",
                             "ts_unix_ms": int(time.time() * 1000), "server_mono_ns": time.monotonic_ns()})
            return
        self._send(200, {"ok": True, "duplicate": False, "applied": {"metrics": 1}, "rejected": [],
                         "server_ts_unix_ms": int(time.time() * 1000), "acked_seq_hi": 1,
                         "hints": {"hw_interval_s": 15, "max_batch_records": 1000,
                                   "max_batch_bytes": 1048576, "retry_after_ms": None,
                                   "schema_version": "1.0"}})

    def do_GET(self):  # noqa: N802
        self._handle("GET")

    def do_POST(self):  # noqa: N802
        self._handle("POST")

    def do_PUT(self):  # noqa: N802
        self._handle("PUT")

    def do_HEAD(self):  # noqa: N802
        self._handle("HEAD")


class CtlHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # noqa: A003
        pass

    def do_GET(self):  # noqa: N802
        path = self.path.split("?")[0]
        if path == "/__ctl/stats":
            with _LCK:
                body = json.dumps(dict(STATS, mode=self.server.fault_mode)).encode()  # type: ignore[attr-defined]
        elif path == "/__ctl/reset":
            reset_stats()
            body = b'{"ok":true}'
        else:
            body = b'{"ok":false}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def ensure_selfsigned(cert_path, key_path, cn="wrong-host.invalid"):
    """生成一张自签证书（故意用不匹配的 CN，证书错误注入用）。"""
    if os.path.exists(cert_path) and os.path.exists(key_path):
        return cert_path, key_path
    os.makedirs(os.path.dirname(cert_path), exist_ok=True)
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-sha256", "-nodes",
         "-keyout", key_path, "-out", cert_path, "-days", "2",
         "-subj", f"/CN={cn}", "-addext", f"subjectAltName=DNS:{cn}"],
        check=True, capture_output=True)
    return cert_path, key_path


def serve(mode="ok", *, host="127.0.0.1", port=0, ctl_port=0, slow_s=30.0, hang_s=600.0,
          cert=None, key=None, ready_file=None):
    """启动注入服务器，返回 (server, ctl_server, port, ctl_port)。调用方负责 shutdown。"""
    STATS["mode"] = mode
    reset_stats()
    httpd = CountingServer((host, port), Handler)
    httpd.daemon_threads = True
    httpd.fault_mode = mode            # type: ignore[attr-defined]
    httpd.slow_s = slow_s              # type: ignore[attr-defined]
    httpd.hang_s = hang_s              # type: ignore[attr-defined]
    if mode == "tls":
        c, k = ensure_selfsigned(cert or "/tmp/fi-selfsigned.crt", key or "/tmp/fi-selfsigned.key")
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(c, k)
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    real_port = httpd.server_address[1]

    ctl = ThreadingHTTPServer((host, ctl_port), CtlHandler)
    ctl.daemon_threads = True
    ctl.fault_mode = mode              # type: ignore[attr-defined]
    real_ctl = ctl.server_address[1]

    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    threading.Thread(target=ctl.serve_forever, daemon=True).start()
    if ready_file:
        with open(ready_file, "w") as f:
            json.dump({"port": real_port, "ctl_port": real_ctl, "mode": mode}, f)
    return httpd, ctl, real_port, real_ctl


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", default="ok",
                    choices=["ok", "500", "slow", "hang", "tls", "reset"])
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=18081)
    ap.add_argument("--ctl-port", type=int, default=19081)
    ap.add_argument("--delay", type=float, default=30.0, help="slow 模式延迟秒数")
    ap.add_argument("--hang", type=float, default=600.0, help="hang 模式挂住秒数")
    ap.add_argument("--cert", default=None)
    ap.add_argument("--key", default=None)
    ap.add_argument("--ready-file", default=None)
    a = ap.parse_args(argv)
    httpd, ctl, port, ctl_port = serve(a.mode, host=a.host, port=a.port, ctl_port=a.ctl_port,
                                       slow_s=a.delay, hang_s=a.hang, cert=a.cert, key=a.key,
                                       ready_file=a.ready_file)
    print(json.dumps({"mode": a.mode, "port": port, "ctl_port": ctl_port,
                      "scheme": "https" if a.mode == "tls" else "http"}), flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        httpd.shutdown()
        ctl.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
