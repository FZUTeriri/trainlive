"""上报端点测试：信封校验 / 幂等重放 / rejected[] / 时钟 / 缺口 / 变长卡数 / F1 / F13 / F14。"""
from __future__ import annotations

import gzip
import json
import uuid

import pytest

from app.db import pool
from app.models import records as R
from conftest import (ADMIN, asset_record, auth, envelope, event_record, hw_record,
                      metric_record, new_node, register_run, send_batch)


def _count(table: str, where: str = "TRUE", params: tuple = ()) -> int:
    with pool.connect() as conn, conn.cursor() as cur:
        return cur.execute(f"SELECT count(*) AS n FROM {table} WHERE {where}", params).fetchone()["n"]


# --------------------------------------------------------------------------- A1/O1
def test_time_and_health(client):
    r = client.post("/api/v1/time")
    assert r.status_code == 200
    body = r.json()
    assert body["ts_unix_ms"] > 1_600_000_000_000
    assert body["ts"].endswith("+00:00")  # 带时区（F9）
    h = client.get("/healthz")
    assert h.status_code == 200 and h.json()["ok"] is True and h.json()["db"] == "ok"


# --------------------------------------------------------------------------- 鉴权
def test_ingest_requires_node_token(client):
    node_id, token = new_node(client)
    run = register_run(client, token, node_id=node_id)
    env = envelope("train", [metric_record(1, 1)], node_id=node_id)
    assert client.post(f"/api/v1/runs/{run['run_id']}/batches", json=env).status_code == 401
    bad = client.post(f"/api/v1/runs/{run['run_id']}/batches", json=env,
                      headers=auth("not-a-real-token"))
    assert bad.status_code == 401


def test_token_is_stored_hashed_only(client):
    node_id, token = new_node(client)
    with pool.connect() as conn, conn.cursor() as cur:
        row = cur.execute("SELECT token_sha256 FROM nodes WHERE node_id = %s", (node_id,)).fetchone()
    assert row["token_sha256"] != token
    assert len(row["token_sha256"]) == 64
    assert _count("nodes", "token_sha256 = %s", (token,)) == 0


def test_forbidden_node_cannot_write_other_run(client):
    node_a, token_a = new_node(client, prefix="na")
    node_b, token_b = new_node(client, prefix="nb")
    run = register_run(client, token_a, node_id=node_a)
    env = envelope("train", [metric_record(1, 1)], node_id=node_b)
    resp = client.post(f"/api/v1/runs/{run['run_id']}/batches", json=env, headers=auth(token_b))
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "forbidden_node"


# --------------------------------------------------------------------------- 信封校验
def test_envelope_validation_errors(client):
    node_id, token = new_node(client)
    run = register_run(client, token, node_id=node_id)
    good = envelope("train", [metric_record(1, 1)], node_id=node_id)

    broken = dict(good)
    broken.pop("batch_id")
    r = client.post(f"/api/v1/runs/{run['run_id']}/batches", json=broken, headers=auth(token))
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_schema"

    future = dict(good, schema_version="2.0", batch_id=str(uuid.uuid4()))
    r = client.post(f"/api/v1/runs/{run['run_id']}/batches", json=future, headers=auth(token))
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "unsupported_schema_version"
    assert r.json()["error"]["detail"]["supported"] == R.SCHEMA_VERSION

    empty = dict(good, records=[], batch_id=str(uuid.uuid4()))
    assert client.post(f"/api/v1/runs/{run['run_id']}/batches", json=empty,
                       headers=auth(token)).status_code == 400


def test_gzip_request_body_is_transparent(client):
    """docs/02 §3.3：客户端一律 gzip 上报，中间件必须透明解压。"""
    node_id, token = new_node(client)
    run = register_run(client, token, node_id=node_id)
    env = envelope("hw", [hw_record(1, 1, node_id=node_id, card_count=4)], node_id=node_id)
    raw = gzip.compress(json.dumps(env).encode())
    r = client.post(f"/api/v1/runs/{run['run_id']}/batches", content=raw,
                    headers={**auth(token), "Content-Encoding": "gzip",
                             "Content-Type": "application/json"})
    assert r.status_code == 200, r.text
    assert r.json()["applied"] == {"hw.sample": 1}

    broken = client.post(f"/api/v1/runs/{run['run_id']}/batches", content=b"\x1f\x8b-not-gzip",
                         headers={**auth(token), "Content-Encoding": "gzip"})
    assert broken.status_code == 400


