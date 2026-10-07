"""运行记录清理（运维工具，**默认 dry-run**）。

用途：交付前把验收/测试产生的 run 清干净（用户首次打开平台应看到真实数据），
以及将来运维清理失败实验。

设计要点
--------
1. **默认只报告**：`apply=False` 时一行都不删；真正删除需要
   `apply=True` + `confirm="purge-runs"` 两个条件同时满足。
2. **不允许无过滤清库**：必须至少给 `projects` / `run_ids` / `before_ms` 之一。
3. **级联干净**：按依赖顺序显式删除所有按 `run_id` 关联的表（有些表**没有**外键，
   只靠 ON DELETE CASCADE 会留下孤儿行）；`archive_jobs` 跟随 assets 删除，
   但若指向**进行中**的作业则默认拒绝，除非 `force_with_jobs=True`。
4. **可审计**：返回删除前后的行数对比 + 每个 run 的明细。
"""
from __future__ import annotations

import json
from typing import Any, Sequence

from .db import pool, queries as Q

# 依赖顺序：先删"指向别人"的，再删被指向的
RUN_SCOPED_TABLES = (
    "archive_jobs",      # → assets（显式删，便于审计）
    "assets",
    "metric_points",
    "hw_samples",
    "hw_rollup_1m",      # 无外键，必须显式删（否则留孤儿）
    "events",
    "sys_snapshots",
    "ingest_batches",    # 无外键
    "client_sessions",   # 无外键
    "blobs",             # 无外键（配置/脚本/日志）
)
ACTIVE_JOB_STATES = ("queued", "leased", "running", "verifying")
CONFIRM_PHRASE = "purge-runs"


class PurgeRefused(Exception):
    """安全闸门拒绝（调用方应把它转成明确提示，而不是当成未知错误）。"""

    def __init__(self, reason: str, detail: Any = None):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail or {}


def _where(projects: Sequence[str] | None, run_ids: Sequence[str] | None,
           before_ms: int | None) -> tuple[str, dict]:
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if projects:
        clauses.append("project = ANY(%(projects)s::text[])")
        params["projects"] = list(projects)
    if run_ids:
        clauses.append("run_id = ANY(%(run_ids)s::text[])")
        params["run_ids"] = list(run_ids)
    if before_ms is not None:
        clauses.append("started_at_ms < %(before)s")
        params["before"] = int(before_ms)
    if not clauses:
        raise PurgeRefused(
            "必须至少给一个过滤条件（--project / --run-id / --before），不允许无过滤清库")
    return " AND ".join(clauses), params


def list_runs(*, projects: Sequence[str] | None = None, run_ids: Sequence[str] | None = None,
              before_ms: int | None = None, limit: int = 500,
              cur=None) -> list[dict]:
    """列出匹配的 run，并附带各关联表的行数（dry-run 报告用）。"""
    where_sql, params = _where(projects, run_ids, before_ms)
    params["limit"] = max(1, min(int(limit or 500), 5000))
    with Q._use(cur) as c:
        rows = c.execute(
            f"""SELECT run_id, project, run_name, status, started_at_ms, finished_at_ms,
                       last_step, total_steps, provisional,
                       (SELECT count(*) FROM metric_points m WHERE m.run_id = r.run_id) AS metric_rows,
                       (SELECT count(*) FROM hw_samples h WHERE h.run_id = r.run_id) AS hw_rows,
                       (SELECT count(*) FROM hw_rollup_1m hr WHERE hr.run_id = r.run_id) AS rollup_rows,
                       (SELECT count(*) FROM events e WHERE e.run_id = r.run_id) AS event_rows,
                       (SELECT count(*) FROM assets a WHERE a.run_id = r.run_id) AS asset_rows,
                       (SELECT count(*) FROM archive_jobs j
                          JOIN assets a2 ON a2.asset_id = j.asset_id
                         WHERE a2.run_id = r.run_id) AS job_rows,
                       (SELECT count(*) FROM ingest_batches b WHERE b.run_id = r.run_id) AS batch_rows
                FROM runs r
                WHERE {where_sql}
                ORDER BY started_at_ms DESC LIMIT %(limit)s""",
            params,
        ).fetchall()
    out = []
    for row in rows:
        out.append({
            "run_id": row["run_id"],
            "project": row["project"],
            "run_name": row["run_name"],
            "status": row["status"],
            "started_at": Q.R.iso_from_ms(int(row["started_at_ms"])) if row["started_at_ms"] else None,
            "started_at_unix_ms": int(row["started_at_ms"]) if row["started_at_ms"] else None,
            "last_step": row["last_step"],
            "total_steps": row["total_steps"],
            "provisional": bool(row["provisional"]),
            "rows": {
                "metric_points": int(row["metric_rows"]),
                "hw_samples": int(row["hw_rows"]),
                "hw_rollup_1m": int(row["rollup_rows"]),
                "events": int(row["event_rows"]),
                "assets": int(row["asset_rows"]),
                "archive_jobs": int(row["job_rows"]),
                "ingest_batches": int(row["batch_rows"]),
            },
        })
    return out


