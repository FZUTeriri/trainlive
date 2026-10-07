"""CLI 公共引导：解析通用参数、构造 HttpClient、输出格式化。

所有 ``tools/tlive-*`` 脚本都从这里起步，保证：

- 只依赖标准库 + 本仓库的 ``archiver`` 包（CP0 无公网 PyPI，禁止第三方依赖）；
- 归档根/服务端地址/token 的取值口径与 agent 完全一致（``--server`` / ``--token-file`` /
  ``TRAINLIVE_*`` 环境变量）；
- 退出码统一：0 成功、1 业务/网络失败、2 用法错误、3 无数据（如无待办作业）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, Optional

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from archiver.http_client import ApiError, HttpClient, default_ca_file  # noqa: E402

DEFAULT_SERVER = "https://172.16.12.75:15001"
EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_NODATA = 0, 1, 2, 3


def add_common_args(p: argparse.ArgumentParser, *, token: bool = True) -> None:
    p.add_argument("--server", default=os.environ.get("TRAINLIVE_SERVER", DEFAULT_SERVER),
                   help="服务端地址（默认 %s）" % DEFAULT_SERVER)
    if token:
        p.add_argument("--token-file", default=os.environ.get("TRAINLIVE_TOKEN_FILE"),
                       help="节点 token 文件（0600）；也可用 --token / TRAINLIVE_NODE_TOKEN")
        p.add_argument("--token", default=os.environ.get("TRAINLIVE_NODE_TOKEN"))
    p.add_argument("--admin-token", default=os.environ.get("TRAINLIVE_ADMIN_TOKEN"),
                   help="管理员 token（O3/M1 等破坏性/管理动作，走 X-TL-Admin-Token）")
    p.add_argument("--basic-auth-file", help="nginx basic auth 凭据文件（user:pass）")
    p.add_argument("--ca-file", default=default_ca_file(),
                   help="内部 CA（TRAINLIVE_CA_FILE / REQUESTS_CA_BUNDLE / SSL_CERT_FILE）")
    p.add_argument("--insecure", action="store_true", help="跳过证书校验（仅排障）")
    p.add_argument("--timeout", type=float, default=30.0)
    p.add_argument("--json", action="store_true", help="以 JSON 输出（脚本可解析）")
    p.add_argument("--verbose", action="store_true")


def read_token(args: argparse.Namespace) -> Optional[str]:
    if getattr(args, "token", None):
        return args.token.strip()
    path = getattr(args, "token_file", None)
    if path and os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    return None


def basic_auth(args: argparse.Namespace) -> Optional[tuple]:
    path = getattr(args, "basic_auth_file", None)
    if not path:
        return None
    with open(path, "r", encoding="utf-8") as fh:
        line = fh.read().strip()
    user, _, pw = line.partition(":")
    return (user, pw)


def make_client(args: argparse.Namespace, *, token: bool = True) -> HttpClient:
    headers: Dict[str, str] = {}
    admin = getattr(args, "admin_token", None)
    if admin:
        headers["X-TL-Admin-Token"] = admin
    return HttpClient(args.server, token=read_token(args) if token else None,
                      basic_auth=basic_auth(args), ca_file=args.ca_file,
                      insecure=args.insecure, timeout=args.timeout,
                      logger=(lambda *a, **k: print(*a) if args.verbose else None),
                      extra_headers=headers)


def emit(args: argparse.Namespace, obj: Any, *, text: str = "") -> None:
    if getattr(args, "json", False):
        print(json.dumps(obj, ensure_ascii=False, indent=2))
    elif text:
        print(text)
    else:
        print(json.dumps(obj, ensure_ascii=False, indent=2))


def fail(msg: str, *, code: int = EXIT_FAIL, detail: Any = None) -> int:
    sys.stderr.write("错误：%s\n" % msg)
    if detail is not None:
        sys.stderr.write(json.dumps(detail, ensure_ascii=False, indent=2) + "\n")
    return code


def run(fn, *args: Any, **kw: Any) -> int:
    """统一异常处理：ApiError/OSError/KeyboardInterrupt → 退出码。"""
    try:
        return int(fn(*args, **kw) or EXIT_OK)
    except ApiError as exc:
        extra = None
        try:
            extra = json.loads(exc.body.decode("utf-8")) if exc.body else None
        except Exception:
            extra = None
        return fail("[%s] %s" % (exc.status, exc.message), detail=extra)
    except KeyboardInterrupt:
        return fail("已中断", code=130)
    except (OSError, ValueError) as exc:
        return fail(str(exc))


def human_bytes(n: Any) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "?"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024.0 or unit == "TiB":
            return "%.0f %s" % (n, unit) if unit == "B" else "%.2f %s" % (n, unit)
        n /= 1024.0
    return "%.2f TiB" % n