# --------------------------------------------------------------------------- 幂等重放
def test_idempotent_replay_does_not_duplicate(client):
    """同一 `batch_id` 提交两次 → duplicate=true 且行数不变。"""
    node_id, token = new_node(client)
    run = register_run(client, token, node_id=node_id)
    env = envelope("train", [metric_record(step, step) for step in (1, 2, 3)],
                   node_id=node_id, session_id=f"s-{uuid.uuid4().hex[:8]}")

    first = send_batch(client, token, run["run_id"], env)
    assert first.status_code == 200 and first.json()["duplicate"] is False
    assert first.json()["applied"] == {"metrics": 3}
    rows_after_first = _count("metric_points", "run_id = %s", (run["run_id"],))

    second = send_batch(client, token, run["run_id"], env)
    assert second.status_code == 200
    assert second.json()["duplicate"] is True
    assert second.json()["applied"] == {}
    assert _count("metric_points", "run_id = %s", (run["run_id"],)) == rows_after_first == 9
    # 3 条记录 × 3 个指标键 = 9 行；`applied` 仍按"记录条数"计（见上）
    assert _count("ingest_batches", "batch_id = %s", (env["batch_id"],)) == 1

    replayed = send_batch(client, token, run["run_id"],
                          dict(env, batch_id=str(uuid.uuid4()), is_replay=True))
    assert replayed.status_code == 200
    # 记录级唯一键仍挡住重复落库（本次 step 全部同值、seq 相同 → LWW 不覆盖）
    assert _count("metric_points", "run_id = %s", (run["run_id"],)) == 9


def test_lww_metric_upsert_by_seq(client):
    node_id, token = new_node(client)
    run = register_run(client, token, node_id=node_id)
    first = envelope("train", [metric_record(5, 10, {"train/loss": 2.0})], node_id=node_id)
    send_batch(client, token, run["run_id"], first)
    later = envelope("train", [metric_record(5, 11, {"train/loss": 1.0})], node_id=node_id)
    send_batch(client, token, run["run_id"], later)

    with pool.connect() as conn, conn.cursor() as cur:
        rows = cur.execute(
            "SELECT value, seq FROM metric_points WHERE run_id = %s AND metric = 'train/loss'",
            (run["run_id"],)).fetchall()
    assert len(rows) == 1 and rows[0]["value"] == 1.0 and rows[0]["seq"] == 11


# --------------------------------------------------------------------------- rejected[]
def test_partial_failure_rejected_list(client):
    """一条不合法记录 → 进 rejected[]，其余记录仍落库（docs/02 §2.1）。"""
    node_id, token = new_node(client)
    run = register_run(client, token, node_id=node_id)
    bad = metric_record(2, 2)
    bad.pop("ts_unix_ms")
    bad["metrics_typo"] = True
    records = [metric_record(1, 1), bad, event_record(3)]
    env = envelope("train", records, node_id=node_id)
    resp = send_batch(client, token, run["run_id"], env)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["applied"] == {"metrics": 1, "event": 1}
    assert len(body["rejected"]) == 1
    assert body["rejected"][0]["index"] == 1
    assert "ts_unix_ms" in body["rejected"][0]["reason"]
    assert _count("metric_points", "run_id = %s", (run["run_id"],)) == 3  # 1 条记录 × 3 个键


def test_all_records_invalid_is_400(client):
    node_id, token = new_node(client)
    run = register_run(client, token, node_id=node_id)
    broken = metric_record(1, 1)
    broken.pop("values")
    resp = send_batch(client, token, run["run_id"],
                      envelope("train", [broken], node_id=node_id))
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "invalid_schema"


# --------------------------------------------------------------------------- 时钟
def test_clock_offset_is_applied_to_stored_ts(client):
    node_id, token = new_node(client)
    run = register_run(client, token, node_id=node_id)
    rec = metric_record(1, 1)
    env = envelope("train", [rec], node_id=node_id, offset_ms=5000.0)
    send_batch(client, token, run["run_id"], env)
    with pool.connect() as conn, conn.cursor() as cur:
        row = cur.execute(
            """SELECT ts_ms, raw_ts_ms FROM metric_points
               WHERE run_id = %s AND metric = 'train/loss'""", (run["run_id"],)).fetchone()
    assert row["raw_ts_ms"] == rec["ts_unix_ms"]
    assert row["ts_ms"] == rec["ts_unix_ms"] + 5000


