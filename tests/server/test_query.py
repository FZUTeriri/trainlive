"""查询端点 Q1–Q15：分页 / 降采样 / 增量正确性 / val 缺失降级。"""
from __future__ import annotations

import uuid

from app.db import pool
from app.models import records as R
from conftest import (ADMIN, auth, envelope, event_record, hw_record, metric_record,
                      new_node, register_run, send_batch)


def _seed_run(client, *, steps: int = 60, node_id: str | None = None, cards: int = 8,
              interval_ms: int = 1000, with_val: bool = False):
    node_id, token = new_node(client, prefix="q") if node_id is None else (node_id, None)
    if token is None:
        raise AssertionError("token required")
    run = register_run(client, token, node_id=node_id, total_steps=steps)
    base = R.now_ms() - steps * interval_ms
    metrics = []
    for step in range(1, steps + 1):
        values = {"train/loss": 2.0 / (step ** 0.5), "train/lr": 1e-5, "train/grad_norm": 0.5 + step % 7}
        if step % 3 == 0:
            values["train/iteration_time_ms"] = 45000.0
        metrics.append(metric_record(step, step, values, ts_ms=base + step * interval_ms))
    send_batch(client, token, run["run_id"], envelope("train", metrics, node_id=node_id))
    if with_val:
        val = metric_record(60, 61, {"val/loss": 0.0248}, stream="val",
                            ts_ms=base + 60 * interval_ms)
        send_batch(client, token, run["run_id"], envelope("val", [val], node_id=node_id))
    hw = []
    for index in range(1, 21):
        hw.append(hw_record(index, 100 + index, node_id=node_id, card_count=cards,
                            ts_ms=base + index * 15000, util=80.0 + index % 10))
    send_batch(client, token, run["run_id"], envelope("hw", hw, node_id=node_id))
    events = [event_record(200, "checkpoint.saved", step=10),
              event_record(201, "train.oom", step=20, severity="error")]
    send_batch(client, token, run["run_id"], envelope("events", events, node_id=node_id))
    return node_id, token, run


# --------------------------------------------------------------------------- Q1
def test_q1_list_and_cursor(client):
    node_id, token, run = _seed_run(client, steps=5)
    listing = client.get(f"/api/v1/runs?project={run.get('project') or ''}")
    assert listing.status_code == 200
    body = listing.json()
    assert body["total_estimate"] >= 1
    assert any(r["run_id"] == run["run_id"] for r in body["runs"])
    row = next(r for r in body["runs"] if r["run_id"] == run["run_id"])
    assert row["last_loss"] is not None and row["progress_pct"] is not None

    paged = client.get("/api/v1/runs?limit=2").json()
    assert len(paged["runs"]) == 2
    if paged["next_cursor"]:
        page2 = client.get(f"/api/v1/runs?limit=2&cursor={paged['next_cursor']}").json()
        ids1 = {r["run_id"] for r in paged["runs"]}
        ids2 = {r["run_id"] for r in page2["runs"]}
        assert not (ids1 & ids2), "cursor pagination must not repeat rows"


def test_q1_filters(client):
    node_id, token, run = _seed_run(client, steps=3)
    assert client.get(f"/api/v1/runs?node_id={node_id}").json()["runs"]
    assert client.get("/api/v1/runs?status=running").status_code == 200
    assert client.get("/api/v1/runs?q=no-such-run-xyz").json()["runs"] == []


# --------------------------------------------------------------------------- Q2
def test_q2_run_detail_has_counts_and_hw(client):
    node_id, token, run = _seed_run(client, steps=10)
    detail = client.get(f"/api/v1/runs/{run['run_id']}").json()
    assert detail["run_id"] == run["run_id"]
    assert detail["config"]["key_params"]["train_iters"] == 10
    assert detail["latest_hw"]["nodes"][node_id]["card_count"] == 8
    assert detail["asset_summary"]["count"] == 0
    assert "eta_s" in detail and detail["counters"]
    assert client.get("/api/v1/runs/does-not-exist").status_code == 404


# --------------------------------------------------------------------------- Q3
def test_q3_metrics_and_decimation(client):
    node_id, token, run = _seed_run(client, steps=200)
    full = client.get(f"/api/v1/runs/{run['run_id']}/metrics?metrics=train/loss&decimation=none",
                      ).json()
    points = full["streams"]["train"][0]["points"]
    assert len(points) == 200

    limited = client.get(f"/api/v1/runs/{run['run_id']}/metrics?metrics=train/loss&max_points=20"
                         ).json()
    assert len(limited["streams"]["train"][0]["points"]) <= 40   # minmax 每桶最多保留 4 点
    assert limited["decimation"]["returned"] < limited["decimation"]["total"]

    lttb = client.get(f"/api/v1/runs/{run['run_id']}/metrics?metrics=train/loss&max_points=20&decimation=lttb"
                      ).json()
    assert len(lttb["streams"]["train"][0]["points"]) <= 22

    spikes = [1.0] * 100
    spikes[50] = 99.0
    from app.db.queries import decimate_points
    minmax = decimate_points([[i, v, 0] for i, v in enumerate(spikes)], max_points=20,
                             mode="minmax")
    assert any(abs(p[1] - 99.0) < 1e-9 for p in minmax), "minmax 必须保留尖峰"


