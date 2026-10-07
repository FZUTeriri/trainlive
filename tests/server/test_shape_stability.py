"""响应形状稳定性（真机两次 500 的根因都是"字段时有时无"）。

规则：**凡是被页面模板用 `| fmt_int` / `| fmt_bytes` / `| fmt_pct` / `| fmt_duration`
直接消费的字段，必须恒存在且类型正确**；语义上确实未知的用 `null`（并由模板判断），
但**不能省略键**（jinja 的 Undefined 会直接 500）。

最小 run（只上报 1 批、没有 hw、没有 finish）就是真机首次冒烟的真实状态，
每个断言都从它出发。
"""
from __future__ import annotations

import uuid

from app.models import records as R
from conftest import (ADMIN, asset_record, auth, envelope, hw_record, metric_record, new_node,
                      register_run, send_batch)

RUN_COUNTER_KEYS = ("expected_missing", "missing_total", "dropped_total",
                    "parse_miss_total", "records_applied", "batches_total")
INT_COUNTER_KEYS = ("missing_total", "dropped_total", "parse_miss_total",
                    "records_applied", "batches_total")


def _minimal_run(client):
    """1 批 metrics、无 hw、无 finish 的最小 run。"""
    node_id, token = new_node(client, prefix="shape")
    run = register_run(client, token, node_id=node_id, total_steps=10)
    resp = send_batch(client, token, run["run_id"],
                      envelope("train", [metric_record(1, 1)], node_id=node_id))
    assert resp.status_code == 200
    return node_id, token, run


def _assert_run_shape(item: dict, *, label: str) -> None:
    counters = item.get("counters")
    assert isinstance(counters, dict), f"{label}: counters 必须是对象"
    for key in RUN_COUNTER_KEYS:
        assert key in counters, f"{label}: counters 缺 {key}"
    assert isinstance(counters["expected_missing"], dict), \
        f"{label}: expected_missing 必须是 dict（按 stream）"
    for key in INT_COUNTER_KEYS:
        assert isinstance(counters[key], int) and not isinstance(counters[key], bool), \
            f"{label}: counters.{key} 必须是 int，实际 {counters[key]!r}"

    health = item.get("health")
    assert isinstance(health, dict), f"{label}: health 必须是对象（不能是 null）"
    assert health.get("label") in ("ok", "warn", "bad"), f"{label}: health.label 非法"
    assert isinstance(health.get("missing_total"), int)
    assert isinstance(health.get("lost"), int)

    # 模板直接 fmt_duration / fmt_pct / fmt_int 的字段
    assert isinstance(item.get("duration_s"), (int, float)), f"{label}: duration_s 必须是数值"
    assert isinstance(item.get("eta_s"), (int, float)), f"{label}: eta_s 必须是数值"
    assert item.get("last_step") is None or isinstance(item["last_step"], int)
    assert item.get("total_steps") is None or isinstance(item["total_steps"], int)
    # 取不到就是 null（不允许用 0 冒充）——模板侧用 `| dash`/`is not none` 处理
    assert item.get("latest_util_pct") is None or isinstance(item["latest_util_pct"], (int, float))


# --------------------------------------------------------------------------- Q1
def test_q1_shape_stability_for_minimal_run(client):
    node_id, token, run = _minimal_run(client)
    listing = client.get(f"/api/v1/runs?project={run['project']}").json()
    item = next(r for r in listing["runs"] if r["run_id"] == run["run_id"])
    _assert_run_shape(item, label="Q1 最小 run")

    # 最小 run 的真实取值：只有 1 批记录，无缺口、无丢弃
    assert item["counters"]["batches_total"] == 1
    assert item["counters"]["records_applied"] == 1
    assert item["counters"]["expected_missing"] == {}
    assert item["counters"]["missing_total"] == 0
    assert item["counters"]["dropped_total"] == 0
    assert item["counters"]["parse_miss_total"] == 0
    assert item["health"] == {"label": "ok", "missing_total": 0, "dropped_total": 0,
                              "parse_miss_total": 0, "lost": 0, "loss_ratio": 0.0}
    assert item["latest_util_pct"] is None          # 没有 hw → null（不是 0）
    assert item["duration_s"] >= 0                  # running 中用 now-started 实时算
    assert item["eta_s"] == 0.0                     # 列表页不算 ETA，给数值而不是 null


