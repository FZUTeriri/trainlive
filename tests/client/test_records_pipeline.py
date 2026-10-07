"""信封 / 记录构造的字段级校验（docs/02 §2.1–§2.8）与 pipeline 优先级。"""

from __future__ import annotations

import gzip
import json
import re
import time
import uuid

import pytest

from trainlive import records as R
from trainlive.buffer import WalBuffer
from trainlive.pipeline import (P0, P1, P2, P3, Counters, Pipeline, priority_for)

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")


def _pipeline(tmp_path, **kw) -> Pipeline:
    wal = WalBuffer(str(tmp_path / "buffer"), logger=None, counters=Counters())
    wal.init_dirs()
    counters = Counters()
    kw.setdefault("tick_s", 0.02)
    p = Pipeline(wal=wal, counters=counters, logger=None, session_id="s-test",
                 node_id="cp0", **kw)
    p.start()
    return p


# ---------------------------------------------------------------------------
# 信封
# ---------------------------------------------------------------------------

def test_envelope_required_fields_and_units():
    env = R.envelope(session_id="s-1", node_id="cp0", stream="hw",
                     records=[{"type": "hw.sample", "seq": 1}], seq_lo=1, seq_hi=1,
                     clock={"offset_ms": 1.5, "rtt_ms": 3.0,
                            "synced_at_unix_ms": 1, "skew_warn": False})
    for key in ("schema_version", "batch_id", "session_id", "client", "sent_at",
                "sent_at_unix_ms", "mono_ns", "clock", "stream", "seq_lo", "seq_hi",
                "is_replay", "records"):
        assert key in env, "信封缺字段 %s" % key
    assert env["schema_version"] == "1.0"
    assert UUID_RE.match(env["batch_id"])
    assert env["client"]["name"] == "trainlive"
    assert env["client"]["node_id"] == "cp0"
    assert env["client"]["local_rank"] is None
    # 时间戳三元组：ISO 带时区 + unix ms + mono ns
    assert re.search(r"[+-]\d{2}:\d{2}$", env["sent_at"])
    assert isinstance(env["sent_at_unix_ms"], int)
    assert isinstance(env["mono_ns"], int)
    assert env["clock"]["skew_warn"] is False


def test_json_is_strict_and_gzip_roundtrip():
    rec = R.metrics(seq=1, stream="train", step=3, values={"train/loss": 1.5})
    env = R.envelope(session_id="s", node_id="cp0", stream="train", records=[rec],
                     seq_lo=1, seq_hi=1)
    raw = json.dumps(env, ensure_ascii=False, allow_nan=False).encode()
    back = json.loads(gzip.decompress(gzip.compress(raw)).decode())
    assert back["records"][0]["values"]["train/loss"] == 1.5


# ---------------------------------------------------------------------------
# 各类记录
# ---------------------------------------------------------------------------

def test_run_register_fields_and_identity_evidence():
    rec = R.run_register(
        seq=1, client_run_id="crid-1", run_name="run-1", project="proj",
        node_id="cp0",
        identity={"dmi_serial": "210619JSKUX2RB000004",
                  "boot_id": "811d4e24-814a-469f-921b-156c4ec29438",
                  "hostname": "mindspeed-cp0-x", "pod_ip": "10.254.83.213"},
        config={"key_params": {"val_interval": 0}},
        expected={"total_steps": 30}, tags={"user": "liangzhu"},
        started_at_ms=1700000000000)
    assert rec["type"] == "run.register"
    assert UUID_RE.match(rec["record_id"])
    assert rec["client_run_id"] == "crid-1"
    assert rec["nodes"][0]["node_id"] == "cp0"
    assert rec["extra"]["identity"]["dmi_serial"] == "210619JSKUX2RB000004"
    assert rec["ts"].endswith("+00:00") or re.search(r"[+-]\d{2}:\d{2}$", rec["ts"])
    assert rec["started_at_unix_ms"] == 1700000000000


def test_heartbeat_counters_present():
    rec = R.run_heartbeat(seq=2, status="running", last_step=10, total_steps=30,
                          consumed_samples=80, counters=R.empty_counters(),
                          client_state={"hw_interval_s": 5})
    assert rec["type"] == "run.heartbeat"
    for k in R.empty_counters():
        assert k in rec["counters"]
    assert rec["progress"]["last_step"] == 10


