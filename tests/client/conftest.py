"""pytest 公共设施：把 `client/` 加入 sys.path，提供 mock 服务端与临时环境。"""

from __future__ import annotations

import os
import stat
import sys
from typing import Optional

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))          # .../trainlive
CLIENT_DIR = os.path.join(REPO, "client")
FIXTURES = os.path.join(HERE, "fixtures")
FAKE_SMI = os.path.join(HERE, "fake_smi.py")

# 测试辅助脚本必须可执行（clone 后 exec 位偶尔会丢）
try:
    os.chmod(FAKE_SMI, os.stat(FAKE_SMI).st_mode | stat.S_IXUSR | stat.S_IRUSR |
             stat.S_IWUSR | stat.S_IXGRP | stat.S_IXOTH | stat.S_IROTH)
except Exception:
    pass

if CLIENT_DIR not in sys.path:
    sys.path.insert(0, CLIENT_DIR)

# 测试会起很多 mock 服务端与连接；把 fd 上限抬高，避免 EMFILE 造成假失败
try:
    import resource
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    want = min(hard if hard != resource.RLIM_INFINITY else 8192, 8192)
    if soft < want:
        resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
except Exception:
    pass

from trainlive.config import Config                        # noqa: E402
from trainlive.runtime import Runtime                      # noqa: E402
from trainlive.util import Logger                          # noqa: E402

from mock_server import MockHTTPServer                     # noqa: E402


def client_env(**extra) -> dict:
    """子进程环境：把 client/ 放进 PYTHONPATH。"""
    env = dict(os.environ)
    env["PYTHONPATH"] = CLIENT_DIR + os.pathsep + env.get("PYTHONPATH", "")
    env.update({k: str(v) for k, v in extra.items()})
    return env


def fixture_path(name: str) -> str:
    return os.path.join(FIXTURES, name)


def read_fixture(name: str) -> str:
    with open(fixture_path(name), "r", encoding="utf-8", errors="replace") as fh:
        return fh.read()


def fixture_lines(name: str) -> list:
    """按数据行返回（跳过以 `#` 开头的注释行）。"""
    return [ln for ln in read_fixture(name).splitlines() if not ln.startswith("#")]


def fixture_data(name: str) -> str:
    """fixture 的数据部分（去掉说明注释行），用于喂给解析器。"""
    return "\n".join(fixture_lines(name)) + "\n"


@pytest.fixture(autouse=True)
def _cleanup_runtimes():
    """每个用例后强制关闭它启动的 Runtime（防止 socket/线程/文件描述符泄漏）。"""
    yield
    try:
        from trainlive.runtime import _RUNTIMES, set_current
        for rt in list(_RUNTIMES):
            try:
                rt.close(budget_s=0.3)
            except Exception:
                pass
        _RUNTIMES.clear()
        set_current(None)
    except Exception:
        pass


@pytest.fixture
def fixtures_dir() -> str:
    return FIXTURES


@pytest.fixture
def mock_server():
    servers = []

    def _make(**kw) -> MockHTTPServer:
        srv = MockHTTPServer(**kw)
        srv.start()
        servers.append(srv)
        return srv

    yield _make
    for s in servers:
        try:
            s.stop()
        except Exception:
            pass


@pytest.fixture
def tmp_cfg(tmp_path):
    def _make(server: Optional[str] = None, **over) -> Config:
        base = dict(
            server=server or "http://127.0.0.1:1",     # 默认不可达端口
            node_id="cp0",
            project="test-project",
            run_name="test-run",
            hw_enabled=False,
            buffer_dir=str(tmp_path / "buffer"),
            # 故障注入测试要快：超时调小
            connect_timeout_s=0.3,
            read_timeout_s=0.5,
            total_deadline_s=1.5,
            backoff_base_s=0.05,
            backoff_cap_s=0.2,
            max_attempts=3,
            heartbeat_interval_s=3600.0,
            metric_max_wait_s=0.2,
            hw_max_wait_s=0.2,
            poll_interval_s=0.05,
            flush_timeout_s=1.0,
            log_level="warn",
        )
        base.update(over)
        cfg = Config(**base)
        cfg.node_id_explicit = True
        return cfg

    return _make


@pytest.fixture
def quiet_logger():
    return Logger("test", "error")