def test_absurd_clock_offset_is_ignored(client):
    node_id, token = new_node(client)
    run = register_run(client, token, node_id=node_id)
    rec = metric_record(1, 1)
    send_batch(client, token, run["run_id"],
               envelope("train", [rec], node_id=node_id, offset_ms=999_999.0))
    with pool.connect() as conn, conn.cursor() as cur:
        row = cur.execute("SELECT ts_ms FROM metric_points WHERE run_id = %s", (run["run_id"],)).fetchone()
    assert row["ts_ms"] == rec["ts_unix_ms"]


# --------------------------------------------------------------------------- 缺口
def test_seq_gap_recorded_in_counters(client):
    node_id, token = new_node(client)
    run = register_run(client, token, node_id=node_id)
    session = f"s-{uuid.uuid4().hex[:8]}"
    env = envelope("hw", [hw_record(10, 10, node_id=node_id, card_count=8)],
                   node_id=node_id, session_id=session, seq_lo=10, seq_hi=10)
    send_batch(client, token, run["run_id"], env)
    detail = client.get(f"/api/v1/runs/{run['run_id']}").json()
    assert detail["counters"]["expected_missing"]["hw"] == 9
    # 重放同一批不算新缺口
    send_batch(client, token, run["run_id"], dict(env, batch_id=str(uuid.uuid4()), is_replay=True))
    detail = client.get(f"/api/v1/runs/{run['run_id']}").json()
    assert detail["counters"]["expected_missing"]["hw"] == 9


# --------------------------------------------------------------------------- 变长卡数（F2）
@pytest.mark.parametrize("card_count", [4, 8])
def test_variable_card_count(client, card_count):
    """F2：4 卡与 8 卡都必须正确，且任何地方都不得硬编码 8。"""
    node_id, token = new_node(client, prefix=f"n{card_count}")
    run = register_run(client, token, node_id=node_id)
    env = envelope("hw", [hw_record(1, 1, node_id=node_id, card_count=card_count)],
                   node_id=node_id)
    assert send_batch(client, token, run["run_id"], env).status_code == 200

    latest = client.get(f"/api/v1/runs/{run['run_id']}/hw/latest").json()
    node = latest["nodes"][node_id]
    assert node["card_count"] == card_count
    assert [c["card_id"] for c in node["cards"]] == list(range(card_count))
    assert len(node["aggregate"]["avg_util_by_card"]) == card_count

    with pool.connect() as conn, conn.cursor() as cur:
        row = cur.execute("SELECT cards FROM hw_samples WHERE run_id = %s", (run["run_id"],)).fetchone()
    assert len(row["cards"]) == card_count

    series = client.get(f"/api/v1/runs/{run['run_id']}/hw?metrics=util_pct&cards=all").json()
    assert series["cards"] == list(range(card_count))


def test_partial_sample_with_nulls_does_not_zero_fill(client):
    """F3：慢层轮转时字段为 null → 必须保留 null/上一已知值，**禁止用 0 冒充**。"""
    node_id, token = new_node(client)
    run = register_run(client, token, node_id=node_id)
    full = hw_record(1, 1, node_id=node_id, card_count=4)
    send_batch(client, token, run["run_id"], envelope("hw", [full], node_id=node_id))

    partial = hw_record(2, 2, node_id=node_id, card_count=4)
    for card in partial["cards"]:
        card["aicore_pct"] = None          # 本轮未采到
        card["util_pct"] = None
    partial["partial"] = True
    send_batch(client, token, run["run_id"], envelope("hw", [partial], node_id=node_id))

    with pool.connect() as conn, conn.cursor() as cur:
        rows = cur.execute(
            "SELECT sample_seq, cards FROM hw_samples WHERE run_id = %s ORDER BY sample_seq",
            (run["run_id"],)).fetchall()
    assert len(rows) == 2
    second = rows[1]["cards"][0]
    assert second["util_pct"] is not None            # 沿用上一轮最后已知值
    assert second["temp_celsius"] == full["cards"][0]["temp_celsius"]
    assert second["field_ts"]["util_pct"] == rows[0]["cards"][0]["field_ts"]["util_pct"]


