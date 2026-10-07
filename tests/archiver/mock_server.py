"""Mock 服务端：只用标准库实现 M1–M8（供 ``tests/archiver`` 与 cpu75 真机验证使用）。

它不是产品代码，但**语义必须与 docs/03 §6.4 一致**，否则测试就失去了意义：

- ``POST   /api/v1/archive/jobs``                     M1（含容量预检 409）
- ``GET    /api/v1/archive/jobs[?lease=true]``         M2（``lease=true`` 原子领取）
- ``GET    /api/v1/archive/jobs/{id}``                 M3
- ``POST   /api/v1/archive/jobs/{id}/cancel|retry``    M4 / M5
- ``PUT    /api/v1/archive/jobs/{id}/files``           M6（``relpath``/``offset``/``link_to``，支持空体探针）
- ``POST   /api/v1/archive/jobs/{id}/progress``        M7
- ``POST   /api/v1/archive/jobs/{id}/complete``        M8
- ``GET    /healthz``                                  O1

另有两个**仅测试用**的故障注入旋钮：``fault_after_chunks``（收够 N 个分块后掐断连接，模拟断网/进程被杀）
与 ``stats``（每作业累计收到字节，用于断点续传与去重的字节数证据）。
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from archiver import VERSION  # noqa: E402
from archiver.common import CHUNK, LogBuffer  # noqa: E402
from archiver.worker import (ArchiveError, ArchiveExecutor, MemoryJobStore,  # noqa: E402
                             S_ARCHIVED)


class _LimitedReader:
    """把 ``rfile`` 包装成"最多读 n 字节"的流，避免 handler 读越界。"""

    def __init__(self, rfile, length: int) -> None:
        self.rfile = rfile
        self.remaining = int(length)

    def read(self, n: int = -1) -> bytes:
        if self.remaining <= 0:
            return b""
        want = self.remaining if n is None or n < 0 else min(n, self.remaining)
        data = self.rfile.read(want)
        self.remaining -= len(data)
        return data


class MockState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.recv_bytes: Dict[str, int] = {}
        self.recv_chunks: Dict[str, int] = {}
        self.requests: Dict[str, int] = {}
        self.fault_after_chunks: Optional[int] = None
        self.fault_every_chunks: Optional[int] = None   # 周期性掐断（测试重试/续传）

    def bump(self, job_id: str, nbytes: int) -> int:
        with self.lock:
            self.recv_bytes[job_id] = self.recv_bytes.get(job_id, 0) + int(nbytes)
            self.recv_chunks[job_id] = self.recv_chunks.get(job_id, 0) + 1
            return self.recv_chunks[job_id]

    def count(self, path: str) -> None:
        with self.lock:
            self.requests[path] = self.requests.get(path, 0) + 1


class MockApi:
    def __init__(self, executor: ArchiveExecutor, *, token: Optional[str] = None,
                 state: Optional[MockState] = None) -> None:
        self.executor = executor
        self.token = token
        self.state = state or MockState()
        self.log = LogBuffer("mock")

    # -- 鉴权（节点侧 Bearer；与真实服务端一致）--
    def authorized(self, header: Optional[str]) -> bool:
        if not self.token:
            return True
        return bool(header) and header.strip() == "Bearer %s" % self.token


class _Handler(BaseHTTPRequestHandler):
    server_version = "trainlive-mock/" + VERSION
    protocol_version = "HTTP/1.1"
    api: MockApi

    # 静音默认访问日志（测试输出只保留我们自己的）；但错误仍要打印，否则排障全靠猜
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        pass

    def log_error(self, fmt: str, *args: Any) -> None:
        sys.stderr.write("[mock-server] " + (fmt % args) + "\n")

    # -- helpers --
    def _drain(self, length: int) -> None:
        """把未读的请求体读掉，避免服务端提前关连接导致客户端 ECONNRESET。"""
        remaining = int(length or 0)
        while remaining > 0:
            block = self.rfile.read(min(remaining, CHUNK))
            if not block:
                break
            remaining -= len(block)

    def _send(self, status: int, obj: Any = None) -> None:
        body = b"" if obj is None else json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _error(self, exc: ArchiveError) -> None:
        payload: Dict[str, Any] = {"code": exc.code, "message": str(exc)}
        if getattr(exc, "detail", None):
            payload["detail"] = exc.detail
        self._send(exc.http_status, payload)

    def _body_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8")) or {}
        except ValueError:
            raise ArchiveError("invalid json", code="invalid_json", http_status=400)

    def _auth_ok(self) -> bool:
        if self.api.authorized(self.headers.get("Authorization")):
            return True
        self._send(401, {"code": "unauthorized", "message": "bad or missing node token"})
        return False

    # -- routes --
    def do_GET(self) -> None:  # noqa: N802
        parts = urlsplit(self.path)
        q = parse_qs(parts.query)
        self.api.state.count(parts.path)
        if parts.path == "/healthz":
            return self._send(200, {"ok": True, "db": "ok", "version": VERSION})
        if not self._auth_ok():
            return
        try:
            if parts.path == "/api/v1/capabilities":
                # 参考执行器（archiver.worker）支持的能力集：v1.3 节点通道全量
                return self._send(200, {
                    "schema_version": "1.0", "server_version": VERSION,
                    "features": ["archive.push-upload", "archive.lease",
                                 "archive.file-state-probe", "archive.hardlink",
                                 "archive.auto-finalize", "archive.offset-mismatch-409"],
                    "limits": {"max_request_bytes": 268435456},
                    "server_ts_unix_ms": int(__import__("time").time() * 1000),
                })
            if parts.path == "/api/v1/archive/jobs":
                if q.get("lease", ["false"])[0] == "true":
                    job = self.api.executor.lease_job(
                        node_id=q.get("node_id", ["unknown"])[0],
                        lease_s=int(q.get("lease_s", ["300"])[0]),
                        job_id=(q.get("job_id") or [None])[0])
                    return self._send(200, {"jobs": [job] if job else []})
                res = self.api.executor.list_jobs(
                    state=(q.get("state") or [None])[0],
                    asset_id=(q.get("asset_id") or [None])[0],
                    limit=int(q.get("limit", ["50"])[0]))
                return self._send(200, res)
            if parts.path.startswith("/api/v1/archive/jobs/"):
                job_id = parts.path.split("/")[5]
                return self._send(200, self.api.executor.get_job(job_id))
        except ArchiveError as exc:
            return self._error(exc)
        self._send(404, {"code": "not_found", "message": parts.path})

    def do_POST(self) -> None:  # noqa: N802
        parts = urlsplit(self.path)
        self.api.state.count(parts.path)
        if not self._auth_ok():
            return
        try:
            body = self._body_json()
            if parts.path == "/api/v1/archive/lease":
                # v1.3：节点侧原子领取（Bearer，豁免 basic auth）
                # 响应形状与 server-core 实测一致：顶层 {job, resume, lease_token}
                q = parse_qs(parts.query)
                node = (q.get("node_id") or [body.get("node_id") or "unknown"])[0]
                lease_s = int((q.get("lease_s") or [body.get("lease_s") or 300])[0])
                job = self.api.executor.lease_job(node_id=node, lease_s=lease_s)
                if not job:
                    return self._send(200, {"job": None, "resume": None, "lease_token": None})
                full = self.api.executor.get_job(job["job_id"])
                resume = full.pop("resume", {"files": []})
                return self._send(200, {"job": full, "resume": resume,
                                        "lease_token": job.get("lease_token")})
            if parts.path == "/api/v1/archive/jobs":
                res = self.api.executor.create_job(
                    asset_id=body["asset_id"],
                    source_path=body["source_path"],
                    run_name=body.get("run_name"),
                    project=body.get("project"),
                    asset_name=body.get("asset_name"),
                    target_root=body.get("target_root"),
                    method=body.get("method", "auto"),
                    verify=body.get("verify", "manifest"),
                    delete_source=bool(body.get("delete_source", False)),
                    confirm_run_name=body.get("confirm_run_name"),
                    bwlimit_kbps=body.get("bwlimit_kbps"),
                    actor=body.get("actor", "ui"),
                    node_id=body.get("node_id"),
                    needed_bytes=body.get("needed_bytes"),
                    run_id=body.get("run_id"),
                    file_count=body.get("file_count"),
                )
                code = 201 if res.get("created") else 200
                return self._send(code, {"job_id": res["job"]["job_id"],
                                         "state": res["job"]["state"],
                                         "target_path": res["job"]["target_path"],
                                         "created": res.get("created"),
                                         "precheck": res.get("precheck")})
            if parts.path.startswith("/api/v1/archive/jobs/"):
                seg = parts.path.strip("/").split("/")
                job_id, action = seg[4], seg[5] if len(seg) > 5 else ""
                if action == "cancel":
                    return self._send(200, self.api.executor.cancel_job(job_id))
                if action == "retry":
                    return self._send(200, self.api.executor.retry_job(
                        job_id, force_verify=bool(body.get("force_verify"))))
                if action == "progress":
                    return self._send(200, self.api.executor.record_progress(job_id, body))
                if action == "complete":
                    return self._send(200, self.api.executor.complete_job(job_id, body))
        except ArchiveError as exc:
            return self._error(exc)
        except KeyError as exc:
            return self._send(400, {"code": "invalid_request", "message": "missing field %s" % exc})
        self._send(404, {"code": "not_found", "message": parts.path})

    def do_PUT(self) -> None:  # noqa: N802
        parts = urlsplit(self.path)
        q = parse_qs(parts.query)
        self.api.state.count(parts.path)
        if not self._auth_ok():
            return
        try:
            seg = parts.path.strip("/").split("/")
            # /api/v1/archive/jobs/<job_id>/files → ['api','v1','archive','jobs',<job_id>,'files']
            if len(seg) < 6 or seg[3] != "jobs" or seg[5] != "files":
                self._drain(int(self.headers.get("Content-Length") or 0))
                return self._send(404, {"code": "not_found", "message": parts.path})
            job_id = seg[4]
            relpath = (q.get("relpath") or [""])[0]
            offset = int((q.get("offset") or ["0"])[0])
            link_to = (q.get("link_to") or [None])[0]
            probe = (q.get("probe") or ["0"])[0] in ("1", "true", "yes")
            length = int(self.headers.get("Content-Length") or 0)

            if link_to:
                res = self.api.executor.receive_chunk(job_id, relpath, offset, None,
                                                      content_length=0, link_to=link_to)
                return self._send(200, res)
            if probe or length == 0:
                # v1.3：probe=1（或空体）只读探针，绝不截断 .part
                res = self.api.executor.receive_chunk(job_id, relpath, offset, None,
                                                      content_length=0, probe=True)
                res.setdefault("expected_bytes", None)
                return self._send(200, res)

            reader = _LimitedReader(self.rfile, length)
            res = self.api.executor.receive_chunk(
                job_id, relpath, offset, reader, content_length=length,
                content_range=self.headers.get("Content-Range"),
                lease_token=(q.get("lease_token") or [None])[0],
                total_size=int((q.get("total") or ["0"])[0]) or None)
            chunks = self.api.state.bump(job_id, int(res.get("received") or 0))

            # 故障注入：模拟断网 / agent 被杀（连接直接掐断，不返回响应）
            if self.api.state.fault_after_chunks is not None \
                    and chunks >= self.api.state.fault_after_chunks:
                self.api.log("fault injection: 第 %d 块后掐断连接", chunks, level="warn")
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                self.close_connection = True
                return
            if self.api.state.fault_every_chunks and chunks % self.api.state.fault_every_chunks == 0:
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                self.close_connection = True
                return
            return self._send(200, res)
        except ArchiveError as exc:
            self._drain(int(self.headers.get("Content-Length") or 0))
            return self._error(exc)
        except ValueError as exc:
            self._drain(int(self.headers.get("Content-Length") or 0))
            return self._send(400, {"code": "invalid_request", "message": str(exc)})

    # 归档 agent 不会用 DELETE/PATCH，显式返回 405 便于排障
    def do_DELETE(self) -> None:  # noqa: N802
        self._send(405, {"code": "method_not_allowed"})


def make_server(executor: ArchiveExecutor, *, host: str = "127.0.0.1", port: int = 0,
                token: Optional[str] = None,
                state: Optional[MockState] = None) -> ThreadingHTTPServer:
    api = MockApi(executor, token=token, state=state)
    handler = type("BoundHandler", (_Handler,), {"api": api})
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    srv.api = api            # type: ignore[attr-defined]
    return srv


def main(argv: Optional[list] = None) -> int:
    p = argparse.ArgumentParser(description="trainlive mock 归档服务端（仅测试用）")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=15002)
    p.add_argument("--root", default="/tmp/trainlive-archive")
    p.add_argument("--state", default=None, help="作业状态 JSON（跨进程复用）")
    p.add_argument("--token", default=os.environ.get("TRAINLIVE_NODE_TOKEN"))
    p.add_argument("--fault-after-chunks", type=int, default=None)
    args = p.parse_args(argv)

    os.makedirs(args.root, exist_ok=True)
    store = MemoryJobStore(args.state)
    executor = ArchiveExecutor(store, allowed_roots=[args.root],
                               logger=LogBuffer("worker"))
    srv = make_server(executor, host=args.host, port=args.port, token=args.token)
    srv.api.state.fault_after_chunks = args.fault_after_chunks
    host, port = srv.server_address[:2]
    print(json.dumps({"listening": "http://%s:%d" % (host, port), "root": os.path.abspath(args.root),
                      "state": args.state, "token_required": bool(args.token)}), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
