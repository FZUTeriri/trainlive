"""web-ui 测试夹具：注入假 store，让页面在 server-core 完成之前就能整页渲染。

关键机制：`pages.py` 通过 `from app import store` **惰性**取数（每次请求才导入），
因此这里把假 store 塞进 `sys.modules["app.store"]` 并挂到 `app` 包上即可完全接管取数，
不需要 monkeypatch 具体函数，也不依赖真实数据库。
"""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any, Iterator

import pytest

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parents[1]          # trainlive/
SERVER_DIR = REPO_ROOT / "server"         # 放 app 包的目录
WEB_DIR = REPO_ROOT / "web"

if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from fakes import FakeStore, seed_data  # noqa: E402

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


def _install_fake_store(fake: FakeStore) -> None:
    """把假 store 装进 sys.modules 与 app 包属性。"""
    import app as app_pkg  # noqa: PLC0415

    sys.modules["app.store"] = fake
    setattr(app_pkg, "store", fake)


@pytest.fixture()
def fake_store() -> Iterator[FakeStore]:
    fake = FakeStore()
    fake.seed_all()
    _install_fake_store(fake)
    try:
        yield fake
    finally:
        sys.modules.pop("app.store", None)
        try:
            import app as app_pkg  # noqa: PLC0415

            if getattr(app_pkg, "store", None) is fake:
                delattr(app_pkg, "store")
        except Exception:  # pragma: no cover - 清理失败不影响断言
            pass


@pytest.fixture()
def empty_store() -> Iterator[FakeStore]:
    """什么都不实现的 store：模拟"服务端尚未就绪"/全新部署（空库）。"""
    fake = FakeStore()
    _install_fake_store(fake)
    try:
        yield fake
    finally:
        sys.modules.pop("app.store", None)
        try:
            import app as app_pkg  # noqa: PLC0415

            if getattr(app_pkg, "store", None) is fake:
                delattr(app_pkg, "store")
        except Exception:  # pragma: no cover
            pass


@pytest.fixture()
def pages_module():
    import app.pages as pages  # noqa: PLC0415

    return pages


@pytest.fixture()
def client(fake_store: FakeStore) -> Iterator[TestClient]:
    import app.pages as pages  # noqa: PLC0415

    app = FastAPI()
    app.include_router(pages.router)
    with TestClient(app) as test_client:
        yield test_client
    # 清掉模板缓存，避免不同 TRAINLIVE_WEB_ROOT 之间串味
    pages._ENV = None


@pytest.fixture()
def empty_client(empty_store: FakeStore) -> Iterator[TestClient]:
    import app.pages as pages  # noqa: PLC0415

    app = FastAPI()
    app.include_router(pages.router)
    with TestClient(app) as test_client:
        yield test_client
    pages._ENV = None


@pytest.fixture()
def seeded(**overrides: Any):
    """构造并安装一个自定义数据集的 store（返回 store，不返回 client）。"""

    def _make(**kwargs: Any) -> FakeStore:
        data = seed_data()
        data.update(kwargs)
        fake = FakeStore()
        for name, value in data.items():
            fake.returns(name, value)
        _install_fake_store(fake)
        return fake

    return _make
