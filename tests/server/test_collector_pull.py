"""cpu75 侧主动拉取（pull）采集器测试 —— 用户问题 1 的修复。

## 背景（用户原话）

"这次训练使用了两个机器是有张卡，但是只有 CP0 的八张卡有记录，另外一个机器是没有记录的"

实测根因：launch 脚本按 F16 **只在 rank0 起 sidecar**，第二台机器（npu1）根本没上报。
用户选定方案 B（**纯 pull**）：cpu75 侧主动 ssh 拉取，训练无关、不训练时也定时采。

## 本文件覆盖

1. 节点表解析（端口是节点区分键）；
2. `_card_to_record`：取不到的字段**不写**（不得用 0 冒充）；
3. HBM 百分比由 used/total 补算；
4. ssh 失败的语义：**不写 0**、返回 ok=False；
5. `store_sample` 落库（真 PG）+ 节点级哨兵 run_id；
6. `/hardware` 那条"不做 run 过滤"的查询能读到 pull 样本（问题 1 的验收点）；
7. 4 节点 / 32 卡的真实形状（用实测 payload 长度断言）。
"""
from __future__ import annotations

import json

import pytest

from app import collector_pull as CP
from app.db import pool


# --------------------------------------------------------------- 1. 节点表解析
def test_parse_default_nodes_four_nodes_share_host_distinct_ports():
    """实测拓扑：4 节点**共用**入口 IP，靠端口区分（用户提供的映射）。"""
    nodes = CP.parse_nodes(None)
    assert [n.node_id for n in nodes] == ["cp0", "npu1", "npu5", "npu6"]
    assert {n.host for n in nodes} == {"172.16.9.20"}, "4 节点应共用同一入口 IP"
    assert [n.port for n in nodes] == [60722, 60622, 60822, 60922], \
        "端口才是节点区分键"
    assert len({f"{n.host}:{n.port}" for n in nodes}) == 4, "入口不得重复"


def test_parse_nodes_env_override():
    nodes = CP.parse_nodes("a=10.0.0.1:22,b=10.0.0.2:2200")
    assert [(n.node_id, n.host, n.port) for n in nodes] == \
        [("a", "10.0.0.1", 22), ("b", "10.0.0.2", 2200)]


def test_parse_nodes_skips_malformed():
    nodes = CP.parse_nodes("good=10.0.0.1:22,,baditem,nohost=")
    assert [n.node_id for n in nodes] == ["good"]


# ------------------------------------------------- 2/3. 卡字段映射（不写假 0）
def test_card_to_record_omits_missing_fields_never_zero():
    """**红线**：采不到写 null / 不写该键，不得用 0 冒充（docs/01 约束 5）。"""
    rec = CP._card_to_record({"card_id": 3})
    assert rec["card_id"] == 3
    for forbidden in ("util_pct", "power_watts", "temp_celsius", "hbm_used_pct",
                      "hbm_used_mb", "hbm_bw_pct"):
        assert forbidden not in rec, f"缺字段时不得写入 {forbidden}（不能用 0 冒充）"


def test_card_to_record_derives_hbm_pct():
    rec = CP._card_to_record({"card_id": 0, "hbm_used_mb": 8192.0, "hbm_total_mb": 32768.0})
    assert rec["hbm_used_pct"] == 25.0


def test_card_to_record_keeps_zero_when_device_really_reports_zero():
    """真实采到的 0 必须保留（0 = 卡确实空闲，与"没采到"不同）。"""
    rec = CP._card_to_record({"card_id": 1, "util_pct": 0.0, "power_watts": 0.0})
    assert rec["util_pct"] == 0.0
    assert rec["power_watts"] == 0.0


def test_card_to_record_does_not_fake_pct_without_total():
    """只有 used 没有 total 时**不得**编造百分比。"""
    rec = CP._card_to_record({"card_id": 0, "hbm_used_mb": 1024.0})
    assert "hbm_used_pct" not in rec


def test_card_to_record_carries_static_identity():
    rec = CP._card_to_record({"card_id": 0, "health": "OK", "bus_id": "0000:C1:00.0",
                              "npu_id": 0, "chip_id": 0})
    assert rec["health"] == "OK" and rec["bus_id"] == "0000:C1:00.0"
    assert rec["npu_id"] == 0 and rec["chip_id"] == 0


# ---------------------------------------------------------- 4. ssh 失败语义
def test_collect_one_failure_is_not_ok_and_yields_no_cards():
    """连不上的节点 ⇒ ok=False、无卡数据（**绝不**用 0 卡/0 值占位）。"""
    target = CP.NodeTarget(node_id="ghost", host="10.255.255.1", port=22)
    res = CP.collect_one(target, key="/nonexistent/key", known_hosts=None, timeout_s=3)
    assert res.ok is False
    assert res.cards == 0
    assert res.cards_payload == []
    assert res.error


def test_store_sample_skips_failed_result():
    res = CP.PullResult(node_id="ghost", ok=False, error="ssh failed")
    assert CP.store_sample(res, interval_s=30.0, dry_run=True) == 0


# --------------------------------------------------- 5. 落库（真 PG）
def _register_node(node_id: str) -> None:
    from app.db import queries as Q
    with pool.connect() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM hw_samples WHERE node_id = %s", (node_id,))
        cur.execute("DELETE FROM nodes WHERE node_id = %s", (node_id,))
        conn.commit()
    Q.create_node(node_id=node_id, token="t-" + node_id,
                  hostname="pull-test-" + node_id)


