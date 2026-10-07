"""运维端点 O1–O6 + 保留策略（docs/03 §6：hw_samples 90 天，hw_rollup_1m 永久）。"""
from __future__ import annotations

import uuid

from app.db import pool
from app.models import records as R
from conftest import (ADMIN, auth, envelope, hw_record, new_node, register_run, send_batch)


def _count(table: str, where: str = "TRUE", params: tuple = ()) -> int:
    with pool.connect() as conn, conn.cursor() as cur:
        return cur.execute(f"SELECT count(*) AS n FROM {table} WHERE {where}", params).fetchone()["n"]


# --------------------------------------------------------------------------- O1/O2
def test_o1_healthz_no_auth(client):
    resp = client.get("/healthz")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True and body["db"] == "ok" and body["version"]


def test_o2_capabilities(client):
    body = client.get("/api/v1/capabilities").json()
    assert body["schema_version"] == "1.0"
    assert "hw.rollup_1m" in body["features"] and "decimation.lttb" in body["features"]
    assert body["limits"]["max_batch_records"] == 1000
    assert body["retention"]["hw_samples"]["retention_days"] == 90


# --------------------------------------------------------------------------- O3/O4
def test_o3_node_token_returned_once(client):
    node_id = f"ot-{uuid.uuid4().hex[:8]}"
    resp = client.post("/api/v1/nodes", json={"node_id": node_id, "hostname": "cp0"},
                       headers=ADMIN)
    assert resp.status_code == 200
    token = resp.json()["token"]
    assert resp.json()["token_returned_once"] is True

    # 再次查询节点不会回吐 token；库里只有 sha256
    node = client.get("/api/v1/nodes").json()["nodes"]
    entry = next(n for n in node if n["node_id"] == node_id)
    assert "token" not in entry

    # 无效 node_id 形态 → 400
    assert client.post("/api/v1/nodes", json={"node_id": "BAD_ID"}, headers=ADMIN).status_code == 400
    # 缺少管理员 token → 401
    assert client.post("/api/v1/nodes", json={"node_id": "x"}).status_code == 401


def test_o4_rotate_invalidates_old_token(client):
    import hashlib
    node_id, token = new_node(client, prefix="rot")
    run = register_run(client, token, node_id=node_id)

    rotated = client.post(f"/api/v1/nodes/{node_id}/rotate-token", headers=ADMIN)
    assert rotated.status_code == 200
    new_token = rotated.json()["token"]
    assert new_token != token

    env = envelope("train", [{
        "type": "metrics", "record_id": str(uuid.uuid4()), "seq": 1,
        "ts": R.iso_from_ms(R.now_ms()), "ts_unix_ms": R.now_ms(), "mono_ns": 1,
        "stream": "train", "step": 1, "values": {"train/loss": 1.0}}], node_id=node_id)
    assert send_batch(client, token, run["run_id"], env).status_code == 401   # 旧 token 立即失效
    assert send_batch(client, new_token, run["run_id"], env).status_code == 200

    with pool.connect() as conn, conn.cursor() as cur:
        digest = cur.execute("SELECT token_sha256 FROM nodes WHERE node_id = %s",
                             (node_id,)).fetchone()["token_sha256"]
    assert digest == hashlib.sha256(new_token.encode()).hexdigest()


# --------------------------------------------------------------------------- O5/O6
def test_o5_policy(client):
    policy = client.get("/api/v1/retention/policy").json()
    assert policy["metric_points"]["retention"] == "forever"
    assert policy["hw_samples"]["retention_days"] == 90
    assert policy["hw_rollup_1m"]["retention"] == "forever"


def test_o6_retention_cleans_old_samples_but_keeps_rollup(client):
    """造 91 天前的原始采样 → 被清理；分钟聚合并存；近期采样保留。"""
    node_id, token = new_node(client, prefix="ret")
    run = register_run(client, token, node_id=node_id)
    now = R.now_ms()
    old_base = now - 91 * 86400_000
    old = [hw_record(i, i, node_id=node_id, card_count=4, ts_ms=old_base + i * 15_000,
                     util=70.0 + i) for i in range(1, 5)]
    fresh = [hw_record(100 + i, 100 + i, node_id=node_id, card_count=4,
                       ts_ms=now - 60_000 + i * 15_000, util=90.0) for i in range(1, 5)]
    send_batch(client, token, run["run_id"], envelope("hw", old + fresh, node_id=node_id))
    assert _count("hw_samples", "run_id = %s", (run["run_id"],)) == 8
    # 两组采样各跨 1–2 个分钟桶，因此只断言"聚合行存在"（永久层）
    assert _count("hw_rollup_1m", "run_id = %s", (run["run_id"],)) >= 2

    assert client.post("/api/v1/admin/retention/run", json={}).status_code == 401
    old_before = _count("hw_samples", "run_id = %s AND ts_ms < %s",
                        (run["run_id"], now - 90 * 86400_000))
    result = client.post("/api/v1/admin/retention/run", json={}, headers=ADMIN).json()
    assert result["deleted_hw_samples"] >= old_before == 4
    assert result["retention_days"] == 90

    assert _count("hw_samples", "run_id = %s", (run["run_id"],)) == 4      # 只删旧的
    assert _count("hw_rollup_1m", "run_id = %s", (run["run_id"],)) >= 2     # 聚合永久保留
    rolled = client.get(f"/api/v1/runs/{run['run_id']}/hw?bucket_s=60&metrics=util_pct").json()
    assert rolled["nodes"][node_id]["series"], "历史聚合仍可查询（永久层）"


def test_o6_custom_days(client):
    node_id, token = new_node(client, prefix="ret2")
    run = register_run(client, token, node_id=node_id)
    now = R.now_ms()
    samples = [hw_record(i, i, node_id=node_id, card_count=2, ts_ms=now - 2 * 86400_000 + i * 1000)
               for i in range(1, 3)]
    send_batch(client, token, run["run_id"], envelope("hw", samples, node_id=node_id))
    before = _count("hw_samples", "run_id = %s", (run["run_id"],))
    assert before == 2
    result = client.post("/api/v1/admin/retention/run", json={"days": 1}, headers=ADMIN).json()
    # 保留策略是**全局**的（跨 run），因此只断言本 run 的旧数据被清掉
    assert result["retention_days"] == 1 and result["deleted_hw_samples"] >= 2
    assert _count("hw_samples", "run_id = %s", (run["run_id"],)) == 0


# --------------------------------------------------------------------------- 追加运维
def test_admin_db_and_migrate(client):
    info = client.get("/api/v1/admin/db", headers=ADMIN).json()
    assert info["counts"]["runs"] >= 0 and "PostgreSQL" in info["postgres"]
    applied = client.post("/api/v1/admin/migrate", headers=ADMIN).json()
    assert isinstance(applied["applied"], list)   # 已迁移 → 空列表
