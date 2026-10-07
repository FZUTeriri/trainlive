"""记录类型**全量对拍**：每一种构造函数都必须满足服务端基类要求。

背景（真机 E2E 抓到的 bug）：`run.finish` 曾漏掉 `record_id`，导致整个收尾批被服务端
以 `invalid_schema / missing_field: record_id` 400 拒掉并进 dead/。
本测试遍历 records.py 里**所有**构造函数，新增记录类型时不会再漏。
"""

from __future__ import annotations

import re
import time

import pytest

from trainlive import records as R

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
MIN_TS_MS = 1_600_000_000_000          # 2020-09-13，任何"合理"的时间戳都大于它


def _builders():
    """(名称, 构造函数, 期望的 stream) —— 覆盖 records.py 的全部记录类型。"""
    return [
        ("run.register", lambda: R.run_register(
            seq=1, client_run_id="crid", run_name="r", project="p", node_id="cp0",
            identity={"dmi_serial": "S", "boot_id": "B"}, started_at_ms=None), None),
        ("run.heartbeat", lambda: R.run_heartbeat(
            seq=2, status="running", last_step=1, total_steps=10,
            consumed_samples=8, counters=R.empty_counters(),
            client_state={"a": 1}), None),
        ("run.finish", lambda: R.run_finish(
            seq=3, status="finished", exit_code=0, started_at_ms=None, last_step=10,
            total_steps=10, best_metric=None, summary={}, counters={}), None),
        ("metrics", lambda: R.metrics(
            seq=4, stream="train", step=1, values={"train/loss": 1.0}), "train"),
        ("event", lambda: R.event(seq=5, kind="note", message="hi"), "events"),
        ("hw.sample", lambda: R.hw_sample(
            seq=6, node_id="cp0", sample_seq=1, interval_s=5.0,
            sample_duration_ms=1.0, partial=False, cards=[R.card(card_id=0)],
            host={}), "hw"),
        ("sys.snapshot", lambda: R.sys_snapshot(
            seq=7, node_id="cp0",
            host={"hostname": "cp0-train-01", "os": "openEuler 24.03 LTS-SP3",
                  "arch": "aarch64", "cpu_cores": 192, "mem_total_mb": 1048576.0},
            accelerator={"vendor": "Huawei", "model": "Ascend 910B4", "count": 8},
            software={"cann_version": "9.1.0", "python": "3.11.15"}), "sys"),
        ("asset.register", lambda: R.asset_register(
            seq=8, asset_id=None, kind="checkpoint.dcp", name="n", path="/p",
            location={"node_id": "cp0", "storage": "nfs", "server": "172.16.8.100",
                      "export": "/AI_space/x", "mount_point": "/home",
                      "fstype": "nfs4", "real_path": "/p"},
            size_bytes=1, file_count=1, largest_file_bytes=1,
            manifest_sha256="a" * 64), "asset"),
        ("dataset.register", lambda: R.dataset_register(
            seq=9, dataset_id=None, name="d", role="train", fmt="json", path="/d",
            location={"node_id": "cp0", "storage": "container-local-disk"},
            sha256="b" * 64, size_bytes=1024, file_count=1, num_samples=64), "dataset"),
    ]


@pytest.mark.parametrize("name,builder,stream", _builders(),
                         ids=[b[0] for b in _builders()])
def test_every_record_satisfies_base_contract(name, builder, stream):
    rec = builder()
    # 1) record_id 必须是合法 uuid4（真机 bug：run.finish 曾缺失）
    assert "record_id" in rec, "%s 缺 record_id" % name
    assert UUID_RE.match(rec["record_id"]), "%s record_id 不是 uuid4：%r" % (
        name, rec["record_id"])
    # 2) seq 从 1 开始
    assert isinstance(rec["seq"], int) and rec["seq"] >= 1, "%s seq 非法" % name
    # 3) 时间戳三元组
    assert isinstance(rec.get("ts"), str) and rec["ts"], "%s 缺 ts" % name
    assert re.search(r"[+-]\d{2}:\d{2}$", rec["ts"]), \
        "%s ts 必须带时区偏移：%r" % (name, rec["ts"])
    assert isinstance(rec.get("ts_unix_ms"), int)
    assert rec["ts_unix_ms"] >= MIN_TS_MS, "%s ts_unix_ms 太小" % name
    assert isinstance(rec.get("mono_ns"), int) and rec["mono_ns"] >= 0
    # 4) type / stream：run.* 三类不带 stream（信封的 stream="run"，docs/02 §2.2）
    assert rec.get("type") == name, "%s type=%r" % (name, rec.get("type"))
    assert rec.get("stream") == stream, "%s stream=%r 期望 %r" % (
        name, rec.get("stream"), stream)
    # 5) F17：asset/dataset 的 location 必须含 node_id 与 storage 两个字符串
    if name in ("asset.register", "dataset.register"):
        loc = rec.get("location") or {}
        assert isinstance(loc.get("node_id"), str) and loc["node_id"], \
            "%s.location.node_id 缺失（F17：服务端会整批 400）" % name
        assert isinstance(loc.get("storage"), str) and loc["storage"], \
            "%s.location.storage 缺失" % name
    # 6) 必须能严格序列化（服务端不接受 NaN/Infinity）
    from trainlive.parser import json_dumps_strict
    json_dumps_strict(rec)


def test_all_builders_covered():
    """构造函数清单要与 records.py 里实际存在的 `def xxx(` 对得上（防漏测）。"""
    import inspect
    exported = {"run_register", "run_heartbeat", "run_finish", "metrics", "event",
                "hw_sample", "sys_snapshot", "asset_register", "dataset_register"}
    functions = {n for n, o in vars(R).items()
                 if inspect.isfunction(o) and o.__module__ == R.__name__}
    missing = exported - functions
    assert not missing, "records.py 里找不到：%s" % missing
    covered = {b[0].replace(".", "_") for b in _builders()}
    assert covered == exported, "有记录类型没被对拍覆盖：%s" % (exported - covered)


def test_run_finish_keeps_finished_at_precision():
    """修法约束：补 record_id 不能顺手重新取时间戳（否则丢掉 finished_at_ms）。"""
    ms = 1700000123456
    rec = R.run_finish(seq=1, status="finished", exit_code=0,
                       started_at_ms=1700000000000, last_step=10, total_steps=10,
                       best_metric=None, summary={}, counters={}, finished_at_ms=ms)
    assert rec["ts_unix_ms"] == ms
    assert rec["finished_at_unix_ms"] == ms
    assert rec["duration_s"] == pytest.approx(123.456, abs=0.01)


def test_every_record_in_real_batch_has_record_id(tmp_cfg, mock_server):
    """端到端兜底：一次真实收尾批次里**每条**记录都必须有 record_id。

    真机 bug 的复现路径就是"收尾批被 400 拒掉"；这里断言服务端收到的每个 record 都合规。
    """
    from test_import_api import _init_direct, _wait
    srv = mock_server()
    run = _init_direct(tmp_cfg(server=srv.url))
    try:
        run.log_metrics({"train/loss": 1.0}, step=1)
        run.finish("finished", exit_code=0)
        assert _wait(lambda: srv.finishes, 8.0)
        assert _wait(lambda: srv.records_of_type("metrics"), 8.0)
        assert srv.heartbeats, "心跳也必须送达"
        records = srv.all_records()
        assert records
        for rec in records:
            assert UUID_RE.match(rec.get("record_id") or ""), \
                "批内记录缺 record_id：%r" % rec
    finally:
        run.finish("finished")
