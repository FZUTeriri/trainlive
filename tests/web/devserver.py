#!/usr/bin/env python3
"""web-ui 本地预览服务器（不依赖数据库 / server-core）。

用途：在 `server-core` 的 store 尚未就绪时，用假数据把 7 个页面跑起来看效果、
截图、做端到端手测（增量轮询走 `/fragments/.../incremental` 回退路径）。

    python3 tests/web/devserver.py --port 18080 --cards 8
    # 浏览器打开 http://127.0.0.1:18080/
    # 4 卡节点（QWEN6 场景）：--cards 4
    # 无验证启用（val_interval>0、但还没有验证点）：--val-interval 500
    # 带验证数据：--with-val

它只注册 `app.pages` 的 router，因此**不会**影响任何产品代码；真实部署时由
`server/app/main.py` 以同样方式注册。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parents[1]
SERVER_DIR = REPO_ROOT / "server"

for path in (str(TESTS_DIR), str(SERVER_DIR)):
    if path not in sys.path:
        sys.path.insert(0, path)

from fakes import (  # noqa: E402
    FakeStore,
    seed_data,
    make_cards,
    make_hw_latest,
    make_hw_series,
    make_metrics,
    make_node,
    make_run,
    make_system,
)


def build_store(cards: int, val_interval: object, with_val: bool, *, minimal: bool = False) -> FakeStore:
    if minimal:
        return _minimal_store()
    data = seed_data()
    nodes = [{"node_id": "cp0", "role": "trainer", "hostname": "cp0-train-01", "ip": "10.254.83.235", "world_size": cards, "rank_offset": 0}]
    run = make_run(val_interval=val_interval, nodes=nodes)
    data["get_run"] = run
    data["list_runs"] = {"runs": [run], "next_cursor": None, "total_estimate": 1}
    data["get_run_metrics"] = make_metrics(with_val=with_val)
    data["get_run_hw_latest"] = make_hw_latest(cards)
    data["get_run_hw"] = make_hw_series(card_count=cards)
    data["list_nodes_hw_latest"] = make_hw_latest(cards)
    data["list_nodes"] = [make_node("cp0", card_count=cards)]
    data["get_run_system"] = make_system(card_count=cards)
    data["get_run_incremental"] = {
        "next_seq": 412,
        "server_ts_unix_ms": 1791387361000,
        "run": {"status": "running", "last_step": 138, "total_steps": 5000, "eta_s": 98000.0, "counters": {"records_sent_total": 8130}},
        "metrics": [
            {"stream": "train", "metric": "train/loss", "step": 138, "value": 0.8341, "ts_ms": 1791387361000},
            {"stream": "train", "metric": "train/lr", "step": 138, "value": 9.1e-06, "ts_ms": 1791387361000},
            {"stream": "train", "metric": "train/grad_norm", "step": 138, "value": 1.03, "ts_ms": 1791387361000},
        ],
        "events": [],
        "hw_latest": make_hw_latest(cards),
        "assets": [],
    }
    fake = FakeStore()
    for name, value in data.items():
        fake.returns(name, value)
    return fake


def _minimal_store() -> FakeStore:
    """真机事故现场：首次冒烟的最小 run。"""
    run = {
        "run_id": "min-smoke-0001",
        "run_name": "smoke-min",
        "project": "default",
        "status": "running",
        "counters": {"batches_total": 1, "records_applied": 1},
        "health": None,
    }
    fake = FakeStore()
    for name, value in {
        "list_projects": [],
        "list_runs": {"runs": [run], "next_cursor": None, "total_estimate": 1},
        "get_run": run,
        "get_run_metrics": {},
        "get_run_events": {},
        "get_run_hw_latest": None,
        "get_run_hw": {},
        "get_run_system": None,
        "get_run_config_raw": None,
        "get_run_assets": [],
        "get_run_incremental": {"next_seq": 1},
        "list_nodes": [],
        "list_nodes_hw_latest": {},
        "list_assets": {},
        "list_datasets": {},
        "get_dataset": None,
        "list_archive_jobs": {},
        "get_archive_job": None,
        "get_stats": {},
        "archive_usage": {},
        "create_archive_job": {},
    }.items():
        fake.returns(name, value)
    return fake


def main() -> int:
    parser = argparse.ArgumentParser(description="trainlive UI 本地预览（假数据）")
    parser.add_argument("--port", type=int, default=18080)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--cards", type=int, default=8, help="每节点卡数（QWEN6 用 4）")
    parser.add_argument("--val-interval", default="0", help="config.key_params.val_interval")
    parser.add_argument("--with-val", action="store_true", help="带 val/loss 数据")
    parser.add_argument(
        "--minimal-run",
        action="store_true",
        help="复现真机冒烟现场：最小 run（1 个 batch、counters 只有两个键、health=null、无 hw/config）",
    )
    parser.add_argument(
        "--basic-auth",
        default=None,
        metavar="USER:PASS",
        help="在应用前加一层 HTTP Basic 认证（等价于 nginx auth_basic，F12），用于验证实时轮询不会反复弹框",
    )
    args = parser.parse_args()

    val_interval: object = args.val_interval
    try:
        val_interval = int(args.val_interval)
    except ValueError:
        pass

    fake = build_store(args.cards, val_interval, args.with_val, minimal=args.minimal_run)
    sys.modules["app.store"] = fake

    import app as app_pkg  # noqa: PLC0415
    import app.pages as pages  # noqa: PLC0415

    setattr(app_pkg, "store", fake)

    from fastapi import FastAPI  # noqa: PLC0415
    import uvicorn  # noqa: PLC0415

    app = FastAPI(title="trainlive UI preview")
    app.include_router(pages.router)

    if args.basic_auth:
        import base64  # noqa: PLC0415
        import secrets  # noqa: PLC0415
        import threading  # noqa: PLC0415

        from fastapi.responses import Response  # noqa: PLC0415
        from starlette.middleware.base import BaseHTTPMiddleware  # noqa: PLC0415

        user, _, password = args.basic_auth.partition(":")
        counter = {"n": 0}
        lock = threading.Lock()

        class BasicAuthMiddleware(BaseHTTPMiddleware):
            """语义与 nginx `auth_basic` 一致；每次挑战都打日志（用于证明"只弹一次"）。"""

            async def dispatch(self, request, call_next):  # type: ignore[override]
                header = request.headers.get("authorization", "")
                if header.startswith("Basic "):
                    try:
                        decoded = base64.b64decode(header[6:]).decode("utf-8", "replace")
                        got_user, _, got_password = decoded.partition(":")
                        if secrets.compare_digest(got_user, user) and secrets.compare_digest(got_password, password):
                            return await call_next(request)
                    except Exception:
                        pass
                with lock:
                    counter["n"] += 1
                    seq = counter["n"]
                print(f"[basic-auth] challenge #{seq} -> {request.method} {request.url.path}", flush=True)
                return Response(
                    "401 Unauthorized",
                    status_code=401,
                    headers={"WWW-Authenticate": 'Basic realm="trainlive"'},
                )

        app.add_middleware(BasicAuthMiddleware)

    print(
        f"trainlive UI 预览： http://{args.host}:{args.port}/  "
        f"（卡数={args.cards}, val_interval={val_interval}, with_val={args.with_val}, basic_auth={bool(args.basic_auth)}）",
        flush=True,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
