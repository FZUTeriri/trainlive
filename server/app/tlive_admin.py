#!/usr/bin/env python3
"""`tlive-admin` —— 运维命令行（运行记录清理等）。

**容器内运行**（生产环境推荐；容器里已有 DSN/依赖）：
    docker exec trainlive-api python -m app.tlive_admin runs list --project e2e
    docker exec trainlive-api python -m app.tlive_admin runs purge --project e2e --dry-run
    docker exec trainlive-api python -m app.tlive_admin runs purge \\
        --project e2e --project lead-smoke --project q69 \\
        --before 2026-10-08T00:00:00+08:00 --apply --confirm-purge-runs

本地/其它机器（需 `server/` 在 PYTHONPATH 且有 DSN）：
    TRAINLIVE_DB_DSN=postgresql://... python -m app.tlive_admin runs list --before 2026-10-01

安全设计：**默认 dry-run**；真删需要 `--apply` + `--confirm-purge-runs`；
至少给一个过滤条件（`--project` / `--run-id` / `--before`），不允许无过滤清库。
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone

from . import admin
from .db import migrate, pool, settings
from .models import records as R

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_REFUSED = 3


def _parse_before(value: str | None) -> int | None:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"--before 需要 ISO-8601（含时区），例如 2026-10-08T00:00:00+08:00；收到 {value!r}")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tlive-admin", description="trainlive 运维命令行")
    # 全局选项同时接受"子命令之前"和"子命令之后"两种写法：
    # 子命令侧用 SUPPRESS 默认值，避免覆盖已经解析到的全局值（argparse 经典坑）。
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--dsn", default=argparse.SUPPRESS, help="覆盖 TRAINLIVE_DB_DSN")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="以 JSON 输出（便于脚本消费）")
    common.add_argument("--no-migrate", action="store_true", default=argparse.SUPPRESS,
                        help="跳过启动时的迁移检查")

    parser.add_argument("--dsn", default=None, help="覆盖 TRAINLIVE_DB_DSN")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出（便于脚本消费）")
    parser.add_argument("--no-migrate", action="store_true", help="跳过启动时的迁移检查")
    sub = parser.add_subparsers(dest="group", required=True)

    runs = sub.add_parser("runs", help="运行记录", parents=[common])
    runs_sub = runs.add_subparsers(dest="action", required=True)

    def add_filters(target: argparse.ArgumentParser) -> None:
        target.add_argument("--project", action="append", default=[],
                            help="按项目过滤（可重复）")
        target.add_argument("--run-id", action="append", default=[], help="按 run_id 过滤（可重复）")
        target.add_argument("--before", default=None, type=_parse_before,
                            help="只匹配 started_at < 该时刻（ISO-8601 含时区）")
        target.add_argument("--limit", type=int, default=500, help="最多处理多少个 run")

    listing = runs_sub.add_parser("list", help="列出匹配的 run 及其关联行数", parents=[common])
    add_filters(listing)

    purge = runs_sub.add_parser("purge", help="清理匹配的 run（默认 dry-run）", parents=[common])
    add_filters(purge)
    purge.add_argument("--dry-run", action="store_true",
                       help="只报告不删除（**默认行为**，显式写出来便于审计）")
    purge.add_argument("--apply", action="store_true", help="真正执行删除")
    purge.add_argument("--confirm-purge-runs", dest="confirm", action="store_const",
                       const=admin.CONFIRM_PHRASE,
                       help=f"二次确认（必须与 --apply 同时给出，值为 {admin.CONFIRM_PHRASE}）")
    purge.add_argument("--force-with-jobs", action="store_true",
                       help="连同进行中的归档作业一起删（默认拒绝）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    for attr, default in (("dsn", None), ("json", False), ("no_migrate", False)):
        if not hasattr(args, attr):
            setattr(args, attr, default)
    if args.dsn:
        import os
        os.environ["TRAINLIVE_DB_DSN"] = args.dsn

    if not args.no_migrate:
        try:
            migrate.run_migrations(settings.dsn())
        except Exception as exc:  # pragma: no cover - 连不上库时给出清晰提示
            print(f"[tlive-admin] 无法连接数据库/迁移失败: {type(exc).__name__}: {exc}",
                  file=sys.stderr)
            return EXIT_REFUSED

    try:
        if args.action == "list":
            before_ms = args.before
            rows = admin.list_runs(projects=args.project, run_ids=args.run_id,
                                   before_ms=before_ms, limit=args.limit)
            if args.json:
                print(admin.dumps({"matched": len(rows), "targets": rows}))
            else:
                print(f"命中 run: {len(rows)} 个")
                for item in rows:
                    counts = item["rows"]
                    print(f"  {item['run_id']}  {item['project']}/{item['run_name']} "
                          f"[{item['status']}] start={item['started_at']} "
                          f"step={item['last_step']}/{item['total_steps']} "
                          f"metrics={counts['metric_points']} hw={counts['hw_samples']} "
                          f"events={counts['events']} assets={counts['assets']} "
                          f"jobs={counts['archive_jobs']}")
            return EXIT_OK

        before_ms = args.before
        report = admin.purge_runs(
            projects=args.project, run_ids=args.run_id, before_ms=before_ms,
            apply=bool(args.apply), confirm=args.confirm,
            force_with_jobs=bool(args.force_with_jobs), limit=args.limit,
        )
        if args.json:
            print(admin.dumps(report))
        else:
            print(admin.format_report(report))
            if report["dry_run"] and report["matched"]:
                print("\n（dry-run 结束。确认无误后加 --apply --confirm-purge-runs 执行删除。）")
        return EXIT_OK
    except admin.PurgeRefused as exc:
        print(f"[tlive-admin] 拒绝执行: {exc.reason}", file=sys.stderr)
        if exc.detail:
            print(admin.dumps({"detail": exc.detail}), file=sys.stderr)
        return EXIT_REFUSED
    finally:
        pool.close_pool()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