def test_q1_shape_with_gaps_and_drops(client):
    """有缺口/丢弃时 counters 与 health 仍稳定，且 health 会升级为 warn/bad。"""
    node_id, token = new_node(client, prefix="shape2")
    run = register_run(client, token, node_id=node_id)
    session = f"s-{uuid.uuid4().hex[:8]}"     # 真实客户端：一个 sidecar = 一个 session
    env = envelope("hw", [hw_record(10, 10, node_id=node_id, card_count=8)],
                   node_id=node_id, session_id=session, seq_lo=10, seq_hi=10)
    send_batch(client, token, run["run_id"], env)
    # 客户端自报丢弃（P2 背压）；events 流自己的 seq 从 1 开始（每流独立计数）
    send_batch(client, token, run["run_id"], envelope("events", [{
        "type": "event", "record_id": str(uuid.uuid4()), "seq": 1,
        "ts": R.iso_from_ms(R.now_ms()), "ts_unix_ms": R.now_ms(), "mono_ns": 11000,
        "stream": "events", "event_id": str(uuid.uuid4()), "kind": "client.buffer_dropped",
        "severity": "warn", "payload": {"stream": "hw", "count": 3},
    }], node_id=node_id, session_id=session, seq_lo=1, seq_hi=1))
    hb = {
        "type": "run.heartbeat", "record_id": str(uuid.uuid4()), "seq": 12,
        "ts": R.iso_from_ms(R.now_ms()), "ts_unix_ms": R.now_ms(), "mono_ns": 12000,
        "status": "running", "counters": {"records_dropped_total": 3, "parse_miss_total": 1,
                                         "http_fail_total": 0},
    }
    assert client.post(f"/api/v1/runs/{run['run_id']}/heartbeat", json=hb,
                       headers=auth(token)).status_code == 200

    item = next(r for r in client.get(f"/api/v1/runs?project={run['project']}").json()["runs"]
                if r["run_id"] == run["run_id"])
    _assert_run_shape(item, label="Q1 有缺口 run")
    assert item["counters"]["expected_missing"]["hw"] == 9
    assert item["counters"]["missing_total"] == 9
    assert item["counters"]["dropped_total"] == 3          # records_dropped_total 归一
    assert item["counters"]["parse_miss_total"] == 1
    assert item["health"]["lost"] == 12
    assert item["health"]["label"] in ("warn", "bad")


# --------------------------------------------------------------------------- Q2
def test_q2_shape_stability(client):
    node_id, token, run = _minimal_run(client)
    detail = client.get(f"/api/v1/runs/{run['run_id']}").json()
    _assert_run_shape(detail, label="Q2 最小 run")
    for key in ("config", "launcher", "framework", "summary", "final", "tags",
                "asset_summary", "dataset_refs"):
        assert key in detail, f"Q2 缺 {key}"
    assert isinstance(detail["asset_summary"], dict)
    assert isinstance(detail["dataset_refs"], list)
    assert detail["eta_s"] >= 0


# --------------------------------------------------------------------------- Q10
def test_q10_asset_shape_stability(client):
    """资产的 `step/size_bytes/file_count/shard_count/checkpointed_iteration` 恒有值。"""
    node_id, token = new_node(client, prefix="shape3")
    run = register_run(client, token, node_id=node_id)
    rec = asset_record(node_id=node_id, path="/save_path/iter_0000007", step=7)
    rec["completeness"] = {"complete": False, "latest_iteration": 6, "expected_iteration": 7,
                           "shards_present": 120, "shards_expected": 128,
                           "metadata_present": False}
    send_batch(client, token, run["run_id"], envelope("asset", [rec], node_id=node_id))

    asset = client.get(f"/api/v1/runs/{run['run_id']}/assets").json()["assets"][0]
    assert isinstance(asset["step"], int)
    assert isinstance(asset["size_bytes"], int)
    assert isinstance(asset["file_count"], int)
    assert asset["shard_count"] == 120            # 来自 completeness
    assert asset["shard_expected"] == 128
    assert asset["checkpointed_iteration"] == 6
    assert isinstance(asset["unique_bytes"], int)
    assert isinstance(asset["dedup_ratio"], (int, float))

    # 最小资产（可选字段全缺）也不能让模板字段变 Undefined
    minimal = asset_record(node_id=node_id, path="/save_path/iter_0000008", size_bytes=10,
                           file_count=None, manifest={"file_count": 1, "total_bytes": 10})
    minimal.pop("step", None)
    send_batch(client, token, run["run_id"], envelope("asset", [minimal], node_id=node_id))
    items = client.get(f"/api/v1/runs/{run['run_id']}/assets").json()["assets"]
    plain = next(a for a in items if a["path"].endswith("iter_0000008"))
    for key in ("step", "size_bytes", "file_count", "shard_count", "shard_expected",
                "checkpointed_iteration", "unique_bytes"):
        assert isinstance(plain[key], int), f"资产缺 {key} 或类型不对"


