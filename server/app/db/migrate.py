"""极简迁移器：按文件名顺序执行 server/migrations/*.sql，记录于 schema_migrations。

- 幂等：SQL 内部全部 IF NOT EXISTS；已记录版本跳过。
- 并发安全：pg_advisory_lock 串行化（uvicorn 多 worker 同时启动时的关键保护）。
- 不做 down 迁移（P1 阶段无此需求；回滚 = 恢复备份）。
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

import psycopg

from . import settings

log = logging.getLogger("trainlive.migrate")

ADVISORY_LOCK_KEY = 0x7A17_1E01  # 任意常量；仅用于本项目的迁移互斥


def _version_of(path: Path) -> str:
    m = re.match(r"^(\d+.*)\.sql$", path.name)
    return m.group(1) if m else path.stem


def run_migrations(dsn: str | None = None, migrations_dir: Path | None = None) -> list[str]:
    """执行未应用的迁移，返回本次应用的版本列表。"""
    directory = Path(migrations_dir or settings.migrate_dir())
    files = sorted(p for p in directory.glob("*.sql") if p.is_file())
    applied: list[str] = []
    if not files:
        log.warning("no migration files found in %s", directory)
        return applied

    with psycopg.connect(dsn or settings.dsn(), autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s)", (ADVISORY_LOCK_KEY,))
            try:
                cur.execute(
                    """CREATE TABLE IF NOT EXISTS schema_migrations (
                           version TEXT PRIMARY KEY, applied_at_ms BIGINT NOT NULL)"""
                )
                cur.execute("SELECT version FROM schema_migrations")
                done = {r[0] for r in cur.fetchall()}
                import time as _time

                for path in files:
                    version = _version_of(path)
                    if version in done:
                        continue
                    sql = path.read_text(encoding="utf-8")
                    with conn.transaction():
                        cur.execute(sql)
                        cur.execute(
                            "INSERT INTO schema_migrations (version, applied_at_ms) VALUES (%s, %s)",
                            (version, int(_time.time() * 1000)),
                        )
                    applied.append(version)
                    log.info("migration applied: %s", version)
            finally:
                cur.execute("SELECT pg_advisory_unlock(%s)", (ADVISORY_LOCK_KEY,))
    return applied


def reset_schema(dsn: str | None = None, migrations_dir: Path | None = None) -> None:
    """仅测试使用：drop 本项目的表与序列，然后重新迁移。

    显式列出表名（不用 DROP SCHEMA public），避免误伤同库里别人的对象。
    """
    tables = [
        "user_run_owners", "training_instances", "user_api_keys",
        "agent_run_owners", "agent_users", "agent_nonces", "agent_machines",
        "archive_jobs", "assets", "datasets", "hw_rollup_1m", "hw_samples",
        "metric_points", "events", "sys_snapshots", "ingest_batches",
        "client_sessions", "blobs", "runs", "nodes", "schema_migrations",
    ]
    with psycopg.connect(dsn or settings.dsn(), autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s)", (ADVISORY_LOCK_KEY,))
            try:
                for table in tables:
                    cur.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
                cur.execute("DROP SEQUENCE IF EXISTS record_seq CASCADE")
            finally:
                cur.execute("SELECT pg_advisory_unlock(%s)", (ADVISORY_LOCK_KEY,))
    run_migrations(dsn, migrations_dir)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    applied = run_migrations()
    print("applied:", ", ".join(applied) if applied else "(none, schema up to date)")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
