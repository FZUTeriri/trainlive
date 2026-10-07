"""零依赖证明（F15：CP0 上 4 个 pip 源全不可达 → 零依赖是**硬要求**）。

三重证据：
1. 静态 AST 扫描：本包所有 `.py` 的顶层 import 全部属于标准库；
2. 动态：`python3 -S -c "import trainlive"`（`-S` 不加载 site-packages）成功，且全部子模块可导入；
3. 显式黑名单：`requests`/`urllib3`/`protobuf`/`msgpack`/`yaml` 一个都不出现。
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from conftest import CLIENT_DIR, client_env
from trainlive import selfcheck


def test_no_third_party_top_level_imports():
    bad = selfcheck.third_party_imports()
    assert bad == [], "出现非标准库 import：%s" % bad


def test_forbidden_packages_absent():
    bad = selfcheck.forbidden_imports()
    assert bad == [], "出现禁用包：%s" % bad


def test_all_modules_importable():
    failures = selfcheck.import_all()
    assert failures == [], failures


def test_public_api_complete():
    """`__all__` 里的名字必须真的在顶层绑好（历史 bug：finish/flush/heartbeat）。"""
    import trainlive
    missing = selfcheck.public_api_missing()
    assert missing == [], "公开 API 未绑定：%s" % missing
    for name in ("init", "log_metrics", "log_event", "register_asset", "finish",
                 "flush", "heartbeat", "current_run", "note"):
        assert hasattr(trainlive, name)


def test_import_without_site_packages():
    """`-S`（不加载 site-packages）下也能 import —— 证明真的零依赖。"""
    p = subprocess.run(
        [sys.executable, "-S", "-c",
         "import sys; sys.path.insert(0, %r); import trainlive; "
         "print(trainlive.__version__)" % CLIENT_DIR],
        capture_output=True, text=True, env={"PATH": os.environ.get("PATH", ""),
                                             "HOME": os.environ.get("HOME", "")},
        timeout=60)
    assert p.returncode == 0, p.stderr
    assert p.stdout.strip() == "0.1.0"


def test_import_is_cheap_and_io_free():
    """导入期不做 IO、不起线程（docs/02 §4.1）。"""
    code = (
        "import sys, threading, time\n"
        "sys.path.insert(0, %r)\n" % CLIENT_DIR +
        "before = set(t.ident for t in threading.enumerate())\n"
        "t0 = time.perf_counter()\n"
        "import trainlive\n"
        "dt = time.perf_counter() - t0\n"
        "after = set(t.ident for t in threading.enumerate())\n"
        "print('%.1f %d' % (dt * 1000, len(after - before)))\n"
    )
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                       env=client_env(), timeout=60)
    assert p.returncode == 0, p.stderr
    ms, threads = p.stdout.split()
    assert float(ms) < 500, "import trainlive 耗时 %.1f ms 过长" % float(ms)
    assert int(threads) == 0, "导入期不得起线程"


def test_stdlib_scan_covers_all_files():
    files = list(selfcheck.iter_py_files())
    assert len(files) >= 12, "扫描到的文件数太少，可能路径写错：%s" % files
    names = {os.path.basename(f) for f in files}
    for expected in ("__init__.py", "__main__.py", "config.py", "parser.py",
                     "collector_npu.py", "node_identity.py", "transport.py",
                     "buffer.py", "pipeline.py", "records.py", "runtime.py",
                     "assets.py", "datasets.py", "snapshot.py", "selfcheck.py",
                     "util.py"):
        assert expected in names, "缺模块 %s" % expected
