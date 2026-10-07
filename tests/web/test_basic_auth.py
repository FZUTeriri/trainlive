"""nginx `auth_basic`（F12）下的实时刷新验证。

**要证明的浏览器行为**（Lead 提问 ⑤）：

1. 第一次访问收到 `401 + WWW-Authenticate: Basic`，浏览器弹**一次**登录框；
2. 凭据被缓存后，**同源**的后续请求都会自动带上 `Authorization` —— 包括
   HTMX 的 XHR（片段轮询）与 `live.js` 的 `fetch(..., {credentials:'same-origin'})`
   （增量轮询），以及 `/static/*` 资源；
3. 因此 2 s 轮询**不会周期性触发认证挑战**（不会反复弹框）。

本用例用 Basic-auth 中间件 + httpx 复现"未认证 → 已缓存凭据"两个阶段，
并在**服务端计数 401 挑战次数**：阶段 A 恰好 1 次，阶段 B 全部 200 且计数不增。

> 无法在本机跑真浏览器（沙箱禁用 Chrome），所以这里验证的是**服务端可判定的事实**
> （挑战次数 / 响应码 / 缓存头）；真机浏览器行为由 verifier 在部署后复核。
"""

from __future__ import annotations

import base64
import secrets
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.responses import Response
from fastapi.testclient import TestClient
from starlette.middleware.base import BaseHTTPMiddleware

from test_server_core_shapes import core_seed

USER = "viewer"
PASSWORD = "readonly-pw"


def auth_headers(user: str = USER, password: str = PASSWORD) -> dict[str, str]:
    """模拟浏览器**已缓存凭据**后每次请求自动带上的 Authorization 头。"""
    token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}

POLL_TARGETS = [
    "/",
    "/runs",
    "/runs/01J8ZQ7K3M9WQ2V0",
    "/hardware",
    "/models",
    "/datasets",
    "/datasets/3b4c5d6e7f80491a9b2c3d4e5f6a7b8c",
    "/fragments/run-cards?status=running&limit=12",  # HTMX 每 5 s
    "/fragments/runs/01J8ZQ7K3M9WQ2V0/events?limit=200",  # HTMX 每 10 s
    "/fragments/runs/01J8ZQ7K3M9WQ2V0/assets",  # HTMX 每 10 s
    "/fragments/hw-matrix?node=cp0",  # HTMX 每 5 s
    "/fragments/runs/01J8ZQ7K3M9WQ2V0/metrics",  # JSON
    "/fragments/runs/01J8ZQ7K3M9WQ2V0/incremental?since_seq=0",  # 2 s 轮询
    "/static/css/app.css",
    "/static/js/live.js",
    "/static/vendor/echarts.min.js",
    "/static/vendor/codemirror6.bundle.js",
]


class BasicAuthMiddleware(BaseHTTPMiddleware):
    """等价于 nginx `auth_basic`：无/错凭据 ⇒ 401 + WWW-Authenticate（并计数）。"""

    def __init__(self, app: Any, state: dict) -> None:
        super().__init__(app)
        self.state = state

    async def dispatch(self, request, call_next):  # type: ignore[override]
        header = request.headers.get("authorization", "")
        if header.startswith("Basic "):
            try:
                decoded = base64.b64decode(header[6:]).decode("utf-8", "replace")
                user, _, password = decoded.partition(":")
                ok = secrets.compare_digest(user, USER) and secrets.compare_digest(password, PASSWORD)
            except Exception:
                ok = False
            if ok:
                return await call_next(request)
        self.state["challenges"] += 1
        return Response(
            "401 Unauthorized",
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="trainlive"'},
        )


@pytest.fixture()
def guarded_app(seeded):
    """带 basic auth 的页面 app（数据用 server-core 真形状）。"""
    import app.pages as pages

    seeded(**core_seed())
    app = FastAPI()
    app.add_middleware(BasicAuthMiddleware, state={"challenges": 0})
    app.include_router(pages.router)
    yield app, pages
    pages._ENV = None