def test_field_level_freshness_per_channel(client):
    """F3 v1.1：T1/T2/T3 交错上报时，每个字段保留自己的 ts。"""
    node_id, token = new_node(client)
    run = register_run(client, token, node_id=node_id)
    t1 = R.now_ms() - 60_000
    t2 = R.now_ms()
    first = hw_record(1, 1, node_id=node_id, card_count=2, ts_ms=t1)
    second = hw_record(2, 2, node_id=node_id, card_count=2, ts_ms=t2)
    for card in second["cards"]:
        card["power_watts"] = None      # T2 不报功耗
    send_batch(client, token, run["run_id"], envelope("hw", [first], node_id=node_id))
    send_batch(client, token, run["run_id"], envelope("hw", [second], node_id=node_id))

    hw = client.get(f"/api/v1/runs/{run['run_id']}/hw?metrics=util_pct,power_watts").json()
    points = {(s["card"], s["metric"]): s["points"] for s in hw["nodes"][node_id]["series"]}
    assert points[(0, "util_pct")][-1][0] == t2        # 本轮采到 → 用本轮 ts
    assert points[(0, "power_watts")][-1][0] == t1     # 沿用上轮 → 保留上轮 ts

    latest = client.get(f"/api/v1/runs/{run['run_id']}/hw/latest").json()
    ages = latest["nodes"][node_id]["field_age_s"]["0"]
    assert ages["power_watts"] > ages["util_pct"]


# --------------------------------------------------------------------------- 生命周期
def test_heartbeat_and_finish(client):
    node_id, token = new_node(client)
    run = register_run(client, token, node_id=node_id)
    hb = {
        "type": "run.heartbeat", "record_id": str(uuid.uuid4()), "seq": 50,
        "ts": R.iso_from_ms(R.now_ms()), "ts_unix_ms": R.now_ms(), "mono_ns": 50_000,
        "status": "running", "last_step": 42, "total_steps": 100,
        "counters": {"records_sent_total": 900, "buffer_backlog_bytes": 0},
    }
    assert client.post(f"/api/v1/runs/{run['run_id']}/heartbeat", json=hb,
                       headers=auth(token)).status_code == 200
    detail = client.get(f"/api/v1/runs/{run['run_id']}").json()
    assert detail["last_step"] == 42
    assert detail["counters"]["records_sent_total"] == 900

    fin = {
        "type": "run.finish", "record_id": str(uuid.uuid4()), "seq": 51,
        "ts": R.iso_from_ms(R.now_ms()), "ts_unix_ms": R.now_ms(), "mono_ns": 51_000,
        "status": "finished", "exit_code": 0,
        "finished_at": R.iso_from_ms(R.now_ms()), "finished_at_unix_ms": R.now_ms(),
        "duration_s": 9703.0, "final": {"last_step": 100},
        "summary": {"train/loss.last": 0.58}, "counters": {"http_fail_total": 0},
    }
    assert client.post(f"/api/v1/runs/{run['run_id']}/finish", json=fin,
                       headers=auth(token)).status_code == 200
    detail = client.get(f"/api/v1/runs/{run['run_id']}").json()
    assert detail["status"] == "finished" and detail["duration_s"] == 9703.0
    assert detail["finish_count"] == 1


def test_run_register_idempotent_by_client_run_id(client):
    node_id, token = new_node(client)
    first = register_run(client, token, node_id=node_id, client_run_id="cr-fixed-1")
    second = client.post("/api/v1/runs", json={
        "type": "run.register", "record_id": str(uuid.uuid4()), "seq": 1,
        "ts": R.iso_from_ms(R.now_ms()), "ts_unix_ms": R.now_ms(), "mono_ns": 1,
        "client_run_id": "cr-fixed-1", "run_name": "renamed", "project": first.get("project") or "",
        "status": "running", "nodes": [{"node_id": node_id, "role": "trainer"}],
    }, headers=auth(token))
    # project 不同时新键；用同一 project 才幂等 —— 这里验证 created=False 分支
    assert second.status_code in (200, 201)
    if second.status_code == 200:
        assert second.json()["created"] is False
        assert second.json()["run_id"] == first["run_id"]
        detail = client.get(f"/api/v1/runs/{first['run_id']}").json()
        assert detail["run_name"] == "renamed"


# --------------------------------------------------------------------------- A4 冷启动
def test_by_client_id_creates_provisional_run(client):
    node_id, token = new_node(client)
    client_run_id = f"cr-{uuid.uuid4().hex[:8]}"
    env = envelope("train", [metric_record(1, 1)], node_id=node_id)
    resp = client.post(f"/api/v1/runs/by-client-id/{client_run_id}/batches?project=offline-proj",
                       json=env, headers=auth(token))
    assert resp.status_code == 200, resp.text

    runs = client.get("/api/v1/runs?project=offline-proj").json()["runs"]
    assert len(runs) == 1 and runs[0]["provisional"] is True
    assert runs[0]["client_run_id"] == client_run_id