def test_q3_streams_and_val_and_csv(client):
    node_id, token, run = _seed_run(client, steps=30, with_val=True)
    both = client.get(f"/api/v1/runs/{run['run_id']}/metrics?stream=train,val&metrics=train/loss,val/loss").json()
    assert "train" in both["streams"] and "val" in both["streams"]
    assert both["streams"]["val"][0]["points"][-1][1] == 0.0248
    csv = client.get(f"/api/v1/runs/{run['run_id']}/metrics?metrics=train/loss&format=csv")
    assert csv.status_code == 200 and csv.headers["content-type"].startswith("text/csv")
    assert csv.text.splitlines()[0] == "stream,metric,step,value,ts_unix_ms"


def test_q3_no_val_series_when_validation_disabled(client):
    """F7/F14：`val_interval=0` 的 run 不得产生伪造的 val/loss 数据。"""
    node_id, token, run = _seed_run(client, steps=10, with_val=False)
    payload = client.get(f"/api/v1/runs/{run['run_id']}/metrics?stream=train,val").json()
    assert "val" not in payload["streams"] or payload["streams"]["val"] == []
    config = client.get(f"/api/v1/runs/{run['run_id']}/config").json()
    assert config["key_params"]["train_iters"] == 10


# --------------------------------------------------------------------------- Q4/Q5/Q6/Q7
def test_q4_events_filter(client):
    node_id, token, run = _seed_run(client, steps=5)
    all_events = client.get(f"/api/v1/runs/{run['run_id']}/events").json()["events"]
    assert len(all_events) == 2
    only_oom = client.get(f"/api/v1/runs/{run['run_id']}/events?kind=train.oom").json()["events"]
    assert len(only_oom) == 1 and only_oom[0]["severity"] == "error"
    assert only_oom[0]["payload"] is not None


def test_q5_hw_series_and_aggregate(client):
    node_id, token, run = _seed_run(client, steps=5, cards=4)
    payload = client.get(f"/api/v1/runs/{run['run_id']}/hw?metrics=util_pct&cards=0,1").json()
    node = payload["nodes"][node_id]
    assert {s["card"] for s in node["series"]} == {0, 1}
    assert {a["metric"].split("/")[0] for a in node["aggregate"]} <= {"avg", "max", "sum"}
    assert payload["interval_s"] == 15.0


def test_q5_gap_detection(client):
    node_id, token = new_node(client)
    run = register_run(client, token, node_id=node_id)
    base = R.now_ms() - 600_000
    samples = [hw_record(1, 1, node_id=node_id, card_count=4, ts_ms=base),
               hw_record(2, 2, node_id=node_id, card_count=4, ts_ms=base + 15_000),
               # 跳过 4 个采样点（60 s）
               hw_record(7, 7, node_id=node_id, card_count=4, ts_ms=base + 90_000)]
    send_batch(client, token, run["run_id"], envelope("hw", samples, node_id=node_id))
    payload = client.get(f"/api/v1/runs/{run['run_id']}/hw?metrics=util_pct").json()
    assert payload["gaps"], "gap expected"
    assert payload["gaps"][0]["missing_samples"] == 4


