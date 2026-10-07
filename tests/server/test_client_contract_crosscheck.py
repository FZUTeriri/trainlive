"""客户端 ↔ 服务端 **记录类型全量对拍**（9/9）。

做法：直接调用客户端包 `trainlive.records` 的**真实 builder**（不是手写样本），
把产出的记录 ① 交给服务端校验器 `app.models.records.validate_envelope`，
② 整批发给真实 API，断言 `rejected == []` 且 `applied` 覆盖全部类型。

为什么值得常驻：契约的两端在两个包里（`client/trainlive/records.py` 与
`server/app/models/records.py`），任何一侧改字段都可能悄悄漂移；
本用例是两端唯一的自动对拍点（verifier 的"记录类型全量对拍"与此同源）。
"""
from __future__ import annotations

import pathlib
import sys
import uuid

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
CLIENT_DIR = REPO_ROOT / "client"
if str(CLIENT_DIR) not in sys.path:
    sys.path.insert(0, str(CLIENT_DIR))

CR = pytest.importorskip("trainlive.records", reason="client 包不在仓库里时跳过对拍")
from app.models import records as SR  # noqa: E402


def _identity(node_id: str) -> dict:
    """客户端 `run_register(identity=...)` 需要的节点身份形状（F1）。"""
    return {
        "node_id": node_id,
        "hostname": "cp0-train-01",
        "dmi_serial": "serial-abc123",
        "boot_id": str(uuid.uuid4()),
        "pod_ip": "10.254.83.235",
        "source": "configured",
    }


def _card(card_id: int) -> dict:
    return CR.card(card_id=card_id, npu_id=card_id, chip_id=0, health="OK",
                   bus_id=f"0000:{0x81 + card_id:02x}:00.0", util_pct=90 + card_id,
                   aicore_pct=88 + card_id, aivector_pct=12, hbm_bw_pct=61, ctrlcpu_pct=7,
                   hbm_used_mb=28750 + card_id, hbm_total_mb=32768, temp_celsius=63 + card_id,
                   power_watts=392 + card_id)


def _build_all(node_id: str, run_id: str | None = None) -> list[dict]:
    """用客户端 builder 造 9 种记录各一条（形状与真机一致）。"""
    records = [
        CR.run_register(seq=1, client_run_id=f"cr-{uuid.uuid4().hex[:8]}",
                        run_name="crosscheck", project="crosscheck-proj", node_id=node_id,
                        identity=_identity(node_id),
                        launcher={"script_path": "/home/finetune/run.sh"},
                        framework={"name": "MindSpeed-MM", "parallel": "FSDP"},
                        config={"path": "cfg.yaml", "sha256": "a" * 64, "size_bytes": 100,
                                "key_params": {"val_interval": 0, "train_iters": 10}},
                        expected={"total_steps": 10, "hw_interval_s": 5},
                        tags={"user": "crosscheck"}, world_size=8),
        CR.run_heartbeat(seq=2, status="running", last_step=3, total_steps=10,
                         consumed_samples=384, counters=CR.empty_counters(),
                         client_state={"hw_interval_s": 5}),
        CR.metrics(seq=3, stream="train", step=3,
                   values={"train/loss": 0.9, "train/lr": 1e-5, "train/grad_norm": 1.2}),
        CR.event(seq=4, kind="checkpoint.saved", severity="info", step=3,
                 message="Saved checkpoint", payload={"path": "/save_path/iter_0000003"}),
        CR.hw_sample(seq=5, node_id=node_id, sample_seq=1, interval_s=5.0,
                     sample_duration_ms=1140.0, partial=False,
                     cards=[_card(i) for i in range(8)],
                     host={"cpu_util_pct": 41.2, "mem_used_mb": 183500.0}),
        CR.sys_snapshot(seq=6, node_id=node_id,
                        host={"hostname": "cp0-train-01", "os": "openEuler 24.03 LTS-SP3",
                              "arch": "aarch64", "cpu_cores": 128, "mem_total_mb": 524288},
                        accelerator={"vendor": "Huawei", "model": "Ascend 910B4", "count": 8},
                        software={"cann_version": "9.1.0", "torch": "2.7.1"},
                        nics=[], mounts=[], topology={}, collection={"duration_ms": 300}),
        CR.asset_register(seq=7, asset_id=str(uuid.uuid4()), kind="checkpoint.dcp",
                          name="iter_0000003", path="/save_path/iter_0000003",
                          location={"node_id": node_id, "storage": "container-local-disk"},
                          size_bytes=33 * 1024 ** 3, file_count=137,
                          largest_file_bytes=274 * 1024 ** 2, manifest_sha256="b" * 64,
                          step=3, format="dcp", keep=True,
                          model_ref={"family": "Qwen3.6-35B-A3B"}),
        CR.dataset_register(seq=8, dataset_id=str(uuid.uuid4()), name="crosscheck-ds",
                            role="train", fmt="json", path="/data/crosscheck.json",
                            location={"node_id": node_id, "storage": "container-local-disk"},
                            file_count=1, size_bytes=1024, sha256="c" * 64, num_samples=64,
                            schema={"fields": [{"name": "messages", "type": "array<object>"}]},
                            meta={"split": "train"}, tags=["crosscheck"], previewable=True),
    ]
    if run_id is not None:
        records.append(CR.run_finish(seq=9, status="finished", exit_code=0, started_at_ms=0,
                                     last_step=10, total_steps=10,
                                     best_metric={"name": "train/loss", "value": 0.5, "step": 10},
                                     summary={"train/loss.last": 0.5}, counters=CR.empty_counters()))
    return records