def test_unauthenticated_gets_single_challenge(guarded_app):
    """阶段 A：没有凭据 ⇒ 401 + WWW-Authenticate（浏览器据此弹一次登录框）。"""
    app, _pages = guarded_app
    with TestClient(app) as client:
        response = client.get("/")
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == 'Basic realm="trainlive"'
    assert app.user_middleware  # 中间件确实生效


def test_wrong_credentials_are_challenged(guarded_app):
    app, _pages = guarded_app
    with TestClient(app, headers=auth_headers(USER, "wrong")) as client:
        assert client.get("/").status_code == 401


def test_polling_after_credentials_cached_never_rechallenges(guarded_app):
    """阶段 B：凭据已缓存 ⇒ 所有轮询目标 200，且 401 挑战次数**不增加**。

    这正是"basic auth 打开后 2 s 轮询不会再弹登录框"的服务端侧证据。
    """
    app, _pages = guarded_app
    state = None
    for middleware in app.user_middleware:
        if middleware.cls is BasicAuthMiddleware:
            state = middleware.kwargs.get("state")
    assert state is not None

    # 先制造一次"未认证"请求（= 浏览器第一次弹框）
    with TestClient(app) as anon:
        assert anon.get("/").status_code == 401
    challenges_after_prompt = state["challenges"]
    assert challenges_after_prompt == 1

    with TestClient(app, headers=auth_headers()) as client:
        for path in POLL_TARGETS:
            response = client.get(path)
            assert response.status_code == 200, f"{path} 在已认证会话下返回 {response.status_code}"
        # 再模拟 3 轮 2 s 增量轮询（浏览器会复用缓存凭据）
        for since in (0, 412, 900):
            assert client.get(f"/fragments/runs/01J8ZQ7K3M9WQ2V0/incremental?since_seq={since}").status_code == 200

    assert state["challenges"] == challenges_after_prompt, (
        f"已认证会话里又出现了 {state['challenges'] - challenges_after_prompt} 次认证挑战 —— "
        "真机上会表现为轮询反复弹登录框"
    )


def test_pages_ignore_nginx_user_header_safely(guarded_app):
    """nginx 会注入 `X-TL-User`；页面层不据此做任何渲染分支（F12：应用侧不鉴权）。"""
    app, _pages = guarded_app
    with TestClient(app, headers=auth_headers()) as client:
        plain = client.get("/runs").text
        injected = client.get("/runs", headers={"X-TL-User": "<script>alert(1)</script>"}).text
    assert plain == injected, "X-TL-User 不得影响页面输出"


def test_polling_endpoints_are_not_cached(guarded_app):
    """轮询响应必须 no-store，否则浏览器/代理会拿旧数据当新数据（实时性直接失效）。"""
    app, _pages = guarded_app
    with TestClient(app, headers=auth_headers()) as client:
        for path in (
            "/",
            "/runs",
            "/runs/01J8ZQ7K3M9WQ2V0",
            "/fragments/runs/01J8ZQ7K3M9WQ2V0/incremental?since_seq=0",
            "/fragments/run-cards",
        ):
            assert client.get(path).headers.get("cache-control") == "no-store", path


def test_authenticated_static_assets_are_private_cached(guarded_app):
    """静态资源在 auth_basic 之后 ⇒ `private`（不是 `public`），避免共享缓存存下受保护内容。"""
    app, _pages = guarded_app
    with TestClient(app, headers=auth_headers()) as client:
        for path, expect in (
            ("/static/vendor/echarts.min.js", "max-age=604800"),
            ("/static/css/app.css", "max-age=300"),
        ):
            cache = client.get(path).headers.get("cache-control", "")
            assert cache.startswith("private,"), f"{path} 的 Cache-Control 应为 private: {cache!r}"
            assert expect in cache