def _table_counts(cur, tables: Sequence[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for table in tables:
        out[table] = int(cur.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"])
    return out


def purge_runs(*, projects: Sequence[str] | None = None, run_ids: Sequence[str] | None = None,
               before_ms: int | None = None, apply: bool = False, confirm: str | None = None,
               force_with_jobs: bool = False, limit: int = 5000) -> dict:
    """按过滤条件清理 run（默认 dry-run）。

    返回：`{dry_run, matched, will_delete|deleted, before_counts, after_counts, warnings}`
    """
    where_sql, params = _where(projects, run_ids, before_ms)
    if apply and confirm != CONFIRM_PHRASE:
        raise PurgeRefused(
            f"--apply 必须同时给 --confirm-purge-runs（当前 confirm={confirm!r}）",
            {"expected": CONFIRM_PHRASE})

    warnings: list[str] = []
    report: dict[str, Any] = {"dry_run": not apply, "filters": {
        "projects": list(projects or []), "run_ids": list(run_ids or []),
        "before_unix_ms": before_ms,
    }, "warnings": warnings}

    with pool.connect() as conn, conn.cursor() as cur:
        # 1) 选中目标（同一事务内，避免并发新数据造成的歧义）
        targets = cur.execute(
            f"SELECT run_id, project, run_name, started_at_ms FROM runs r "
            f"WHERE {where_sql} ORDER BY started_at_ms LIMIT %(limit)s FOR UPDATE",
            {**params, "limit": max(1, min(int(limit or 5000), 20000))},
        ).fetchall()
        if not targets:
            report.update({"matched": 0, "targets": [], "deleted": {}, "before_counts": {},
                           "after_counts": {}})
            conn.rollback()
            return report

        ids = [row["run_id"] for row in targets]
        detail = list_runs(projects=None, run_ids=ids, cur=cur)

        # 2) 进行中的归档作业 → 默认拒绝（避免删掉正在写的作业）
        active = cur.execute(
            """SELECT j.job_id, j.state, a.run_id FROM archive_jobs j
               JOIN assets a ON a.asset_id = j.asset_id
               WHERE a.run_id = ANY(%s::text[]) AND j.state = ANY(%s::text[])""",
            (ids, list(ACTIVE_JOB_STATES)),
        ).fetchall()
        if active and not force_with_jobs:
            raise PurgeRefused(
                f"有 {len(active)} 个进行中的归档作业指向待删 run；先取消/等作业结束，"
                f"或显式加 --force-with-jobs 一并删除",
                {"active_jobs": [dict(row) for row in active]})
        if active:
            warnings.append(f"强制删除 {len(active)} 个进行中的归档作业（--force-with-jobs）")

        total_runs = cur.execute("SELECT count(*) AS n FROM runs").fetchone()["n"]
        if len(ids) == total_runs:
            warnings.append(f"过滤器命中了库里全部 {total_runs} 个 run（请再确认一次）")

        before_counts = _table_counts(cur, RUN_SCOPED_TABLES + ("runs", "datasets"))

        if not apply:
            # dry-run：什么都不删（连事务都不提交）
            conn.rollback()
            report.update({
                "matched": len(ids), "targets": detail, "before_counts": before_counts,
                "deleted": {table: 0 for table in RUN_SCOPED_TABLES + ("runs",)},
                "after_counts": before_counts,
                "note": "dry-run：未做任何修改",
            })
            return report

        # 3) 真删：按依赖顺序显式删除
        deleted: dict[str, int] = {}
        for table in RUN_SCOPED_TABLES:
            if table == "archive_jobs":
                result = cur.execute(
                    """DELETE FROM archive_jobs j USING assets a
                       WHERE j.asset_id = a.asset_id AND a.run_id = ANY(%s::text[])""", (ids,))
            elif table == "blobs":
                result = cur.execute(
                    "DELETE FROM blobs WHERE run_id = ANY(%s::text[])", (ids,))
            else:
                result = cur.execute(
                    f"DELETE FROM {table} WHERE run_id = ANY(%s::text[])", (ids,))
            deleted[table] = result.rowcount or 0

        # datasets 是独立登记表：只解除与 run 的关联，不删条目
        detached = cur.execute(
            "UPDATE datasets SET run_id = NULL WHERE run_id = ANY(%s::text[])", (ids,)
        ).rowcount or 0
        deleted["datasets_detached"] = int(detached)

        result = cur.execute("DELETE FROM runs WHERE run_id = ANY(%s::text[])", (ids,))
        deleted["runs"] = result.rowcount or 0

        after_counts = _table_counts(cur, RUN_SCOPED_TABLES + ("runs", "datasets"))

    report.update({"matched": len(ids), "targets": detail, "deleted": deleted,
                   "before_counts": before_counts, "after_counts": after_counts})
    return report


def format_report(report: dict) -> str:
    """人读输出（含删除前后的行数对比，满足审计要求）。"""
    lines: list[str] = []
    mode = "DRY-RUN（未做任何修改）" if report.get("dry_run") else "APPLY（已执行删除）"
    lines.append(f"== 运行记录清理 · {mode} ==")
    filters = report.get("filters") or {}
    bits = []
    if filters.get("projects"):
        bits.append("projects=" + ",".join(filters["projects"]))
    if filters.get("run_ids"):
        bits.append(f"run_ids={len(filters['run_ids'])} 个")
    if filters.get("before_unix_ms"):
        bits.append("before=" + str(Q.R.iso_from_ms(int(filters["before_unix_ms"]))))
    lines.append("过滤条件: " + ("; ".join(bits) or "(无)"))
    lines.append(f"命中 run: {report.get('matched', 0)} 个")
    for item in report.get("targets") or []:
        rows = item.get("rows") or {}
        lines.append(
            f"  - {item['run_id'][:8]}… {item.get('project')}/{item.get('run_name')} "
            f"[{item.get('status')}] start={item.get('started_at')} "
            f"step={item.get('last_step')}/{item.get('total_steps')} "
            f"rows={{metrics:{rows.get('metric_points', 0)}, hw:{rows.get('hw_samples', 0)}, "
            f"events:{rows.get('events', 0)}, assets:{rows.get('assets', 0)}, "
            f"jobs:{rows.get('archive_jobs', 0)}}}")
    deleted = report.get("deleted") or {}
    if deleted:
        lines.append("删除/解绑行数:")
        for table, count in deleted.items():
            lines.append(f"  {table:18s} {count}")
    before = report.get("before_counts") or {}
    after = report.get("after_counts") or {}
    if before and after:
        lines.append("表行数对比（前 → 后）:")
        for table in before:
            lines.append(f"  {table:18s} {before[table]:>10} → {after.get(table, '-'):>10}")
    for warning in report.get("warnings") or []:
        lines.append(f"⚠️  {warning}")
    if report.get("note"):
        lines.append(report["note"])
    return "\n".join(lines)


def dumps(report: dict) -> str:
    return json.dumps(report, indent=2, ensure_ascii=False, default=str)