# --------------------------------------------------------------------------- M9/M2
def test_archive_job_shape_stability(client, tmp_path, monkeypatch):
    """归档作业行（archive_job_row.html 全字段 `| fmt_*`）必须恒有数值。"""
    root = tmp_path / "arch"
    root.mkdir()
    monkeypatch.setenv("TRAINLIVE_ARCHIVE_ROOT", str(root))
    monkeypatch.setenv("TRAINLIVE_ARCHIVE_ROOTS", str(root))
    monkeypatch.setenv("TRAINLIVE_ARCHIVE_SPACE_GUARD", "0")
    node_id, token = new_node(client, prefix="shape4")
    run = register_run(client, token, node_id=node_id)
    send_batch(client, token, run["run_id"],
               envelope("asset", [asset_record(node_id=node_id, path="/save_path/iter_0000009",
                                               step=9, size_bytes=4096)], node_id=node_id))
    asset_id = client.get(f"/api/v1/runs/{run['run_id']}/assets").json()["assets"][0]["asset_id"]
    job_resp = client.post("/api/v1/archive/jobs",
                           json={"asset_id": asset_id, "target_root": str(root)})
    assert job_resp.status_code == 201, job_resp.text

    job = client.get(f"/api/v1/archive/jobs/{job_resp.json()['job_id']}").json()
    for key in ("bytes_done", "bytes_total", "rate_bps", "eta_s", "files_done", "files_total",
                "unique_bytes"):
        assert isinstance(job[key], int), f"作业 {key} 必须是 int（0 = 未开始）"
    assert isinstance(job["pct"], (int, float))
    assert isinstance(job["dedup_ratio"], (int, float))
    assert isinstance(job["asset_name"], str) and job["asset_name"]
    assert isinstance(job["current_file"], str)
    listed = client.get("/api/v1/archive/jobs").json()["jobs"]
    assert any(j["job_id"] == job["job_id"] and j["asset_name"] for j in listed)


# --------------------------------------------------------------------------- Q12/Q13
def test_q12_q13_shape_stability_without_hw(client):
    """**没有任何 hw 采样**的节点：Q12/Q13 的模板字段仍必须有值。"""
    node_id, token = new_node(client, prefix="shape5")
    nodes = client.get("/api/v1/nodes").json()["nodes"]
    node = next(n for n in nodes if n["node_id"] == node_id)
    assert isinstance(node["npu_count"], int), "npu_count 必须是 int（0 = 未上报）"
    assert isinstance(node["avg_util_pct"], (int, float))
    assert isinstance(node["avg_hbm_pct"], (int, float))
    assert node["has_hw"] is False
    assert isinstance(node["disk"], dict) and "free_bytes" in node["disk"]
    assert isinstance(node["host"], dict) and "cpu_util_pct" in node["host"]

    # 该节点还没进 Q13（没有采样）—— 这是允许的；有采样后字段同样稳定
    latest = client.get("/api/v1/nodes/hw/latest").json()["nodes"]
    assert node_id not in latest

    run = register_run(client, token, node_id=node_id)
    send_batch(client, token, run["run_id"],
               envelope("hw", [hw_record(1, 1, node_id=node_id, card_count=4)], node_id=node_id))
    latest = client.get("/api/v1/nodes/hw/latest").json()["nodes"][node_id]
    assert isinstance(latest["avg_util_pct"], (int, float))
    assert isinstance(latest["avg_hbm_pct"], (int, float))
    assert latest["card_count"] == 4
    nodes = client.get("/api/v1/nodes").json()["nodes"]
    node = next(n for n in nodes if n["node_id"] == node_id)
    assert node["has_hw"] is True and node["avg_util_pct"] > 0


# --------------------------------------------------------------------------- Q9/Q6
def test_q6_q9_shape_stability_without_hw(client):
    node_id, token, run = _minimal_run(client)
    latest = client.get(f"/api/v1/runs/{run['run_id']}/hw/latest").json()
    assert latest["nodes"] == {}            # 无 hw：空 dict 而不是 null
    inc = client.get(f"/api/v1/runs/{run['run_id']}/incremental?since_seq=0").json()
    for key in ("next_seq", "metrics", "events", "hw_latest", "run", "server_ts_unix_ms"):
        assert key in inc, f"Q9 缺 {key}"
    assert isinstance(inc["run"]["counters"], dict)
    for key in RUN_COUNTER_KEYS:
        assert key in inc["run"]["counters"], f"Q9 counters 缺 {key}"
