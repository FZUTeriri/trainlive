"""schema 默认值 / 直插可用性（verifier 实测被 `hw_samples.srv_seq NOT NULL 无默认值` 绊到）。

运维与修复脚本经常需要**直接 INSERT** 一行（不动应用）；
服务端内部的记账列（`srv_seq` 增量游标）不应该成为障碍，所以它们必须有 DEFAULT。
本文件锁死这些行为：最小列集直插能成功，且默认值语义正确。
"""
from __future__ import annotations

import uuid

import pytest
from psycopg.types.json import Jsonb

from app.db import pool
from app.models import records as R
from conftest import new_node, register_run

# 各表"直插最小列集"：只写**业务必需**列；服务端内部列（srv_seq 等）由 DEFAULT 兜底
MINIMAL_INSERTS = {
    "hw_samples": (
        "INSERT INTO hw_samples (run_id, node_id, sample_seq, ts_ms, cards) "
        "VALUES (%s, %s, %s, %s, %s) RETURNING srv_seq, interval_s, partial, host, "
        "raw_ts_ms, sample_duration_ms, field_freshness",
        lambda run_id, node_id, ts: (run_id, node_id, 1, ts,
                                     Jsonb([{"card_id": 0, "util_pct": 88.0}])),
    ),
    "metric_points": (
        "INSERT INTO metric_points (run_id, stream, step, metric, value, seq, ts_ms) "
        "VALUES (%s, 'train', 1, 'train/loss', 0.5, 1, %s) RETURNING srv_seq, raw_ts_ms",
        lambda run_id, node_id, ts: (run_id, ts),
    ),
    "events": (
        "INSERT INTO events (run_id, event_id, kind, ts_ms, seq) "
        "VALUES (%s, %s, 'note', %s, 1) RETURNING srv_seq, severity, payload",
        lambda run_id, node_id, ts: (run_id, str(uuid.uuid4()), ts),
    ),
    "assets": (
        "INSERT INTO assets (asset_id, run_id, node_id, kind, name, path, location, "
        "size_bytes, created_at_ms) VALUES (%s, %s, %s, 'checkpoint.dcp', 'direct', %s, "
        "'{}'::jsonb, 1, %s) RETURNING srv_seq",
        lambda run_id, node_id, ts: (str(uuid.uuid4()), run_id, node_id,
                                     f"/save_path/direct-{uuid.uuid4().hex[:6]}", ts),
    ),
}


def _prepare_run(client, *, prefix: str = "direct"):
    node_id, token = new_node(client, prefix=prefix)
    run = register_run(client, token, node_id=node_id)
    return node_id, token, run["run_id"]


# --------------------------------------------------------------------------- 直插
@pytest.mark.parametrize("table", sorted(MINIMAL_INSERTS))
def test_minimal_direct_insert_works(client, table):
    """最小列集直插必须成功 —— `srv_seq` 等内部列由 DEFAULT 兜底（migrations/005）。"""
    node_id, _token, run_id = _prepare_run(client)
    sql, builder = MINIMAL_INSERTS[table]
    with pool.connect() as conn, conn.cursor() as cur:
        row = cur.execute(sql, builder(run_id, node_id, R.now_ms())).fetchone()
    assert row["srv_seq"] is not None and int(row["srv_seq"]) > 0, "srv_seq 应由序列自动填充"

    # hw_samples 的其余 NOT NULL 列也必须有默认值（否则直插仍会失败）
    if table == "hw_samples":
        assert row["interval_s"] == 15
        assert row["partial"] is False
        assert row["host"] == {}
        assert row["raw_ts_ms"] is None            # 可空列保持 NULL（不伪造）
        assert row["sample_duration_ms"] is None
        assert row["field_freshness"] is None
    if table == "events":
        assert row["severity"] == "info" and row["payload"] == {}


def test_direct_inserted_row_is_visible_to_api(client):
    """直插的行必须能被正常读出来（Q9 增量 / Q6 最新值 / Q1 列表）。"""
    node_id, token, run_id = _prepare_run(client, prefix="direct2")
    with pool.connect() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO hw_samples (run_id, node_id, sample_seq, ts_ms, cards) "
            "VALUES (%s, %s, 1, %s, %s)",
            (run_id, node_id, R.now_ms(), Jsonb([{"card_id": 0, "util_pct": 91.5,
                                                  "hbm_used_pct": 80.0}])))
    latest = client.get(f"/api/v1/runs/{run_id}/hw/latest").json()["nodes"][node_id]
    assert latest["card_count"] == 1 and latest["aggregate"]["avg_util_pct"] == 91.5

    inc = client.get(f"/api/v1/runs/{run_id}/incremental?since_seq=0").json()
    assert inc["next_seq"] > 0                      # srv_seq 默认值让增量游标能推进
    assert inc["hw_latest"]["nodes"][node_id]["card_count"] == 1

    detail = client.get(f"/api/v1/runs/{run_id}").json()
    assert detail["latest_util_pct"] == 91.5        # Q1/Q2 的卡利用率也看得到直插数据


def test_srv_seq_defaults_are_declared_in_schema(client):
    """把"必须有默认值"这件事固化在 schema 层（防止将来新增内部列又忘了默认值）。"""
    with pool.connect() as conn, conn.cursor() as cur:
        rows = cur.execute(
            """SELECT table_name, column_name, column_default, is_nullable
               FROM information_schema.columns
               WHERE table_schema = 'public' AND column_name IN ('srv_seq')
               ORDER BY table_name"""
        ).fetchall()
    assert {r["table_name"] for r in rows} == {"hw_samples", "metric_points", "events", "assets"}
    for row in rows:
        assert row["column_default"] and "nextval" in row["column_default"], \
            f"{row['table_name']}.srv_seq 缺少 nextval 默认值"


def test_srv_seq_default_is_monotonic_across_tables(client):
    """默认值取的是同一个全局序列 → 跨表可比（Q9 能用一个游标跨表取增量）。"""
    node_id, _token, run_id = _prepare_run(client, prefix="direct3")
    sql_hw, build_hw = MINIMAL_INSERTS["hw_samples"]
    sql_event, build_event = MINIMAL_INSERTS["events"]
    with pool.connect() as conn, conn.cursor() as cur:
        first = cur.execute(sql_hw, build_hw(run_id, node_id, R.now_ms())).fetchone()["srv_seq"]
        second = cur.execute(sql_event, build_event(run_id, node_id, R.now_ms())).fetchone()["srv_seq"]
    assert int(second) > int(first)
