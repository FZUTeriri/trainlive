"""客户端 ↔ 服务端**校验器对拍**（客户端侧镜像，服务端就绪时自动启用）。

与 `tests/server/test_client_contract_crosscheck.py`（record-design 所有）同源：
把客户端 `trainlive.records` 的**真实 builder** 产出交给**服务端真实校验器**
`app.models.records.validate_envelope`，要求 9/9 全部通过、`rejected == []`。

为什么放在客户端测试里：契约两端分属两个包，任何一侧改字段都可能悄悄漂移；
这条对拍是**唯一**能自动发现漂移的地方（真机已踩过两次：`run.finish` 缺 `record_id`、
`asset.register.location` 缺 `node_id`）。

服务端依赖（fastapi 等）不可用时整文件 skip，不阻塞客户端测试。
"""

from __future__ import annotations

import os
import sys
import uuid

import pytest

from conftest import REPO, CLIENT_DIR

SERVER_DIR = os.path.join(REPO, "server")
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

SR = pytest.importorskip("app.models.records", reason="服务端包不可用，跳过两端对拍")

from trainlive import records as CR                              # noqa: E402

from test_record_contract import _builders                       # noqa: E402


def _envelope(records, stream="train"):
    return CR.envelope(session_id="s-crosscheck", node_id="cp0", stream=stream,
                       records=records, seq_lo=1, seq_hi=max(1, len(records)),
                       clock={"offset_ms": 0.0, "rtt_ms": 1.0})


def test_validator_covers_same_record_types():
    """两端记录类型集合必须一致（少一个就说明契约漂移）。"""
    client_types = {name for name, _b, _s in _builders()}
    assert client_types == set(SR._VALIDATORS), \
        "两端记录类型不一致：客户端多 %s / 服务端多 %s" % (
            client_types - set(SR._VALIDATORS), set(SR._VALIDATORS) - client_types)


def test_all_client_builders_pass_server_validator():
    """9 种记录逐条喂服务端校验器，一条都不许 rejected。"""
    for name, builder, _stream in _builders():
        rec = builder()
        env = _envelope([rec])
        try:
            _e, accepted, rejected = SR.validate_envelope(env)
        except Exception as exc:                                 # noqa: BLE001
            pytest.fail("%s 被服务端拒绝：%s: %s" % (name, type(exc).__name__, exc))
        assert rejected == [], "%s 被拒：%s" % (name, rejected)
        assert len(accepted) == 1


def test_all_types_accepted_in_single_batch():
    """9 种记录混在一个信封里也必须整批通过。"""
    records = [b() for _n, b, _s in _builders()]
    env = _envelope(records)
    _e, accepted, rejected = SR.validate_envelope(env)
    assert rejected == []
    assert len(accepted) == len(records)


def test_asset_location_without_node_id_is_rejected_f17():
    """反例（真机 400 的根因）：`location.node_id` 缺失必须被服务端拒绝。

    这条断言保证我们对"为什么会被拒"的理解与**服务端实现**一致；
    如果哪天服务端放宽了，这条会失败并提醒我们更新契约理解。
    """
    rec = CR.asset_register(seq=1, asset_id=str(uuid.uuid4()), kind="checkpoint.dcp",
                            name="iter_0000006", path="/save_path/iter_0000006",
                            location={"storage": "nfs"},      # ← 故意缺 node_id
                            size_bytes=1, file_count=1, largest_file_bytes=1,
                            manifest_sha256="b" * 64, step=6)
    env = _envelope([rec], stream="asset")
    with pytest.raises(Exception) as ei:
        SR.validate_envelope(env)
    assert "no valid record" in str(ei.value) or "location" in str(ei.value)


def test_asset_location_structured_passes_f17():
    """F17 要求的形状（node_id + storage + server/export/mount_point/fstype）通过校验。"""
    rec = CR.asset_register(
        seq=1, asset_id=str(uuid.uuid4()), kind="checkpoint.dcp",
        name="iter_0000006", path="/save_path/iter_0000006",
        location={"node_id": "cp0", "storage": "nfs", "server": "172.16.8.100",
                  "export": "/AI_space/ai-storage/ai-prod/platform/hzl_train/home-train-cp0",
                  "mount_point": "/home", "fstype": "nfs4",
                  "real_path": "/save_path/iter_0000006"},
        size_bytes=33 * 1024 ** 3, file_count=137,
        largest_file_bytes=274 * 1024 ** 2, manifest_sha256="b" * 64, step=6,
        format="dcp", keep=True, model_ref={"family": "Qwen3.6-35B-A3B"})
    _e, accepted, rejected = SR.validate_envelope(_envelope([rec], stream="asset"))
    assert rejected == [] and len(accepted) == 1