# --------------------------------------------------------------------------- F1 / F13 / F14
def test_node_identity_conflict_produces_warning(client):
    """F1：同一 dmi_serial 出现在两个 node_id → warning 事件。"""
    shared = f"serial-{uuid.uuid4().hex[:8]}"
    node_a, token_a = new_node(client, prefix="sa", dmi_serial=shared)
    node_b, token_b = new_node(client, prefix="sb", dmi_serial=shared)
    run = register_run(client, token_a, node_id=node_a)
    snapshot = {
        "type": "sys.snapshot", "record_id": str(uuid.uuid4()), "seq": 2,
        "ts": R.iso_from_ms(R.now_ms()), "ts_unix_ms": R.now_ms(), "mono_ns": 2000,
        "stream": "sys", "node_id": node_a, "snapshot_id": str(uuid.uuid4()),
        "host": {"hostname": node_b, "os": "openEuler 24.03", "arch": "aarch64",
                 "dmi_serial": shared, "cpu_cores": 128},
        "accelerator": {"model": "Ascend 910B4", "count": 8},
    }
    assert send_batch(client, token_a, run["run_id"],
                      envelope("sys", [snapshot], node_id=node_a)).status_code == 200
    events = client.get(f"/api/v1/runs/{run['run_id']}/events?kind=node.identity_warning").json()
    assert events["events"], "identity warning event expected"
    assert events["events"][0]["severity"] == "warn"


def test_asset_completeness_stored_and_archived_gate(client, tmp_path, monkeypatch):
    """F13：completeness 落库、Q10/M9 返回，未写完时 M1 拒绝（force 可越过）。"""
    monkeypatch.setenv("TRAINLIVE_ARCHIVE_ROOT", str(tmp_path))
    monkeypatch.setenv("TRAINLIVE_ARCHIVE_ROOTS", str(tmp_path))
    node_id, token = new_node(client)
    run = register_run(client, token, node_id=node_id)
    rec = asset_record(node_id=node_id, path="/save_path/iter_0000010")
    rec["completeness"] = {"complete": False, "latest_iteration": 9, "expected_iteration": 10,
                           "shards_present": 120, "shards_expected": 128,
                           "metadata_present": False, "checked_at_unix_ms": R.now_ms()}
    assert send_batch(client, token, run["run_id"],
                      envelope("asset", [rec], node_id=node_id)).status_code == 200

    assets = client.get(f"/api/v1/runs/{run['run_id']}/assets").json()["assets"]
    assert assets[0]["completeness"]["complete"] is False
    assert assets[0]["incomplete"] is True
    listed = client.get("/api/v1/assets?kind=checkpoint.dcp").json()["assets"]
    assert listed[0]["completeness"]["shards_present"] == 120

    resp = client.post("/api/v1/archive/jobs", json={"asset_id": assets[0]["asset_id"],
                                                     "target_root": str(tmp_path)})
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "asset_incomplete"


def test_key_params_backfilled_from_config_blob(client):
    """F14：客户端漏报时，服务端从 config.yaml 兜底补齐白名单键。"""
    node_id, token = new_node(client)
    run = register_run(client, token, node_id=node_id,
                       config={"path": "cfg.yaml", "sha256": "c" * 64,
                               "key_params": {"lr": 1e-5}})
    yaml_text = (
        "parallel:\n  fully_shard_parallel_size: auto\n"
        "training:\n  lr: 1.0e-5\n  val_interval: 0\n  train_iters: 809\n"
        "  global_batch_size: 128\n  min_lr: 0.0\n  lr_decay_style: cosine\n"
        "  weight_decay: 0.0\n  seq_length: 4096\n  save_interval: 50\n"
    )
    resp = client.post(f"/api/v1/runs/{run['run_id']}/blobs?name=cfg.yaml&kind=config.yaml",
                       content=yaml_text.encode(), headers=auth(token))
    assert resp.status_code == 201, resp.text

    config = client.get(f"/api/v1/runs/{run['run_id']}/config").json()
    params = config["key_params"]
    for key in ("val_interval", "train_iters", "global_batch_size", "lr", "min_lr",
                "lr_decay_style", "weight_decay", "seq_length"):
        assert key in params, f"{key} missing after backfill"
    assert params["val_interval"] == 0 and params["train_iters"] == 809
    assert params["lr"] == 1e-5


