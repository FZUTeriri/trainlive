"""性能自测（task-6 要求）：单批 1000 条 hw 记录写入耗时；Q1 在 5000 run 下的响应时间。

阈值给得很宽（只用来抓"数量级退化"，不做微基准）：
- 1000 条 hw 记录（8 卡宽表 + 分钟聚合合并）→ 期望 < 5 s；
- 5000 run 的列表查询 → 期望 < 1.5 s。
原始耗时通过 `-s` 打印，便于写进汇报。
"""
from __future__ import annotations

import time
import uuid

from app.db import pool
from app.models import records as R
from conftest import auth, envelope, hw_record, new_node, register_run, send_batch

HW_BATCH_RECORDS = 1000
HW_BATCH_BUDGET_S = 5.0
RUNS_SEEDED = 5000
LIST_BUDGET_S = 1.5


def test_ingest_1000_hw_records_batch(client):
    node_id, token = new_node(client, prefix="perf")
    run = register_run(client, token, node_id=node_id, total_steps=RUNS_SEEDED)
    base = R.now_ms() - HW_BATCH_RECORDS * 15_000
    records = [
        hw_record(i, i, node_id=node_id, card_count=8, ts_ms=base + i * 15_000, util=80.0)
        for i in range(1, HW_BATCH_RECORDS + 1)
    ]
    started = time.perf_counter()
    resp = send_batch(client, token, run["run_id"], envelope("hw", records, node_id=node_id))
    elapsed = time.perf_counter() - started
    print(f"\n[perf] 1000 条 hw.sample（8 卡/条）单批写入: {elapsed * 1000:.0f} ms")
    assert resp.status_code == 200, resp.text
    assert resp.json()["applied"] == {"hw.sample": HW_BATCH_RECORDS}

    with pool.connect() as conn, conn.cursor() as cur:
        rows = cur.execute("SELECT count(*) AS n FROM hw_samples WHERE run_id = %s",
                           (run["run_id"],)).fetchone()["n"]
        rollups = cur.execute("SELECT count(*) AS n FROM hw_rollup_1m WHERE run_id = %s",
                              (run["run_id"],)).fetchone()["n"]
    assert rows == HW_BATCH_RECORDS
    assert rollups >= 1
    print(f"[perf] 该批生成 {rows} 行 hw_samples / {rollups} 行 hw_rollup_1m")
    assert elapsed < HW_BATCH_BUDGET_S, f"{elapsed:.2f}s 超出预算 {HW_BATCH_BUDGET_S}s"


def test_q1_list_runs_with_5000_runs(client):
    project = f"perf-{uuid.uuid4().hex[:6]}"
    now = R.now_ms()
    with pool.connect() as conn, conn.cursor() as cur:
        before = cur.execute("SELECT count(*) AS n FROM runs").fetchone()["n"]
        if before < RUNS_SEEDED:
            cur.execute(
                """INSERT INTO runs (run_id, client_run_id, project, run_name, status,
                                     node_id, nodes, started_at_ms, last_heartbeat_ms,
                                     last_step, total_steps, last_loss, created_at_ms)
                   SELECT 'perf-' || g, 'cr-' || g, %s, 'perf-run-' || g, 'running',
                          'perf-node', '[]'::jsonb, %s - g * 1000, %s,
                          g %% 5000, 5000, 1.0 / (g %% 100 + 1), %s
                   FROM generate_series(1, %s) AS g
                   ON CONFLICT (run_id) DO NOTHING""",
                (project, now, now, now, RUNS_SEEDED),
            )
    client.get("/api/v1/projects")  # 预热连接池

    started = time.perf_counter()
    resp = client.get("/api/v1/runs?limit=50&sort=started_at&order=desc")
    elapsed = time.perf_counter() - started
    assert resp.status_code == 200
    body = resp.json()
    print(f"\n[perf] Q1（全库 {body['total_estimate']} runs, limit=50）: {elapsed * 1000:.0f} ms")
    assert len(body["runs"]) == 50
    assert body["total_estimate"] >= RUNS_SEEDED
    assert elapsed < LIST_BUDGET_S, f"{elapsed:.3f}s 超出预算 {LIST_BUDGET_S}s"

    filtered_started = time.perf_counter()
    filtered = client.get(f"/api/v1/runs?project={project}&limit=50").json()
    filtered_elapsed = time.perf_counter() - filtered_started
    print(f"[perf] Q1（project 过滤）: {filtered_elapsed * 1000:.0f} ms, "
          f"total={filtered['total_estimate']}")
    assert filtered["total_estimate"] >= 1

    detail_started = time.perf_counter()
    run_id = body["runs"][0]["run_id"]
    assert client.get(f"/api/v1/runs/{run_id}").status_code == 200
    print(f"[perf] Q2 详情: {(time.perf_counter() - detail_started) * 1000:.0f} ms")


def test_metrics_query_on_long_series(client):
    """长训曲线：5000 个 step 的 minmax 降采样必须保持 resp 有界（分批上报，批间幂等）。"""
    node_id, token = new_node(client, prefix="perfl")
    run = register_run(client, token, node_id=node_id, total_steps=5000)
    from conftest import metric_record
    chunk = 1000   # max_batch_records 上限
    for start in range(0, 5000, chunk):
        records = [
            metric_record(step, step, {"train/loss": 1.0 / (step + 1)})
            for step in range(start + 1, start + chunk + 1)
        ]
        resp = send_batch(client, token, run["run_id"],
                          envelope("train", records, node_id=node_id))
        assert resp.status_code == 200, resp.text
    started = time.perf_counter()
    payload = client.get(f"/api/v1/runs/{run['run_id']}/metrics?metrics=train/loss&max_points=2000").json()
    elapsed = time.perf_counter() - started
    points = payload["streams"]["train"][0]["points"]
    print(f"\n[perf] Q3 5000 点 → {len(points)} 点（minmax）: {elapsed * 1000:.0f} ms")
    assert payload["decimation"]["total"] == 5000
    assert len(points) <= 4000
    assert elapsed < 2.0
