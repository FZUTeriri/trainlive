"""时钟校正信息的**持久化**（migrations/006）。

背景：CP0 是 k8s Pod、宿主机从未跑 NTP，节点时钟比 cpu75 **固定慢 7288 ms 且零漂移**；
容器内无法校时（无 `CAP_SYS_TIME`）。v1 UI 不应用该偏移（单节点只是整体平移），
但**多节点必须能校正**，前提是历史数据里留着当时的偏移量 —— 批次被接受后信封就丢了。

本文件锁死这套 provenance：
1. 批次级持久化 `offset_ms` / `rtt_ms` / `skew_warn` / `synced_at_ms` / `offset_applied`；
2. 行级可反推（`ts_ms - raw_ts_ms`）；
3. `GET /runs/{id}`（Q2）与 `GET /runs/{id}/clock` 都能读到；
4. 异常 offset（> 600 s）**仍然记录原始值**，但标记 `offset_applied=false`。
"""
from __future__ import annotations

import uuid

from app.db import pool
from app.models import records as R
from conftest import auth, envelope, metric_record, new_node, register_run, send_batch

CP0_OFFSET_MS = 7288.0          # cp0-recon 实测：固定慢 7288 ms
CP0_RTT_MS = 20.0


def _send_with_clock(client, *, offset_ms: float, rtt_ms: float, skew_warn: bool,
                     steps: tuple[int, ...] = (1, 2)):
    node_id, token = new_node(client, prefix="clk")
    run = register_run(client, token, node_id=node_id, total_steps=10)
    session = f"s-{uuid.uuid4().hex[:8]}"
    records = [metric_record(step, step) for step in steps]
    env = envelope("train", records, node_id=node_id, session_id=session,
                   offset_ms=offset_ms)
    env["clock"] = {"offset_ms": offset_ms, "rtt_ms": rtt_ms,
                    "synced_at_unix_ms": R.now_ms(), "skew_warn": skew_warn}
    resp = send_batch(client, token, run["run_id"], env)
    assert resp.status_code == 200, resp.text
    return node_id, token, run, env, records


# --------------------------------------------------------------------------- 落库
def test_clock_fields_are_persisted_per_batch(client):
    node_id, _token, run, env, _records = _send_with_clock(
        client, offset_ms=CP0_OFFSET_MS, rtt_ms=CP0_RTT_MS, skew_warn=True)

    with pool.connect() as conn, conn.cursor() as cur:
        row = cur.execute(
            """SELECT clock_offset_ms, clock_rtt_ms, clock_skew_warn, clock_synced_at_ms,
                      clock_offset_applied
               FROM ingest_batches WHERE batch_id = %s""", (env["batch_id"],)).fetchone()
    assert row is not None, "批次台账应存在"
    assert row["clock_offset_ms"] == CP0_OFFSET_MS
    assert row["clock_rtt_ms"] == CP0_RTT_MS
    assert row["clock_skew_warn"] is True
    assert row["clock_synced_at_ms"] is not None
    assert row["clock_offset_applied"] is True        # 7288 ms < 600 s → 采纳


def test_row_level_offset_is_reconstructable(client):
    """行级也能反推 offset：`ts_ms - raw_ts_ms` 必须等于上报值。"""
    node_id, _token, run, _env, records = _send_with_clock(
        client, offset_ms=CP0_OFFSET_MS, rtt_ms=CP0_RTT_MS, skew_warn=True)
    with pool.connect() as conn, conn.cursor() as cur:
        rows = cur.execute(
            """SELECT ts_ms, raw_ts_ms FROM metric_points
               WHERE run_id = %s ORDER BY step""", (run["run_id"],)).fetchall()
    # 一条 metrics 记录含 3 个指标键 → 每 step 3 行；这里验证的是**每行**都能反推 offset
    assert len(rows) == len(records) * 3
    for row in rows:
        assert row["raw_ts_ms"] is not None
        assert row["ts_ms"] - row["raw_ts_ms"] == int(round(CP0_OFFSET_MS))