def test_run_finish_duration_and_status():
    rec = R.run_finish(seq=3, status="finished", exit_code=0,
                       started_at_ms=1700000000000, last_step=30, total_steps=30,
                       best_metric={"name": "train/loss", "value": 0.01, "step": 30},
                       summary={"hw.samples": 5}, counters={},
                       finished_at_ms=1700000060000)
    assert rec["duration_s"] == 60.0
    assert rec["status"] == "finished" and rec["exit_code"] == 0
    assert rec["final"]["best_metric"]["step"] == 30


def test_metrics_record_skips_non_finite_values():
    rec = R.metrics(seq=1, stream="train", step=5,
                    values={"train/loss": 1.0, "train/lr": float("nan"),
                            "train/grad_norm": float("inf")})
    assert rec["values"] == {"train/loss": 1.0}
    assert rec["stream"] == "train" and rec["step"] == 5


def test_event_record_kinds_and_truncation():
    rec = R.event(seq=1, kind="checkpoint.saved", severity="info", step=10,
                  message="x" * 5000, payload={"path": "/p"})
    assert rec["type"] == "event"
    assert rec["stream"] == "events"
    assert len(rec["message"]) <= 2001
    assert UUID_RE.match(rec["event_id"])


def test_hw_sample_card_nulls_are_not_zeroed():
    c = R.card(card_id=0, aicore_pct=None, util_pct=None, hbm_used_mb=2878,
               hbm_total_mb=32768, temp_celsius=44, power_watts=86.5)
    assert c["aicore_pct"] is None and c["util_pct"] is None
    assert c["hbm_used_pct"] == pytest.approx(8.78, abs=0.01)
    assert c["freq_mhz"] is None
    rec = R.hw_sample(seq=1, node_id="cp0", sample_seq=1, interval_s=5.0,
                      sample_duration_ms=1200.0, partial=False, cards=[c],
                      host={"load1": 1.0})
    assert rec["type"] == "hw.sample" and rec["node_id"] == "cp0"
    assert set(c.keys()) == set(R.CARD_FIELDS)


def test_sys_snapshot_and_asset_and_dataset_records():
    snap = R.sys_snapshot(seq=1, node_id="cp0", host={"hostname": "h"},
                          accelerator={"count": 8}, software={"cann_version": "9.1.0"})
    assert snap["stream"] == "sys" and UUID_RE.match(snap["snapshot_id"])
    asset = R.asset_register(seq=2, asset_id=None, kind="checkpoint.dcp",
                             name="iter_0000030", path="/p/iter_0000030",
                             location={"storage": "nfs:/172.16.8.100"},
                             size_bytes=140445001728, file_count=137,
                             largest_file_bytes=274437072, manifest_sha256="ab" * 32,
                             step=30, keep=True)
    assert asset["archive"]["state"] == "none" and UUID_RE.match(asset["asset_id"])
    ds = R.dataset_register(seq=3, dataset_id=None, name="train", role="train",
                            fmt="json", path="/d.json", location={}, num_samples=64)
    assert ds["stream"] == "dataset" and ds["previewable"] is True


# ---------------------------------------------------------------------------
# pipeline：批聚合 / 优先级 / 丢弃计数 / 信封落盘
# ---------------------------------------------------------------------------

def _read_envelopes(wal: WalBuffer) -> list:
    out = []
    for p in wal.pending_paths():
        with gzip.open(p, "rt", encoding="utf-8") as fh:
            out.append(json.load(fh))
    return out


def test_metrics_batched_and_written_to_wal(tmp_path):
    p = _pipeline(tmp_path, metric_max_records=5, metric_max_wait_s=0.05)
    for i in range(1, 6):
        p.submit(R.metrics(seq=p.next_seq("train"), stream="train", step=i,
                           values={"train/loss": 1.0 / i}))
    assert p.flush(timeout_s=2.0) is True
    envs = _read_envelopes(p.wal)
    assert len(envs) == 1
    env = envs[0]
    assert env["stream"] == "train"
    assert env["seq_lo"] == 1 and env["seq_hi"] == 5
    assert len(env["records"]) == 5
    assert env["is_replay"] is False
    p.stop()