def test_q5_rollup_60s(client):
    node_id, token = new_node(client)
    run = register_run(client, token, node_id=node_id)
    # 4 次采样必须落在同一个分钟桶内（否则分钟聚合会被拆成两行）
    base = (R.now_ms() // 60000) * 60000 - 120_000
    samples = [hw_record(i + 1, i + 1, node_id=node_id, card_count=4,
                         ts_ms=base + i * 15_000, util=80.0 + i) for i in range(4)]
    send_batch(client, token, run["run_id"], envelope("hw", samples, node_id=node_id))
    with pool.connect() as conn, conn.cursor() as cur:
        rows = cur.execute("SELECT n_samples, cards FROM hw_rollup_1m WHERE run_id = %s",
                           (run["run_id"],)).fetchall()
    assert len(rows) == 1, f"expected a single minute bucket, got {len(rows)}"
    assert rows[0]["n_samples"] == 4          # 4 次采样（不是 4 卡 × 采样次数）
    assert rows[0]["cards"]["card_ids"] == [0, 1, 2, 3]
    rolled = client.get(f"/api/v1/runs/{run['run_id']}/hw?bucket_s=60&metrics=util_pct").json()
    assert rolled["bucket_s"] == 60
    points = rolled["nodes"][node_id]["series"][0]["points"]
    assert len(points) == 1
    assert 80 < points[0][1] < 85   # 4 次采样的平均


def test_q6_q7_latest_and_system(client):
    node_id, token = new_node(client)
    run = register_run(client, token, node_id=node_id)
    send_batch(client, token, run["run_id"],
               envelope("hw", [hw_record(1, 1, node_id=node_id, card_count=4)], node_id=node_id))
    snapshot = {
        "type": "sys.snapshot", "record_id": str(uuid.uuid4()), "seq": 5,
        "ts": R.iso_from_ms(R.now_ms()), "ts_unix_ms": R.now_ms(), "mono_ns": 5000,
        "stream": "sys", "node_id": node_id, "snapshot_id": str(uuid.uuid4()),
        "host": {"hostname": "cp0", "os": "openEuler 24.03", "arch": "aarch64",
                 "cpu_model": "Kunpeng-920", "cpu_cores": 128, "mem_total_mb": 524288},
        "accelerator": {"model": "Ascend 910B4", "count": 4},
        "software": {"cann_version": "9.1.0", "torch": "2.7.1"},
        "mounts": [], "nics": [],
    }
    send_batch(client, token, run["run_id"], envelope("sys", [snapshot], node_id=node_id))

    latest = client.get(f"/api/v1/runs/{run['run_id']}/hw/latest").json()
    assert latest["nodes"][node_id]["age_s"] >= 0
    system = client.get(f"/api/v1/runs/{run['run_id']}/system?history=true").json()
    doc = system["nodes"][node_id]["doc"]
    assert doc["accelerator"]["count"] == 4 and doc["software"]["cann_version"] == "9.1.0"
    assert system["history"][node_id]

    nodes = client.get("/api/v1/nodes").json()["nodes"]
    entry = next(n for n in nodes if n["node_id"] == node_id)
    assert entry["npu_count"] == 4 and entry["npu_model"] == "Ascend 910B4"


# --------------------------------------------------------------------------- Q9
def test_q9_incremental_only_returns_new_records(client):
    node_id, token, run = _seed_run(client, steps=5)
    first = client.get(f"/api/v1/runs/{run['run_id']}/incremental?since_seq=0").json()
    assert first["next_seq"] > 0
    assert first["metrics"], "expected metric delta"
    assert first["events"] and first["hw_latest"] and first["run"]["last_step"]

    same = client.get(f"/api/v1/runs/{run['run_id']}/incremental?since_seq={first['next_seq']}").json()
    assert same["metrics"] == [] and same["events"] == []

    # 追加一个新 step → 只有新点回来
    new_step = metric_record(6, 500, {"train/loss": 0.5})
    send_batch(client, token, run["run_id"], envelope("train", [new_step], node_id=node_id))
    delta = client.get(f"/api/v1/runs/{run['run_id']}/incremental?since_seq={first['next_seq']}").json()
    points = [p for s in delta["metrics"] for series in s["series"] for p in series["points"]]
    assert len(points) == 1 and points[0][0] == 6
    assert delta["next_seq"] > first["next_seq"]


# --------------------------------------------------------------------------- Q10–Q15
def test_q10_assets_and_q11_projects(client):
    node_id, token, run = _seed_run(client, steps=3)
    from conftest import asset_record
    rec = asset_record(node_id=node_id, path="/save_path/iter_0000003", step=3)
    send_batch(client, token, run["run_id"], envelope("asset", [rec], node_id=node_id))
    assets = client.get(f"/api/v1/runs/{run['run_id']}/assets").json()["assets"]
    assert len(assets) == 1 and assets[0]["path"] == "/save_path/iter_0000003"
    projects = client.get("/api/v1/projects").json()["projects"]
    assert any(p["project"] == run.get("project") for p in projects)


def test_q13_q14_nodes_hw(client):
    node_id, token, run = _seed_run(client, steps=3)
    latest = client.get("/api/v1/nodes/hw/latest").json()["nodes"]
    assert node_id in latest and latest[node_id]["card_count"] == 8
    series = client.get(f"/api/v1/nodes/{node_id}/hw?metrics=util_pct&cards=0").json()
    assert series["node_id"] == node_id
    assert series["nodes"][node_id]["series"]


def test_q15_stats(client):
    node_id, token, run = _seed_run(client, steps=4)
    stats = client.get("/api/v1/stats?window=24h").json()
    assert stats["batches"] >= 1 and stats["records_applied"] >= 4
    assert stats["db_size_bytes"] > 0
    assert "duplicate_batch_ids" in stats


def test_projects_and_stats_after_empty_db(client):
    assert client.get("/api/v1/stats?window=1h").status_code == 200
    assert client.get("/api/v1/datasets").json()["datasets"] is not None
    assert client.get("/api/v1/archive/jobs").json()["jobs"] is not None