# --------------------------------------------------------------------------- ① 校验器对拍
def test_client_builders_pass_server_validators():
    """9 种记录的客户端产出必须全部通过服务端校验器（一条都不许被 rejected）。"""
    node_id = "cp0"
    records = _build_all(node_id, run_id="fake-run")
    assert len(records) == 9
    assert {r["type"] for r in records} == set(SR._VALIDATORS), "记录类型集合与契约不一致"

    envelope = CR.envelope(session_id="s-crosscheck", node_id=node_id, stream="train",
                           records=records, seq_lo=1, seq_hi=9,
                           clock={"offset_ms": 0.0, "rtt_ms": 1.0})
    _env, accepted, rejected = SR.validate_envelope(envelope)
    assert rejected == [], f"服务端拒绝了客户端产出的记录: {rejected}"
    assert len(accepted) == 9


def test_client_envelope_shape_matches_server_contract():
    """客户端 envelope 的信封字段也要过服务端校验（schema_version/stream/client…）。"""
    node_id = "cp0"
    envelope = CR.envelope(session_id="s-crosscheck", node_id=node_id, stream="hw",
                           records=[CR.hw_sample(seq=1, node_id=node_id, sample_seq=1,
                                                 interval_s=5.0, sample_duration_ms=1100.0,
                                                 partial=False, cards=[_card(0)])],
                           seq_lo=1, seq_hi=1)
    for key in ("schema_version", "batch_id", "session_id", "client", "sent_at",
                "sent_at_unix_ms", "stream", "seq_lo", "seq_hi", "records"):
        assert key in envelope, f"客户端信封缺 {key}"
    SR.validate_envelope(envelope)
    assert envelope["schema_version"].startswith("1.")


# --------------------------------------------------------------------------- ② 真 API 对拍
def test_all_record_types_accepted_by_live_api(client):
    """整批经真实 API：`rejected == []`，且 8 种可批量类型全部 applied。"""
    node_id = f"xc-{uuid.uuid4().hex[:6]}"
    from conftest import ADMIN

    token = client.post("/api/v1/nodes", json={"node_id": node_id}, headers=ADMIN).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}

    register = _build_all(node_id)[0]
    response = client.post("/api/v1/runs", json=register, headers=headers)
    assert response.status_code in (200, 201), response.text
    run_id = response.json()["run_id"]

    batchable = _build_all(node_id, run_id=run_id)[1:8]      # heartbeat…dataset（7 条）
    # 客户端按 stream 维护 seq（每流从 1 开始）；这里把本批重编号为 1..7，
    # 否则服务端会（正确地）把 seq_lo=2 当作"丢了第 1 条"记成缺口。
    for index, record in enumerate(batchable, start=1):
        record["seq"] = index
    envelope = CR.envelope(session_id=f"s-xc-{uuid.uuid4().hex[:6]}", node_id=node_id,
                           stream="train", records=batchable, seq_lo=1, seq_hi=len(batchable))
    resp = client.post(f"/api/v1/runs/{run_id}/batches", json=envelope, headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["rejected"] == [], f"真 API 拒绝了客户端记录: {body['rejected']}"
    assert set(body["applied"]) == {"run.heartbeat", "metrics", "event", "hw.sample",
                                    "sys.snapshot", "asset.register", "dataset.register"}

    finish = _build_all(node_id, run_id=run_id)[-1]
    fin = client.post(f"/api/v1/runs/{run_id}/finish", json=finish, headers=headers)
    assert fin.status_code == 200, fin.text
    assert fin.json()["status"] == "finished"

    # 落库与展示都正常
    detail = client.get(f"/api/v1/runs/{run_id}").json()
    assert detail["status"] == "finished"
    assert detail["counters"]["expected_missing"] == {}          # 无缺口
    assert detail["latest_hw"]["nodes"][node_id]["card_count"] == 8
    assert client.get(f"/api/v1/runs/{run_id}/assets").json()["assets"]
    assert client.get("/api/v1/datasets?q=crosscheck-ds").json()["datasets"]


def test_client_flow_with_degraded_fields_is_accepted(client):
    """降级场景（F3/F7）：字段为 null、`partial=true`、无 val 的 run 也必须被接受。"""
    node_id = f"xc-{uuid.uuid4().hex[:6]}"
    from conftest import ADMIN

    token = client.post("/api/v1/nodes", json={"node_id": node_id}, headers=ADMIN).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    register = _build_all(node_id)[0]
    run_id = client.post("/api/v1/runs", json=register, headers=headers).json()["run_id"]

    degraded_card = CR.card(card_id=0)                       # 全字段 None（慢层未采到）
    hw = CR.hw_sample(seq=1, node_id=node_id, sample_seq=1, interval_s=300.0,
                      sample_duration_ms=900.0, partial=True, cards=[degraded_card])
    metrics = CR.metrics(seq=2, stream="train", step=1, values={"train/loss": 1.0})
    envelope = CR.envelope(session_id=f"s-xc-{uuid.uuid4().hex[:6]}", node_id=node_id,
                           stream="hw", records=[hw, metrics], seq_lo=1, seq_hi=2)
    resp = client.post(f"/api/v1/runs/{run_id}/batches", json=envelope, headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["rejected"] == []
    latest = client.get(f"/api/v1/runs/{run_id}/hw/latest").json()["nodes"][node_id]
    assert latest["card_count"] == 1
    assert latest["aggregate"]["avg_util_pct"] is None, "采不到就是 None，不许用 0 冒充"