def test_hw_batch_size_respected(tmp_path):
    p = _pipeline(tmp_path, hw_max_records=3, hw_max_wait_s=10.0)
    for i in range(1, 8):
        p.submit(R.hw_sample(seq=p.next_seq("hw"), node_id="cp0", sample_seq=i,
                             interval_s=5.0, sample_duration_ms=1.0, partial=False,
                             cards=[R.card(card_id=0, util_pct=50,
                                           hbm_used_mb=1, hbm_total_mb=2)]))
    p.flush(timeout_s=2.0)
    envs = _read_envelopes(p.wal)
    sizes = sorted(len(e["records"]) for e in envs)
    assert sizes == [1, 3, 3]
    p.stop()


def test_events_are_immediate(tmp_path):
    p = _pipeline(tmp_path, tick_s=0.02)
    p.submit(R.event(seq=p.next_seq("events"), kind="checkpoint.saved", step=10))
    deadline = time.time() + 2.0
    while time.time() < deadline and not p.wal.pending_paths():
        time.sleep(0.02)
    envs = _read_envelopes(p.wal)
    assert envs and envs[0]["stream"] == "events"
    p.stop()


def test_p0_queue_full_never_drops_anchors(tmp_path):
    p = _pipeline(tmp_path)
    p.queues[P0] = __import__("queue").Queue(maxsize=3)     # 人为压小
    # 先塞 2 个锚点（不可丢），再塞大量 info→P3（不影响 P0）
    for _ in range(2):
        assert p.submit(R.run_finish(seq=p.next_seq("run"), status="finished",
                                     exit_code=0, started_at_ms=None, last_step=1,
                                     total_steps=1, best_metric=None, summary=None,
                                     counters={}), P0) is True
    # P0 里再塞非锚点直到满，然后继续塞：应淘汰最老非锚点而不是锚点
    for i in range(6):
        p.submit(R.event(seq=p.next_seq("events"), kind="client.clock_skew",
                         severity="warn", payload={"i": i}), P0)
    items = []
    while True:
        try:
            items.append(p.queues[P0].get_nowait())
        except Exception:
            break
    anchors = [it for it in items if it["type"] == "run.finish"]
    assert len(anchors) == 2, "P0 锚点（run.finish）绝不能被淘汰"
    assert p.counters.get("records_dropped_total") > 0
    p.stop()


def test_p1_p2_drop_when_full_and_count(tmp_path):
    p = _pipeline(tmp_path)
    p.queues[P1] = __import__("queue").Queue(maxsize=2)
    p.queues[P2] = __import__("queue").Queue(maxsize=1)
    for i in range(10):
        p.submit(R.metrics(seq=p.next_seq("train"), stream="train", step=i,
                           values={"train/loss": 1.0}))
    for i in range(5):
        p.submit(R.hw_sample(seq=p.next_seq("hw"), node_id="cp0", sample_seq=i,
                             interval_s=5.0, sample_duration_ms=1.0, partial=False,
                             cards=[R.card(card_id=0, util_pct=50)]))
    assert p.counters.get("queue_full_p1") >= 1
    assert p.counters.get("queue_full_p2") >= 1
    assert p.counters.get("records_dropped_total") >= 2
    p.stop()


def test_priority_mapping():
    assert priority_for({"type": "run.register"}) == P0
    assert priority_for({"type": "run.finish"}) == P0
    assert priority_for({"type": "event", "severity": "error"}) == P0
    assert priority_for({"type": "asset.register"}) == P0
    assert priority_for({"type": "metrics"}) == P1
    assert priority_for({"type": "hw.sample"}) == P2


def test_oversized_group_is_split(tmp_path):
    p = _pipeline(tmp_path, metric_max_records=1000, max_batch_records=10,
                  max_batch_bytes=1024 * 1024)
    for i in range(25):
        p.submit(R.metrics(seq=p.next_seq("train"), stream="train", step=i,
                           values={"train/loss": 1.0}))
    p.flush(timeout_s=2.0)
    envs = _read_envelopes(p.wal)
    assert len(envs) >= 3
    assert all(len(e["records"]) <= 10 for e in envs)
    p.stop()


def test_submit_never_raises_and_is_fast(tmp_path):
    p = _pipeline(tmp_path)
    t0 = time.perf_counter()
    for i in range(2000):
        p.submit(R.metrics(seq=p.next_seq("train"), stream="train", step=i,
                           values={"train/loss": float(i)}))
    dt_ms = (time.perf_counter() - t0) * 1000.0
    assert dt_ms / 2000.0 < 1.0            # 平均每次入队 < 1 ms（典型 ~10µs）
    p.stop()
