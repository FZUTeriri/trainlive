"""零依赖自检（契约 F15：CP0 上 4 个 pip 源全部不可达 → 零依赖是硬要求）。

两条独立证据：
1. **静态**：AST 扫描本包所有 `.py`，任何非标准库顶层 import 都报出来；
2. **动态**：`python3 -S -c "import trainlive"`（`-S` 不加载 site-packages）能成功。

测试 `tests/client/test_zero_dependency.py` 会同时断言这两条。
"""

from __future__ import annotations

import ast
import importlib
import os
import pkgutil
import sys
from typing import Iterable, List, Optional, Set

# 明确禁止的第三方包（历史上装 mlflow 把 protobuf 降级过，不能再引入）
FORBIDDEN = ("requests", "urllib3", "protobuf", "google.protobuf", "msgpack",
             "yaml", "pyyaml", "numpy", "pandas", "torch", "mlflow", "websocket",
             "websockets", "redis", "pika", "httpx", "aiohttp", "flask", "fastapi")

# Python 3.9 兜底（sys.stdlib_module_names 是 3.10+）
_FALLBACK_STDLIB = {
    "abc", "argparse", "ast", "atexit", "base64", "binascii", "bisect", "builtins",
    "bz2", "calendar", "cmath", "codecs", "collections", "concurrent", "configparser",
    "contextlib", "copy", "csv", "ctypes", "dataclasses", "datetime", "decimal",
    "difflib", "dis", "email", "enum", "errno", "faulthandler", "fcntl", "filecmp",
    "fnmatch", "fractions", "ftplib", "functools", "gc", "getopt", "getpass", "glob",
    "grp", "gzip", "hashlib", "heapq", "hmac", "html", "http", "importlib", "inspect",
    "io", "ipaddress", "itertools", "json", "keyword", "linecache", "locale", "logging",
    "lzma", "math", "mimetypes", "multiprocessing", "netrc", "numbers", "operator",
    "os", "pathlib", "pickle", "pipes", "platform", "plistlib", "pprint", "profile",
    "pstats", "pty", "pwd", "py_compile", "queue", "random", "re", "readline",
    "resource", "select", "selectors", "shlex", "shutil", "signal", "site", "smtplib",
    "socket", "socketserver", "sqlite3", "ssl", "stat", "statistics", "string",
    "struct", "subprocess", "sys", "sysconfig", "tarfile", "tempfile", "textwrap",
    "threading", "time", "timeit", "token", "tokenize", "traceback", "tracemalloc",
    "types", "typing", "unicodedata", "unittest", "urllib", "uuid", "venv", "warnings",
    "wave", "weakref", "webbrowser", "xml", "xmlrpc", "zipfile", "zipimport", "zlib",
    "contextvars", "graphlib", "zoneinfo", "secrets", "tomllib", "typing_extensions",
}


def stdlib_names() -> Set[str]:
    names = getattr(sys, "stdlib_module_names", None)
    if names:
        return set(names)
    return set(_FALLBACK_STDLIB)


def package_dir() -> str:
    return os.path.dirname(os.path.abspath(__file__))


def iter_py_files(root: Optional[str] = None) -> Iterable[str]:
    root = root or package_dir()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in ("__pycache__", ".git")]
        for fn in sorted(filenames):
            if fn.endswith(".py"):
                yield os.path.join(dirpath, fn)


def top_level_imports(source: str) -> List[str]:
    """解析一个 .py 的顶层 import 模块名（相对导入已排除）。"""
    out: List[str] = []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return out
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                out.append(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                continue                     # 相对导入
            if node.module:
                out.append(node.module.split(".")[0])
    return out


def third_party_imports(root: Optional[str] = None) -> List[str]:
    """返回本包内出现的**非标准库**顶层 import（去重排序）。"""
    std = stdlib_names()
    local = {"trainlive"}
    bad: Set[str] = set()
    for path in iter_py_files(root):
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                src = fh.read()
        except Exception:
            continue
        for name in top_level_imports(src):
            if name in std or name in local:
                continue
            bad.add(name)
    return sorted(bad)


def forbidden_imports(root: Optional[str] = None) -> List[str]:
    """本包里出现的禁用第三方包（应恒为空）。"""
    found: Set[str] = set()
    for path in iter_py_files(root):
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                src = fh.read()
        except Exception:
            continue
        for name in top_level_imports(src):
            if name in FORBIDDEN:
                found.add(name)
    return sorted(found)


def public_api_missing() -> List[str]:
    """`trainlive.__all__` 里有但顶层没绑定的名字（契约 §4.3 的公开 API 必须齐全）。"""
    import trainlive
    return [n for n in getattr(trainlive, "__all__", []) if not hasattr(trainlive, n)]


def import_all() -> List[str]:
    """import 本包全部模块（证明无隐藏依赖）。返回失败列表。"""
    failures: List[str] = []
    pkg = importlib.import_module("trainlive")
    for mod in pkgutil.iter_modules([os.path.dirname(pkg.__file__)]):
        name = "trainlive.%s" % mod.name
        try:
            importlib.import_module(name)
        except Exception as exc:                          # noqa: BLE001
            failures.append("%s: %s: %s" % (name, type(exc).__name__, exc))
    return failures