def test_run_finish_missing_record_id_is_rejected():
    """反例（真机第一个 bug）：缺 record_id 的记录必须被服务端拒。"""
    rec = CR.run_finish(seq=1, status="finished", exit_code=0, started_at_ms=0,
                        last_step=10, total_steps=10, best_metric=None, summary={},
                        counters=CR.empty_counters())
    rec.pop("record_id")
    env = _envelope([rec], stream="run")
    with pytest.raises(Exception) as ei:
        SR.validate_envelope(env)
    assert "record_id" in str(ei.value) or "no valid record" in str(ei.value)


# ---------------------------------------------------------------------------
# 预检 ↔ 服务端校验器 一致性对拍
#
# `trainlive.preflight` 是服务端校验规则的**客户端镜像**（用于避免"毒丸带走整批"）。
# 这里逐类型断言"预检的判断 == 服务端校验器的判断"，两侧永远不会悄悄漂移。
# ---------------------------------------------------------------------------

from trainlive import preflight as PF                               # noqa: E402


def _server_verdict(rec: dict) -> tuple:
    """服务端是否接受这条单记录批：返回 (accepted, reason)。"""
    env = _envelope([rec], stream=rec.get("stream") or "run")
    try:
        _e, accepted, rejected = SR.validate_envelope(env)
        return (len(accepted) == 1 and not rejected), (rejected or None)
    except Exception as exc:                                        # noqa: BLE001
        return False, str(exc)


def test_preflight_agrees_with_server_for_valid_records():
    """9 种合法记录：预检通过 ⇔ 服务端接受。"""
    for name, builder, _s in _builders():
        rec = builder()
        pf_ok, pf_reason = PF.check(rec)
        srv_ok, srv_reason = _server_verdict(rec)
        assert pf_ok == srv_ok, (
            "%s 判断不一致：preflight=%s(%s) server=%s(%s)"
            % (name, pf_ok, pf_reason, srv_ok, srv_reason))
        assert pf_ok, "%s 应通过预检" % name


def test_preflight_agrees_with_server_for_poison_records():
    """三种真机毒丸 + 空 cards：预检必须与服务端一样判"拒"。"""
    # ① run.finish 缺 record_id
    fin = CR.run_finish(seq=1, status="finished", exit_code=0, started_at_ms=0,
                        last_step=1, total_steps=1, best_metric=None, summary={},
                        counters=CR.empty_counters())
    fin.pop("record_id")
    # ② asset 缺 location.node_id
    asset = CR.asset_register(seq=1, asset_id=str(uuid.uuid4()), kind="checkpoint.dcp",
                              name="n", path="/p", location={"storage": "nfs"},
                              size_bytes=1, file_count=1, largest_file_bytes=1,
                              manifest_sha256="a" * 64, step=1)
    # ③ sys.snapshot 在 --no-hw 下 model/count 为 null
    snap = CR.sys_snapshot(seq=1, node_id="cp0",
                           host={"hostname": "h", "os": "o", "arch": "aarch64"},
                           accelerator={"model": None, "count": None}, software={})
    # ④ hw.sample 空 cards（npu-smi 不可用）
    hw = CR.hw_sample(seq=1, node_id="cp0", sample_seq=1, interval_s=5.0,
                      sample_duration_ms=1.0, partial=True, cards=[], host={})

    for label, rec in (("finish-without-record_id", fin),
                       ("asset-without-location.node_id", asset),
                       ("sys-snapshot-without-accelerator", snap),
                       ("hw-sample-with-empty-cards", hw)):
        pf_ok, pf_reason = PF.check(rec)
        srv_ok, srv_reason = _server_verdict(rec)
        assert pf_ok is False, "%s 预检应当拒绝（实际通过）" % label
        assert srv_ok is False, "%s 服务端应当拒绝（实际通过）" % label
        assert pf_reason, label