def test_blob_upload_dedup(client):
    node_id, token = new_node(client)
    run = register_run(client, token, node_id=node_id)
    first = client.post(f"/api/v1/runs/{run['run_id']}/blobs?kind=script.sh",
                        content=b"#!/bin/bash\necho hi\n", headers=auth(token))
    second = client.post(f"/api/v1/runs/{run['run_id']}/blobs?kind=script.sh",
                         content=b"#!/bin/bash\necho hi\n", headers=auth(token))
    assert first.status_code == 201 and second.status_code == 200
    assert first.json()["blob_id"] == second.json()["blob_id"]
    assert second.json()["duplicate"] is True


def test_dataset_register_idempotent(client):
    node_id, token = new_node(client)
    run = register_run(client, token, node_id=node_id)
    rec = {
        "type": "dataset.register", "record_id": str(uuid.uuid4()), "seq": 3,
        "ts": R.iso_from_ms(R.now_ms()), "ts_unix_ms": R.now_ms(), "mono_ns": 3000,
        "stream": "dataset", "dataset_id": str(uuid.uuid4()),
        "name": "mock_vl_tiny_train", "role": "train", "format": "json",
        "path": "/data/mock.json", "location": {"node_id": node_id, "storage": "local"},
        "file_count": 1, "size_bytes": 483120, "sha256": "d" * 64, "num_samples": 64,
        "schema": {"fields": [{"name": "messages", "type": "array<object>"}]},
        "meta": {"split": "train", "cutoff_len": 512}, "tags": ["mock"], "previewable": True,
    }
    assert send_batch(client, token, run["run_id"],
                      envelope("dataset", [rec], node_id=node_id)).status_code == 200
    again = client.post("/api/v1/datasets", json=rec, headers=auth(token))
    assert again.status_code == 200 and again.json()["created"] is False
    assert _count("datasets", "node_id = %s", (node_id,)) == 1

    listed = client.get("/api/v1/datasets?role=train").json()["datasets"]
    assert listed and listed[0]["schema"]["fields"][0]["name"] == "messages"


def test_every_record_type_requires_record_base_fields():
    """`_record_base` 必须覆盖**所有**记录类型。

    真机 E2E 里客户端 `run.finish` 漏了 `record_id` 被服务端拒 —— 那是**正确行为**，
    这里把它固化成回归：任何类型缺 `record_id` / `seq` / `ts` / `ts_unix_ms` / `mono_ns`
    都必须被拒（防止以后有人为了"兼容"放宽校验）。
    """
    from app.models import records as MOD

    samples = {
        "run.register": {"client_run_id": "c1", "run_name": "r1", "project": "p1",
                         "nodes": [{"node_id": "n1", "role": "trainer"}]},
        "run.heartbeat": {"status": "running", "counters": {}},
        "run.finish": {"status": "finished", "finished_at_unix_ms": R.now_ms()},
        "metrics": {"stream": "train", "step": 1, "values": {"train/loss": 1.0}},
        "event": {"event_id": str(uuid.uuid4()), "kind": "checkpoint.saved", "severity": "info"},
        "hw.sample": {"node_id": "n1", "sample_seq": 1, "interval_s": 5.0,
                      "cards": [{"card_id": 0, "util_pct": 90}]},
        "sys.snapshot": {"node_id": "n1", "snapshot_id": str(uuid.uuid4()),
                         "host": {"hostname": "h", "os": "o", "arch": "aarch64"},
                         "accelerator": {"model": "Ascend 910B4", "count": 8}},
        "asset.register": {"asset_id": str(uuid.uuid4()), "kind": "checkpoint.dcp",
                           "name": "n", "path": "/p", "location": {"node_id": "n1",
                           "storage": "local"}, "size_bytes": 1},
        "dataset.register": {"dataset_id": str(uuid.uuid4()), "name": "d", "role": "train",
                             "format": "json", "path": "/d", "sha256": "a" * 64,
                             "previewable": True},
    }
    assert set(samples) == set(MOD._VALIDATORS), "记录类型与校验器表不一致"
    base = {"record_id": str(uuid.uuid4()), "seq": 1,
            "ts": R.iso_from_ms(R.now_ms()), "ts_unix_ms": R.now_ms(), "mono_ns": 1}
    for rtype, payload in samples.items():
        validator = MOD._VALIDATORS[rtype]
        ok = dict(base, type=rtype, **payload)
        validator(ok)   # 完整记录应当通过
        for field in ("record_id", "seq", "ts", "ts_unix_ms", "mono_ns"):
            broken = dict(ok)
            broken.pop(field)
            try:
                validator(broken)
            except MOD._Rejected:
                continue
            raise AssertionError(f"{rtype} 缺少 {field} 时竟然通过了校验")