# --------------------------------------------------------------------------- 可查
def test_q2_exposes_clock_summary(client):
    node_id, _token, run, _env, _records = _send_with_clock(
        client, offset_ms=CP0_OFFSET_MS, rtt_ms=CP0_RTT_MS, skew_warn=True)
    detail = client.get(f"/api/v1/runs/{run['run_id']}").json()
    clock = detail["clock"]
    assert clock["offset_ms"] == CP0_OFFSET_MS
    assert clock["offset_min_ms"] == CP0_OFFSET_MS == clock["offset_max_ms"]
    assert clock["rtt_ms"] == CP0_RTT_MS
    assert clock["skew_warn"] is True and clock["any_skew_warn"] is True
    assert clock["offset_applied"] is True
    assert clock["reported_batches"] >= 1


def test_clock_endpoint_with_history(client):
    node_id, _token, run, env, _records = _send_with_clock(
        client, offset_ms=CP0_OFFSET_MS, rtt_ms=CP0_RTT_MS, skew_warn=True)
    payload = client.get(f"/api/v1/runs/{run['run_id']}/clock?history=true").json()
    assert payload["clock"]["offset_ms"] == CP0_OFFSET_MS
    entries = payload["batches"]
    assert entries, "应返回按批次的时钟明细"
    mine = next(e for e in entries if e["batch_id"] == env["batch_id"])
    assert mine["node_id"] == node_id
    assert mine["offset_ms"] == CP0_OFFSET_MS and mine["rtt_ms"] == CP0_RTT_MS
    assert mine["skew_warn"] is True and mine["offset_applied"] is True
    assert mine["n_applied"] == 2


def test_run_without_clock_reports_none_shape(client):
    """老客户端不上报 clock：形状要稳（不崩、不伪造 0）。"""
    node_id, token = new_node(client, prefix="clk0")
    run = register_run(client, token, node_id=node_id)
    env = envelope("train", [metric_record(1, 1)], node_id=node_id)
    env.pop("clock", None)
    assert send_batch(client, token, run["run_id"], env).status_code == 200
    clock = client.get(f"/api/v1/runs/{run['run_id']}").json()["clock"]
    assert clock["reported_batches"] == 0
    assert clock["offset_ms"] is None
    assert "未上报" in clock["note"]


# --------------------------------------------------------------------------- 异常值
def test_absurd_offset_recorded_but_not_applied(client):
    """|offset| > 600 s：**不用于校正**，但原始上报值必须留档（区分数据问题/时钟问题）。"""
    absurd = 900_000.0
    node_id, _token, run, env, records = _send_with_clock(
        client, offset_ms=absurd, rtt_ms=5.0, skew_warn=True, steps=(1,))
    with pool.connect() as conn, conn.cursor() as cur:
        batch = cur.execute(
            "SELECT clock_offset_ms, clock_offset_applied FROM ingest_batches WHERE batch_id = %s",
            (env["batch_id"],)).fetchone()
        row = cur.execute(
            "SELECT ts_ms, raw_ts_ms FROM metric_points WHERE run_id = %s",
            (run["run_id"],)).fetchone()
    assert batch["clock_offset_ms"] == absurd          # 留档
    assert batch["clock_offset_applied"] is False      # 未采纳
    assert row["ts_ms"] == row["raw_ts_ms"]            # 时间戳未被拉飞

    clock = client.get(f"/api/v1/runs/{run['run_id']}").json()["clock"]
    assert clock["offset_ms"] == absurd
    assert clock["offset_applied"] is False
    assert clock["any_offset_ignored"] is True
    assert abs(records[0]["ts_unix_ms"] - row["raw_ts_ms"]) == 0


def test_multi_node_offsets_are_per_run(client):
    """多节点场景：不同 run（=不同节点）各自记录自己的偏移，互不污染。"""
    node_a, _ta, run_a, _ea, _ra = _send_with_clock(client, offset_ms=0.0, rtt_ms=3.0,
                                                    skew_warn=False, steps=(1,))
    node_b, _tb, run_b, _eb, _rb = _send_with_clock(client, offset_ms=CP0_OFFSET_MS,
                                                    rtt_ms=CP0_RTT_MS, skew_warn=True,
                                                    steps=(1,))
    clock_a = client.get(f"/api/v1/runs/{run_a['run_id']}").json()["clock"]
    clock_b = client.get(f"/api/v1/runs/{run_b['run_id']}").json()["clock"]
    assert clock_a["offset_ms"] == 0.0 and clock_a["skew_warn"] is False
    assert clock_b["offset_ms"] == CP0_OFFSET_MS and clock_b["skew_warn"] is True
    assert node_a != node_b
