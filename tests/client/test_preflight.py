"""客户端预检（`trainlive.preflight`）：镜像服务端硬性要求，防"毒丸带走整批"。

真机三次 400 的教训都固化成这里的用例：
1. `run.finish` 缺 `record_id`；
2. `asset.register.location` 缺 `node_id`；
3. `--no-hw` 时 `sys.snapshot.accelerator.model/count` 为 null。
另外 `hw.sample` 空 `cards`（npu-smi 不可用）也会被服务端拒。
"""

from __future__ import annotations

import gzip
import json

import pytest

from trainlive import preflight as PF
from trainlive import records as R
from trainlive.buffer import WalBuffer
from trainlive.pipeline import Counters, Pipeline
from trainlive.util import Logger


def _ok_all() -> list:
    """9 种记录的合法样本（与 test_record_contract 的 builder 同源）。"""
    from test_record_contract import _builders
    return [(name, b()) for name, b, _s in _builders()]


def test_all_valid_records_pass_preflight():
    for name, rec in _ok_all():
        ok, reason = PF.check(rec)
        assert ok, "%s 被预检误拒：%s" % (name, reason)


def test_unknown_type_rejected():
    ok, reason = PF.check({"type": "brand.new.record"})
    assert not ok and "unknown_record_type" in reason


# ---------------------------------------------------------------------------
# 真机三类 400 的回归
# ---------------------------------------------------------------------------

def test_finish_without_record_id_rejected():
    rec = R.run_finish(seq=1, status="finished", exit_code=0, started_at_ms=None,
                       last_step=1, total_steps=1, best_metric=None, summary={},
                       counters={})
    rec.pop("record_id")
    ok, reason = PF.check(rec)
    assert not ok and "record_id" in reason


def test_asset_location_without_node_id_rejected():
    rec = R.asset_register(seq=1, asset_id=None, kind="checkpoint.dcp", name="n",
                           path="/p", location={"storage": "nfs"}, size_bytes=1,
                           file_count=1, largest_file_bytes=1, manifest_sha256="a" * 64)
    ok, reason = PF.check(rec)
    assert not ok and "location" in reason


def test_sys_snapshot_without_accelerator_rejected():
    """`--no-hw`（npu-smi 不可用）时 model/count 为 null —— 服务端会整批拒。"""
    rec = R.sys_snapshot(seq=1, node_id="cp0",
                         host={"hostname": "h", "os": "openEuler 24.03", "arch": "aarch64"},
                         accelerator={"vendor": "Huawei", "model": None, "count": None},
                         software={})
    ok, reason = PF.check(rec)
    assert not ok and "accelerator.model" in reason
    # 补上真实值（卡数来自 /dev/davinci*，型号来自 npu-smi）就应通过
    rec["accelerator"] = {"vendor": "Huawei", "model": "Ascend 910B4", "count": 8}
    assert PF.check(rec)[0] is True


def test_hw_sample_with_empty_cards_rejected():
    rec = R.hw_sample(seq=1, node_id="cp0", sample_seq=1, interval_s=5.0,
                      sample_duration_ms=1000.0, partial=True, cards=[], host={})
    ok, reason = PF.check(rec)
    assert not ok and "empty: cards" in reason


@pytest.mark.parametrize("field,value,needle", [
    ("interval_s", 0.2, "interval_s"),
    ("interval_s", 4000.0, "interval_s"),
    ("sample_seq", 0, "sample_seq"),
    ("node_id", "CP0", "node_id"),
])
def test_hw_sample_out_of_range(field, value, needle):
    rec = R.hw_sample(seq=1, node_id="cp0", sample_seq=1, interval_s=5.0,
                      sample_duration_ms=1.0, partial=False,
                      cards=[R.card(card_id=0, util_pct=50)], host={})
    rec[field] = value
    ok, reason = PF.check(rec)
    assert not ok and needle in reason


def test_metrics_empty_values_rejected():
    rec = R.metrics(seq=1, stream="train", step=1, values={})
    ok, reason = PF.check(rec)
    assert not ok and "empty: values" in reason


def test_event_bad_kind_rejected():
    rec = R.event(seq=1, kind="Bad Kind!", severity="info")
    ok, reason = PF.check(rec)
    assert not ok and "kind" in reason


# ---------------------------------------------------------------------------
# pipeline 集成：毒丸不入批，好数据照常走
# ---------------------------------------------------------------------------

def test_pipeline_drops_poison_record_but_keeps_good_ones(tmp_path):
    wal = WalBuffer(str(tmp_path / "buf"), logger=None, counters=Counters())
    wal.init_dirs()
    counters = Counters()
    p = Pipeline(wal=wal, counters=counters, logger=Logger("t", "error"),
                 session_id="s", node_id="cp0", tick_s=0.02)
    p.start()
    try:
        good1 = R.metrics(seq=p.next_seq("train"), stream="train", step=1,
                          values={"train/loss": 1.0})
        good2 = R.metrics(seq=p.next_seq("train"), stream="train", step=2,
                          values={"train/loss": 0.5})
        poison = R.sys_snapshot(seq=p.next_seq("sys"), node_id="cp0",
                                host={"hostname": "h", "os": "o", "arch": "aarch64"},
                                accelerator={"model": None, "count": None},
                                software={})
        assert p.submit(good1) and p.submit(good2) and p.submit(poison)
        assert p.flush(timeout_s=2.0)
        envs = []
        for path in wal.pending_paths():
            with gzip.open(path, "rt", encoding="utf-8") as fh:
                envs.append(json.load(fh))
        types = [r["type"] for env in envs for r in env["records"]]
        assert types.count("metrics") == 2
        assert "sys.snapshot" not in types, "毒丸记录绝不能进批"
        assert counters.get("preflight_rejected_total") == 1
        assert counters.get("preflight_rejected_sys_snapshot") == 1
    finally:
        p.stop()


def test_pipeline_single_record_poison_batch_not_written(tmp_path):
    """整批只有一条毒丸 → 不产生任何批次（而不是产生一个必然 400 的批）。"""
    wal = WalBuffer(str(tmp_path / "buf"), logger=None, counters=Counters())
    wal.init_dirs()
    counters = Counters()
    p = Pipeline(wal=wal, counters=counters, logger=Logger("t", "error"),
                 session_id="s", node_id="cp0", tick_s=0.02)
    p.start()
    try:
        bad = R.hw_sample(seq=p.next_seq("hw"), node_id="cp0", sample_seq=1,
                          interval_s=5.0, sample_duration_ms=1.0, partial=True,
                          cards=[], host={})
        p.submit(bad)
        p.flush(timeout_s=1.0)
        assert wal.pending_paths() == []
        assert counters.get("preflight_rejected_total") == 1
    finally:
        p.stop()
