"""ASGI 中间件：请求体 `Content-Encoding: gzip` 透明解压（docs/02 §3.3）。

为什么用纯 ASGI 中间件而不是在端点里读体：
客户端的批量上报一律 gzip（压缩比 ~10×），但端点声明为 `def`（同步、跑在线程池里），
无法 `await request.body()`。在 ASGI 层解压并重写信封头，端点代码完全无感知，
也不会因此把端点改成 async（保持"同步 DB + 同步端点"的单一模型）。
"""
from __future__ import annotations

import gzip
import logging
import time

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..db import settings
from .errors import error_body

log = logging.getLogger("trainlive.middleware")


class GzipRequestMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.lower(): v for k, v in scope.get("headers") or []}
        encoding = (headers.get(b"content-encoding") or b"").decode("latin-1").lower()
        if "gzip" not in encoding:
            await self.app(scope, receive, send)
            return

        body = bytearray()
        limit = settings.max_request_bytes()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            body.extend(chunk)
            if len(body) > limit:
                await JSONResponse(
                    status_code=413,
                    content=error_body("payload_too_large",
                                       f"compressed body exceeds {limit} bytes"),
                )(scope, receive, send)
                return
            if not message.get("more_body", False):
                break

        try:
            raw = gzip.decompress(bytes(body))
        except (OSError, EOFError) as exc:
            await JSONResponse(
                status_code=400,
                content=error_body("invalid_json", f"cannot gunzip request body: {exc}"),
            )(scope, receive, send)
            return

        inflate_limit = settings.max_gzip_inflate_bytes()
        if len(raw) > inflate_limit:
            await JSONResponse(
                status_code=413,
                content=error_body("payload_too_large",
                                   f"inflated body exceeds {inflate_limit} bytes"),
            )(scope, receive, send)
            return

        new_headers = [
            (k, v) for k, v in (scope.get("headers") or [])
            if k.lower() not in (b"content-encoding", b"content-length")
        ]
        new_headers.append((b"content-length", str(len(raw)).encode()))
        scope = dict(scope)
        scope["headers"] = new_headers

        consumed = False

        async def replay_receive() -> Message:
            nonlocal consumed
            if not consumed:
                consumed = True
                return {"type": "http.request", "body": raw, "more_body": False}
            return {"type": "http.request", "body": b"", "more_body": False}

        await self.app(scope, replay_receive, send)


class SlowRequestLogMiddleware:
    """把超过 `TRAINLIVE_SLOW_REQUEST_MS` 的请求打成 WARN（等价 nginx 的 `rt=`）。

    只追加日志，不改变任何响应行为；用于回答"UI 到底是哪个端点被拖慢"。
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = time.perf_counter()
        status: int | None = None

        async def send_wrapper(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message.get("status")
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            elapsed_ms = (time.perf_counter() - started) * 1000
            if elapsed_ms >= settings.slow_request_ms():
                log.warning("slow request %s %s -> %s %.0f ms",
                            scope.get("method"), scope.get("path"), status, elapsed_ms)
