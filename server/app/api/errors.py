"""HTTP 错误模型：统一 `{"error": {"code","message","detail","request_id"}}`（docs/02 §6.6）。"""
from __future__ import annotations

import logging
import uuid
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

log = logging.getLogger("trainlive.api")

CODE_BY_STATUS = {
    400: "invalid_schema",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    413: "payload_too_large",
    422: "unsupported_schema_version",
    429: "rate_limited",
    500: "internal_error",
    503: "db_unavailable",
}


class ApiError(Exception):
    def __init__(self, code: str, message: str, status: int = 400, detail: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.detail = detail


def error_body(code: str, message: str, *, detail: Any = None, request_id: str | None = None) -> dict:
    return {"error": {"code": code, "message": message, "detail": detail or {},
                      "request_id": request_id or uuid.uuid4().hex[:12]}}


def install_error_handlers(app: FastAPI) -> None:
    from ..models.records import EnvelopeError

    @app.exception_handler(EnvelopeError)
    async def _envelope_error(request: Request, exc: EnvelopeError):
        return JSONResponse(status_code=exc.status,
                            content=error_body(exc.code, exc.message, detail=exc.detail))

    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError):  # pragma: no cover - 由测试覆盖
        return JSONResponse(status_code=exc.status,
                            content=error_body(exc.code, exc.message, detail=exc.detail))

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException):
        if isinstance(exc.detail, dict) and "code" in exc.detail:
            body = {"error": exc.detail}
        else:
            body = error_body(CODE_BY_STATUS.get(exc.status_code, "error"), str(exc.detail))
        return JSONResponse(status_code=exc.status_code, content=body)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError):
        return JSONResponse(status_code=400, content=error_body(
            "invalid_schema", "request validation failed", detail={"errors": exc.errors()[:10]}))

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):  # pragma: no cover
        log.exception("unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse(status_code=500, content=error_body("internal_error", "internal error"))
