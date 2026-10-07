"""鉴权依赖（docs/03 §2 F12）。

- 上报类：`Authorization: Bearer <node_token>` → 查 `nodes.token_sha256`（明文不落库）。
- 查询类：信任 nginx 注入的 `X-TL-User`，应用侧不做用户鉴权。
- 管理员动作：`X-TL-Admin-Token`（与环境变量常量时间比较）。
"""
from __future__ import annotations

import hmac
import logging

from fastapi import Header, Request

from ..db import queries as Q
from ..db import settings
from .errors import ApiError

log = logging.getLogger("trainlive.auth")


def bearer_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    parts = authorization.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def require_node(authorization: str | None = Header(default=None)) -> dict:
    token = bearer_token(authorization)
    if not token:
        raise ApiError("unauthorized", "missing bearer token", status=401)
    node = Q.find_node_by_token(token)
    if not node:
        raise ApiError("unauthorized", "invalid or revoked node token", status=401)
    if not node.get("enabled", True):
        raise ApiError("forbidden_node", f"node {node['node_id']} is disabled", status=403)
    return node


def require_admin(x_tl_admin_token: str | None = Header(default=None)) -> str:
    check_admin_token(x_tl_admin_token)
    return "admin"


def check_admin_token(value: str | None) -> None:
    """条件式管理员校验（例如 `delete_source=true` 的归档动作）。"""
    expected = settings.admin_token()
    if not expected:
        raise ApiError("admin_token_not_configured",
                       "server has no TRAINLIVE_ADMIN_TOKEN configured", status=503)
    if not value or not hmac.compare_digest(str(value), expected):
        raise ApiError("unauthorized", "invalid admin token", status=401)


async def request_body(request: Request) -> bytes:
    """原始请求体（二进制安全）。

    用 **async 依赖**而不是在同步端点里 `await request.body()`：FastAPI 会先执行依赖，
    再把字节注入同步端点（后者跑在线程池），因此端点保持 `def` 也能拿到裸字节。
    与 `GzipRequestMiddleware` 兼容：gzip 体在中间件层已解压。
    """
    return await request.body()


def current_user(x_tl_user: str | None = Header(default=None)) -> str | None:
    """nginx `auth_basic` 注入的用户名；仅用于审计/日志，不做鉴权。"""
    return x_tl_user