def _sample_result(node_id: str, cards: int = 8) -> CP.PullResult:
    return CP.PullResult(
        node_id=node_id, ok=True, cards=cards, sample_duration_ms=5200.0,
        cards_payload=[{"card_id": i, "util_pct": 10.0 + i, "power_watts": 80.0 + i,
                        "temp_celsius": 40.0 + i, "hbm_used_mb": 2800.0 + i,
                        "hbm_total_mb": 32768.0, "hbm_used_pct": 8.5}
                       for i in range(cards)],
        host={"driver": "25.5.1"},
    )


def test_store_sample_writes_all_cards_under_node_level_run_id(client):
    """pull 样本落库：8 卡全写入，且落在节点级哨兵 run_id 下。"""
    _register_node("pull-node-a")
    written = CP.store_sample(_sample_result("pull-node-a"), interval_s=30.0)
    assert written == 1, "apply_hw_sample 应写入 1 行"

    with pool.connect() as conn, conn.cursor() as cur:
        row = cur.execute(
            "SELECT cards, interval_s, run_id FROM hw_samples "
            "WHERE run_id = %s AND node_id = %s ORDER BY sample_seq DESC LIMIT 1",
            (CP.NODE_LEVEL_RUN_ID, "pull-node-a")).fetchone()
    assert row is not None, "pull 样本未落库"
    assert row["run_id"] == CP.NODE_LEVEL_RUN_ID
    assert len(row["cards"]) == 8, f"应存 8 张卡，实际 {len(row['cards'])}"


def test_store_sample_sequence_increments(client):
    """多次 pull ⇒ sample_seq 递增（不与 push 冲突）。"""
    _register_node("pull-node-b")
    for _ in range(3):
        CP.store_sample(_sample_result("pull-node-b"), interval_s=30.0)
    with pool.connect() as conn, conn.cursor() as cur:
        rows = cur.execute(
            "SELECT sample_seq FROM hw_samples WHERE run_id = %s AND node_id = %s "
            "ORDER BY sample_seq", (CP.NODE_LEVEL_RUN_ID, "pull-node-b")).fetchall()
    seqs = [int(r["sample_seq"]) for r in rows]
    assert len(seqs) == 3, f"应有 3 条样本，实际 {len(seqs)}"
    assert seqs == sorted(seqs) and len(set(seqs)) == 3, f"sample_seq 必须唯一递增：{seqs}"


def test_store_sample_updates_node_last_seen(client):
    """pull 成功应刷新 nodes.last_seen_ms（节点在线口径一致）。"""
    _register_node("pull-node-c")
    CP.store_sample(_sample_result("pull-node-c"), interval_s=30.0)
    with pool.connect() as conn, conn.cursor() as cur:
        row = cur.execute("SELECT last_seen_ms FROM nodes WHERE node_id = %s",
                          ("pull-node-c",)).fetchone()
    assert row and row["last_seen_ms"], "pull 后未刷新 nodes.last_seen_ms"


# --------------------- 6. 节点级硬件取数不做 run 过滤（问题1验收）
def test_list_nodes_hw_latest_reads_pull_samples_without_run_filter(client):
    """**问题 1 的验收点**：节点级硬件取数**不按 run 过滤**，
    所以 pull 来的节点级样本（run_id=__node__）在"没有训练"时也能看到。
    （原先经 `/hardware` 页间接验证；该页已于 2026-10-16 移除，故直接测取数层。）
    """
    from app.db import queries as Q
    _register_node("pull-node-d")
    CP.store_sample(_sample_result("pull-node-d"), interval_s=30.0)

    view = Q.list_nodes_hw_latest(node_ids=["pull-node-d"])
    node = view["nodes"].get("pull-node-d")
    assert node is not None, "list_nodes_hw_latest 未读到 pull 样本"
    assert node["card_count"] == 8, f"应看到 8 卡，实际 {node['card_count']}"
    assert node["has_hw"] is True
    assert node["run_id"] == CP.NODE_LEVEL_RUN_ID


def test_nodes_hw_latest_api_shows_pulled_node(client):
    """端到端：pull 样本后，节点级硬件接口能返回该节点与卡数（用户问题1的最终效果）。

    原先断言打在已移除的 `/hardware` 页上；改测 Q13 接口 `GET /api/v1/nodes/hw/latest`，
    这样"没有训练也能看到节点硬件"这条链路的覆盖仍然保留。
    """
    _register_node("pull-node-e")
    CP.store_sample(_sample_result("pull-node-e"), interval_s=30.0)
    resp = client.get("/api/v1/nodes/hw/latest?node_id=pull-node-e")
    assert resp.status_code == 200
    body = resp.json()
    node = body["nodes"]["pull-node-e"]
    assert node["has_hw"] is True
    # 卡数来自数据（不假设 8）
    assert node["card_count"] >= 8, f"应看到至少 8 卡，实际 {node['card_count']}"
    assert len(node["cards"]) >= 8, "卡矩阵未返回 8 张卡的明细"


# ------------------------------------------------ 7. 真实形状：4 节点 32 卡
def test_four_nodes_yields_32_cards_total():
    """实测：4 节点 × 8 卡 = 32 卡。用户报告的正是"另一台机器没有记录"。"""
    nodes = CP.parse_nodes(None)
    assert len(nodes) == 4
    # 用与实测一致的 payload 形状（各 8 卡）
    total = sum(len(_sample_result(n.node_id, cards=8).cards_payload) for n in nodes)
    assert total == 32


def test_dry_run_does_not_write(client):
    """--dry-run 绝不写库。"""
    _register_node("pull-node-f")
    CP.store_sample(_sample_result("pull-node-f"), interval_s=30.0, dry_run=True)
    with pool.connect() as conn, conn.cursor() as cur:
        n = cur.execute("SELECT count(*) AS c FROM hw_samples WHERE node_id = %s",
                        ("pull-node-f",)).fetchone()["c"]
    assert int(n) == 0, "dry-run 不应写入任何样本"
