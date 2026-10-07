"""传输 + 运行时：真实 HTTP 往返（本地 mock 服务端），验证鉴权/压缩/幂等/重试/回放。"""

from __future__ import annotations

import gzip
import json
import os
import time

import pytest

from trainlive import records as R
from trainlive.runtime import Runtime
from trainlive.util import Logger


def wait_until(pred, timeout=8.0, interval=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if pred():
                return True
        except Exception:
            pass
        time.sleep(interval)
    return False


def _runtime(cfg, logger=None) -> Runtime:
    rt = Runtime(cfg, role="sidecar", logger=logger or Logger("test", "error"))
    rt.start()
    return rt


def test_register_then_batches_with_bearer_and_gzip(tmp_cfg, mock_server, tmp_path):
    srv = mock_server()
    token_file = tmp_path / "token"
    token_file.write_text("tok-abc\n")
    cfg = tmp_cfg(server=srv.url, token_file=str(token_file))
    rt = _runtime(cfg)
    try:
        for i in range(1, 4):
            rt.submit_metrics(i, {"train/loss": 1.0 / i})
        assert wait_until(lambda: len(srv.records_of_type("metrics")) >= 3)
        # 注册端点被调用，且带上 Bearer（注册与批次是两条独立请求，分别等待）
        assert wait_until(lambda: srv.find(lambda r: r["path"] == "/api/v1/runs")
                          is not None, 10.0), "run.register 未送达"
        reg = srv.find(lambda r: r["path"] == "/api/v1/runs")
        assert reg["headers"]["authorization"] == "Bearer tok-abc"
        # 批次带 gzip 与 X-TL-* 头
        assert wait_until(lambda: srv.find(lambda r: r["path"].endswith("/batches"))
                          is not None, 10.0), "批次未送达"
        batch = srv.find(lambda r: r["path"].endswith("/batches"))
        assert batch["headers"].get("content-encoding") == "gzip"
        assert batch["headers"]["x-tl-schema"] == "1.0"
        assert batch["headers"]["x-tl-node"] == "cp0"
        assert batch["headers"]["x-tl-replay"] == "0"
        # run_id 来自服务端，之后的批次走 /runs/{run_id}/batches
        assert wait_until(lambda: any(r["path"] == "/api/v1/runs/%s/batches" % srv.run_id
                                      for r in srv.requests))
        metric = srv.records_of_type("metrics")[0]
        assert metric["stream"] == "train"
        assert "train/loss" in metric["values"]
    finally:
        rt.finish("finished", exit_code=0, drain_s=3.0)


def test_envelope_fields_arrive_intact(tmp_cfg, mock_server):
    srv = mock_server()
    cfg = tmp_cfg(server=srv.url)
    rt = _runtime(cfg)
    try:
        rt.submit_metrics(1, {"train/loss": 0.5})
        assert wait_until(lambda: srv.batch_envelopes())
        env = srv.batch_envelopes()[0]
        assert env["schema_version"] == "1.0"
        assert env["client"]["node_id"] == "cp0"
        assert env["seq_lo"] <= env["seq_hi"]
        assert env["sent_at"].endswith("+00:00") or "+" in env["sent_at"]
        assert isinstance(env["sent_at_unix_ms"], int)
    finally:
        rt.finish("finished", drain_s=3.0)


def test_heartbeat_and_finish_endpoints(tmp_cfg, mock_server):
    srv = mock_server()
    cfg = tmp_cfg(server=srv.url)
    rt = _runtime(cfg)
    assert wait_until(lambda: rt.run_id is not None)
    rt.heartbeat()
    assert wait_until(lambda: len(srv.heartbeats) >= 1)
    hb = json.loads(srv.heartbeats[-1].decode())
    assert hb["type"] == "run.heartbeat"
    for k in R.empty_counters():
        assert k in hb["counters"]
    rt.finish("finished", exit_code=0, drain_s=3.0)
    assert wait_until(lambda: srv.finishes, timeout=5.0)
    fin = srv.finishes[-1]
    assert fin["type"] == "run.finish" and fin["status"] == "finished"
    assert fin["exit_code"] == 0
    assert rt.wal.backlog()["batches"] == 0, "收尾后 WAL 必须已排空"


def test_http_500_then_recovery(tmp_cfg, mock_server):
    srv = mock_server(mode="http_500")
    cfg = tmp_cfg(server=srv.url, max_attempts=20)
    rt = _runtime(cfg)
    try:
        rt.submit_metrics(1, {"train/loss": 0.9})
        # 500 → 退避重试，数据留 WAL，不丢
        assert wait_until(lambda: rt.counters.get("http_fail_http5xx_total") >= 1, 5.0)
        srv.mode = "ok"
        # 先等"真的送达"再查 WAL：backlog==0 只代表 WAL 空了，
        # 记录可能还在内存批组里（≤ metric_max_wait_s）尚未落 WAL。
        assert wait_until(lambda: len(srv.records_of_type("metrics")) >= 1, 10.0), \
            "5xx 恢复后数据必须送达"
        assert wait_until(lambda: rt.wal.backlog()["batches"] == 0, 5.0)
        assert rt.wal.dead_count() == 0, "5xx 不得进 dead/"
    finally:
        srv.mode = "ok"
        rt.finish("finished", drain_s=3.0)


def test_4xx_goes_to_dead_not_retried(tmp_cfg, mock_server):
    srv = mock_server()
    cfg = tmp_cfg(server=srv.url)
    rt = _runtime(cfg)

    # 把模式改成"上报端点一律 404"（/time 除外）
    orig_mode = srv.mode
    srv.mode = "http_404"
    try:
        before = srv.request_count()
        rt.submit_metrics(1, {"train/loss": 0.9})
        assert wait_until(lambda: rt.wal.dead_count() >= 1, 8.0)
        time.sleep(1.5)
        # 4xx 不重试：请求数不得无限增长（丢弃事件有 30s 限速，防自我放大）
        assert srv.request_count() - before <= 8, "4xx 风暴：请求数失控"
    finally:
        srv.mode = orig_mode
        rt.finish("finished", drain_s=2.0)


def test_hints_can_change_hw_interval(tmp_cfg, mock_server):
    srv = mock_server(hint_hw_interval=7.0)
    cfg = tmp_cfg(server=srv.url)
    rt = _runtime(cfg)
    try:
        rt.submit_metrics(1, {"train/loss": 0.9})
        assert wait_until(lambda: abs(rt.cfg.hw_interval_s - 7.0) < 0.01, 8.0)
    finally:
        rt.finish("finished", drain_s=2.0)


def test_pending_replay_on_start_is_marked_replay(tmp_cfg, mock_server, tmp_path):
    """崩溃残留：启动时 pending/ 里已有批次 → 回放并标 is_replay=true。"""
    srv = mock_server()
    cfg = tmp_cfg(server=srv.url)
    # 先手动造一个 pending 批次
    from trainlive.buffer import WalBuffer
    wal = WalBuffer(cfg.buffer_dir)
    wal.init_dirs()
    env = R.envelope(session_id="s-old", node_id="cp0", stream="train",
                     records=[R.metrics(seq=1, stream="train", step=1,
                                        values={"train/loss": 2.0})],
                     seq_lo=1, seq_hi=1)
    wal.write_batch("train", 1, env["batch_id"],
                    gzip.compress(json.dumps(env).encode()))
    rt = _runtime(cfg)
    try:
        assert wait_until(lambda: srv.batch_envelopes(), 8.0)
        # 回放批次（可能第一批是 register 之后）应带 is_replay=true
        replays = [e for e in srv.batch_envelopes() if e.get("is_replay")]
        assert replays, "断网残留批次必须以 is_replay=true 回放"
    finally:
        rt.finish("finished", drain_s=2.0)


def test_crash_recovery_moves_inflight_to_pending(tmp_cfg, mock_server):
    cfg = tmp_cfg(server=mock_server().url)
    from trainlive.buffer import WalBuffer
    wal = WalBuffer(cfg.buffer_dir)
    wal.init_dirs()
    env = R.envelope(session_id="s", node_id="cp0", stream="hw",
                     records=[R.hw_sample(seq=1, node_id="cp0", sample_seq=1,
                                          interval_s=5.0, sample_duration_ms=1.0,
                                          partial=False,
                                          cards=[R.card(card_id=0, util_pct=50)])],
                     seq_lo=1, seq_hi=1)
    p = wal.write_batch("hw", 1, env["batch_id"], gzip.compress(json.dumps(env).encode()))
    wal.lease(p)                                  # 模拟"发到一半崩了"
    assert wal.recover() == 1
    assert len(wal.pending_paths()) == 1


def test_max_attempts_moves_to_dead(tmp_cfg, mock_server):
    srv = mock_server(mode="timeout", delay_s=2.0)
    cfg = tmp_cfg(server=srv.url, max_attempts=2)
    rt = _runtime(cfg)
    try:
        rt.submit_metrics(1, {"train/loss": 0.1})
        assert wait_until(lambda: rt.wal.dead_count() >= 1, 15.0)
        assert rt.counters.get("http_fail_network_total") >= 1
    finally:
        rt.finish("finished", drain_s=1.0)
