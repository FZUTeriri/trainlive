"""`import trainlive` 用法（docs/02 §4.3/§4.4）+ 幂等重试 + atexit 预算。

覆盖：
- `init()` 返回 RunHandle，`log_metrics/log_event/note/register_asset/register_dataset`
  全部只入队（不阻塞），且最终能送达；
- `rank_gate="auto"`（F16：只有全局 rank0 上报指标）；
- `enabled=False` / 未 init 时是安全的空操作；
- `with trainlive.init(...) as run:` 上下文管理器（异常时 status=failed 且**不吞训练异常**）；
- 同一 batch 重试期间 **batch_id 不变**（幂等键稳定）；
- `atexit` ≤2 s 且不丢数据（进程退出后 WAL 里仍有待发批次）。
"""

from __future__ import annotations

import gzip
import json
import os
import subprocess
import sys
import time

import pytest

import trainlive
from conftest import CLIENT_DIR, client_env
from trainlive.config import Config
from trainlive.runtime import RunHandle, Runtime, set_current


def _wait(pred, timeout=8.0, interval=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if pred():
                return True
        except Exception:
            pass
        time.sleep(interval)
    return False


def _init_direct(cfg, **kw):
    """绕过 Config.load 直接起 Runtime（测试里更可控）。"""
    from trainlive.util import Logger
    rt = Runtime(cfg, role="sidecar", logger=Logger("test", "error"), **kw)
    rt.start()
    set_current(rt)
    return RunHandle(rt)


# ---------------------------------------------------------------------------
# import 模式的 API 表面
# ---------------------------------------------------------------------------

def test_import_mode_api_roundtrip(tmp_cfg, mock_server, tmp_path):
    srv = mock_server()
    cfg = tmp_cfg(server=srv.url)
    run = _init_direct(cfg)
    try:
        assert isinstance(run, RunHandle)
        assert run.log_metrics({"train/loss": 0.5}, step=1)
        assert run.log_metrics(2, {"train/loss": 0.4})           # docs/02 风格
        assert run.log_loss(3, 0.3)
        assert run.log_grad_norm(3, 1.5)
        assert run.log_event("note", step=3, message="hi")
        assert trainlive.note("manual note", step=3)
        assert run.log_metrics({"val/loss": 0.2}, step=3, stream="val")
        # 等两条流都到齐再比集合：val 可能落在后一个批次里（metric 攒批 0.2s 才 flush），
        # 只等「≥4 条」会在批次边界上抖动（曾在本套件整体运行时偶发失败）。
        assert _wait(lambda: {"train", "val"} <=
                     {r["stream"] for r in srv.records_of_type("metrics")}, timeout=15.0)
        streams = {r["stream"] for r in srv.records_of_type("metrics")}
        assert streams == {"train", "val"}
        vals = [r for r in srv.records_of_type("metrics") if r["stream"] == "val"]
        assert vals[0]["values"] == {"val/loss": 0.2}
        assert run.run_id == srv.run_id
        # dataset / asset 登记
        ds = tmp_path / "data.jsonl"
        ds.write_text('{"a": 1}\n{"a": 2}\n')
        did = run.register_dataset("mydata", str(ds), role="train", tags=["t"])
        aid = run.register_asset("config.yaml", str(ds), name="cfg")
        assert did and aid
        assert _wait(lambda: len(srv.records_of_type("dataset.register")) == 1)
        assert _wait(lambda: len(srv.records_of_type("asset.register")) == 1)
        dsrec = srv.records_of_type("dataset.register")[0]
        assert dsrec["num_samples"] == 2 and dsrec["role"] == "train"
        assert dsrec["sha256"]
        # F17：location 必须带 node_id（缺了服务端会整批 400）
        assert dsrec["location"]["node_id"] == "cp0"
        assert isinstance(dsrec["location"]["storage"], str)
        asset = srv.records_of_type("asset.register")[0]
        assert asset["location"]["node_id"] == "cp0", "F17：asset.location.node_id 必填"
        assert isinstance(asset["location"]["storage"], str)
    finally:
        run.finish("finished", exit_code=0)
        assert _wait(lambda: srv.finishes, 5.0)


def test_context_manager_does_not_swallow_exception(tmp_cfg, mock_server):
    srv = mock_server()
    cfg = tmp_cfg(server=srv.url)
    run = _init_direct(cfg)
    raised = False
    try:
        with run:
            raise ValueError("train blew up")
    except ValueError:
        raised = True
    assert raised, "__exit__ 必须返回 False，绝不吞训练异常"
    assert _wait(lambda: srv.finishes, 5.0)
    assert srv.finishes[-1]["status"] == "failed"
    events = [r for r in srv.all_records() if r["type"] == "event"]
    assert any(e["kind"] == "run.failed" for e in events)


def test_enabled_false_is_noop(tmp_cfg, mock_server):
    srv = mock_server()
    cfg = tmp_cfg(server=srv.url).replace(enabled=False)
    rt = Runtime(cfg, role="sidecar")
    rt.metrics_enabled = False
    set_current(rt)
    assert rt.submit_metrics(1, {"train/loss": 1.0}) is False
    assert rt.submit_event("note", message="x") is False
    assert rt.register_asset("config.yaml", "/tmp/x") is None
    rt.start()                      # 禁用时不启动线程
    assert srv.request_count() == 0


def test_module_level_calls_without_init_are_safe():
    set_current(None)
    assert trainlive.log_metrics(1, {"train/loss": 1.0}) is False
    assert trainlive.log_event("note") is False
    assert trainlive.note("x") is False
    assert trainlive.register_asset("config.yaml", "/tmp/x") is None
    assert trainlive.current_run() is None
    assert trainlive.flush(timeout_s=0.1) is False
    trainlive.finish()              # 不应抛异常
    trainlive.heartbeat()


def test_rank_gate_auto_blocks_non_zero_rank(tmp_cfg, mock_server, monkeypatch):
    """F16：iteration 行只有 rank0 打印 → 非 0 rank 不上报 metrics。"""
    srv = mock_server()
    monkeypatch.setenv("RANK", "3")
    monkeypatch.setenv("LOCAL_RANK", "3")
    monkeypatch.setenv("WORLD_SIZE", "8")
    cfg = tmp_cfg(server=srv.url)
    run = trainlive.init(run_name="rank3", node_id="cp0", server=srv.url,
                         hw_enabled=False, buffer_dir=cfg.buffer_dir,
                         token_file=cfg.token_file, config_file=None)
    try:
        assert run.log_metrics({"train/loss": 1.0}, step=1) is False
    finally:
        run.finish("finished")


def test_same_batch_id_across_retries(tmp_cfg, mock_server):
    """幂等键稳定：重试同一批次时 batch_id 不变（服务端据此去重）。"""
    # 只让 /batches 失败（注册先成功），避免"注册批阻塞队头"干扰本用例
    srv = mock_server(mode="http_500_batches")
    cfg = tmp_cfg(server=srv.url, max_attempts=50, backoff_base_s=0.05,
                  backoff_cap_s=0.1)
    run = _init_direct(cfg)
    try:
        run.log_metrics({"train/loss": 0.7}, step=1)
        assert _wait(lambda: len([r for r in srv.requests
                                  if r["path"].endswith("/batches")]) >= 3, 10.0)
        srv.mode = "ok"
        assert _wait(lambda: srv.records_of_type("metrics"), 10.0)
        from collections import Counter
        ids = []
        seen_bodies = {}
        for r in srv.requests:
            if not r["path"].endswith("/batches"):
                continue
            try:
                env = json.loads(r["body"].decode())
            except Exception:
                continue
            bid = env["batch_id"]
            ids.append(bid)
            body_key = json.dumps(env.get("records"), sort_keys=True)
            if bid in seen_bodies:
                assert seen_bodies[bid] == body_key, \
                    "同一 batch_id 重试时内容必须完全一致（幂等）"
            seen_bodies[bid] = body_key
        counts = Counter(ids)
        assert max(counts.values()) >= 3, "应有多次重试，实际 %s" % counts
        # sys.snapshot 等不同流可以各有 batch_id；关键是"每个 batch_id 稳定复用"
        assert len(counts) <= 3, "batch_id 数量异常：%s" % counts
    finally:
        srv.mode = "ok"
        run.finish("finished")


# ---------------------------------------------------------------------------
# atexit 预算：≤2 s，且数据落盘不丢
# ---------------------------------------------------------------------------

ATEXIT_SCRIPT = r'''
import json, os, sys, time
sys.path.insert(0, {client!r})
import trainlive
buf = {buf!r}
run = trainlive.init(run_name="atexit", node_id="cp0",
                     server="http://127.0.0.1:1", hw_enabled=False,
                     buffer_dir=buf, heartbeat_interval_s=3600)
t0 = time.time()
for i in range(500):
    trainlive.log_metrics({{"train/loss": 1.0 / (i + 1)}}, step=i + 1)
print("SUBMIT_MS=%.1f" % ((time.time() - t0) * 1000))
# 不调用 finish()，直接让解释器退出 → 触发 atexit
'''


def test_atexit_budget_and_no_data_loss(tmp_path):
    buf = str(tmp_path / "buf")
    script = tmp_path / "atexit_case.py"
    script.write_text(ATEXIT_SCRIPT.format(client=CLIENT_DIR, buf=buf))
    t0 = time.time()
    p = subprocess.run([sys.executable, str(script)], capture_output=True, text=True,
                       env=client_env(), timeout=60)
    elapsed = time.time() - t0
    assert p.returncode == 0, p.stderr
    submit_ms = float([ln for ln in p.stdout.splitlines()
                       if ln.startswith("SUBMIT_MS=")][0].split("=")[1])
    assert submit_ms < 2000, "500 次打点耗时 %.1f ms 过长" % submit_ms
    assert elapsed < 15, "进程退出耗时 %.1f s 过长（atexit 预算 2 s）" % elapsed
    # 未发出去的数据必须留在磁盘（下次启动回放），不能静默丢失
    pending = os.path.join(buf, "pending")
    inflight = os.path.join(buf, "inflight")
    files = (os.listdir(pending) if os.path.isdir(pending) else []) + \
            (os.listdir(inflight) if os.path.isdir(inflight) else [])
    assert files, "atexit 后 WAL 里应有待发批次（数据不丢）"
    metrics_total = 0
    all_total = 0
    for name in files:
        path = os.path.join(pending, name) if os.path.exists(
            os.path.join(pending, name)) else os.path.join(inflight, name)
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            env = json.load(fh)
        for rec in env["records"]:
            all_total += 1
            if rec.get("type") == "metrics":
                metrics_total += 1
    assert metrics_total == 500, "落盘 metrics 记录数 %d ≠ 提交的 500" % metrics_total
    assert all_total >= 500


# ---------------------------------------------------------------------------
# T1 采样间隔：三来源取 max（用户配置 / 服务端 hint / 自测建议）
# ---------------------------------------------------------------------------

def test_hw_interval_effective_is_max_of_three_sources(tmp_cfg):
    from trainlive.runtime import Runtime
    cfg = tmp_cfg(server="http://127.0.0.1:1", hw_interval_s=5.0, hw_enabled=False)
    rt = Runtime(cfg, role="sidecar")
    assert rt.hw_interval_effective() == 5.0
    assert rt._decider() == "user_config"

    # 服务端 hint 可以放宽
    rt._hw_hint_interval = 15.0
    rt._refresh_hw_interval("test-hint")
    assert rt.hw_interval_effective() == 15.0
    assert rt.cfg.hw_interval_s == 15.0
    assert rt._decider() == "server_hint"

    # 自测建议低于 hint → hint 生效
    rt._hw_suggested_interval = 12.4
    rt._refresh_hw_interval("test-selftest")
    assert rt.hw_interval_effective() == 15.0

    # hint 变低 → 自测建议（12.4）生效，不会被压回 5
    rt._hw_hint_interval = 3.0
    rt._refresh_hw_interval("test-hint-low")
    assert rt.hw_interval_effective() == 12.4
    assert rt.cfg.hw_interval_s == 12.4
    assert rt._decider() == "selftest"


def test_apply_hints_does_not_lower_below_user_config(tmp_cfg):
    from trainlive.runtime import Runtime
    cfg = tmp_cfg(server="http://127.0.0.1:1", hw_interval_s=20.0, hw_enabled=False)
    rt = Runtime(cfg, role="sidecar")
    rt._apply_hints({"hw_interval_s": 5})
    assert rt.cfg.hw_interval_s == 20.0, "hint 不得把间隔压到用户配置以下"
    rt._apply_hints({"hw_interval_s": 30})
    assert rt.cfg.hw_interval_s == 30.0


# ---------------------------------------------------------------------------
# 毒丸防护：宁可本地不登记，也不要把会被服务端整批 400 的记录塞进批次
# ---------------------------------------------------------------------------

def test_register_dataset_without_sha256_is_skipped(tmp_cfg, mock_server, tmp_path,
                                                    monkeypatch):
    srv = mock_server()
    run = _init_direct(tmp_cfg(server=srv.url))
    try:
        big = tmp_path / "huge.jsonl"
        big.write_text('{"a":1}\n')
        # 模拟"超大文件算不出 sha256"（HASH_MAX_BYTES 之外）
        from trainlive import datasets as DS
        monkeypatch.setattr(DS, "file_sha256", lambda *a, **k: None)
        assert run.register_dataset("huge", str(big), role="train") is None
        assert run._rt.counters.get("dataset_skipped_no_sha256_total") == 1
        time.sleep(0.3)
        assert srv.records_of_type("dataset.register") == []
    finally:
        run.finish("finished")


def test_register_asset_missing_path_is_skipped(tmp_cfg, mock_server):
    srv = mock_server()
    run = _init_direct(tmp_cfg(server=srv.url))
    try:
        assert run.register_asset("checkpoint.dcp", "/nonexistent/iter_0000001") is None
        assert run._rt.counters.get("asset_skipped_missing_path_total") == 1
        time.sleep(0.3)
        assert srv.records_of_type("asset.register") == []
    finally:
        run.finish("finished")


# ---------------------------------------------------------------------------
# 断网重放：复用持久化的 client_run_id（补发数据必须落到同一个 run）
# ---------------------------------------------------------------------------

def test_client_run_id_is_reused_across_restarts(tmp_cfg):
    from trainlive.buffer import WalBuffer
    from trainlive.runtime import Runtime
    cfg = tmp_cfg(server="http://127.0.0.1:1", hw_enabled=False)
    rt1 = Runtime(cfg, role="sidecar")
    first = rt1.client_run_id
    rt1._save_state()
    # 同一个 buffer 目录重新起一个 Runtime（模拟进程重启/断网恢复）
    rt2 = Runtime(cfg, role="sidecar")
    assert rt2.client_run_id == first, "重启后必须复用 client_run_id（否则补发进另一个 run）"


# ---------------------------------------------------------------------------
# client.clock_skew（docs/02 §2.4/§2.11 契约要求；CP0 实测慢 7.3 s）
# ---------------------------------------------------------------------------

def _rt_with_offset(tmp_cfg, offset_ms):
    from trainlive.runtime import Runtime
    cfg = tmp_cfg(server="http://127.0.0.1:1", hw_enabled=False)
    rt = Runtime(cfg, role="sidecar")
    rt.transport.clock = {
        "offset_ms": offset_ms, "rtt_ms": 20.0,
        "synced_at_unix_ms": int(time.time() * 1000),
        "skew_warn": bool(offset_ms is not None and abs(offset_ms) > 5000),
    }
    return rt


def test_clock_skew_event_emitted_over_threshold(tmp_cfg):
    rt = _rt_with_offset(tmp_cfg, 7288.0)          # CP0 实测值
    ev = rt._check_clock_skew()
    assert ev is not None, "|offset| > 5s 必须发 client.clock_skew"
    assert ev["kind"] == "client.clock_skew" and ev["severity"] == "warn"
    assert ev["payload"]["offset_ms"] == 7288.0
    assert ev["payload"]["action"] == "reported_only"     # 客户端不改节点时间
    assert ev["payload"]["node_clock"] == "behind"
    assert rt.pipeline.queues[0].qsize() >= 1             # 进 P0 队列（不可丢）


def test_clock_skew_not_emitted_below_threshold(tmp_cfg):
    rt = _rt_with_offset(tmp_cfg, 120.0)
    assert rt._check_clock_skew() is None
    assert rt.pipeline.queues[0].qsize() == 0


def test_clock_skew_severity_error_over_5min(tmp_cfg):
    rt = _rt_with_offset(tmp_cfg, 400000.0)
    ev = rt._check_clock_skew()
    assert ev is not None and ev["severity"] == "error"


def test_clock_skew_deduped_until_offset_changes(tmp_cfg):
    rt = _rt_with_offset(tmp_cfg, 7288.0)
    assert rt._check_clock_skew() is not None
    assert rt._check_clock_skew() is None, "偏移没变化不应重复刷事件"
    rt.transport.clock["offset_ms"] = 9500.0               # 明显变化 → 再报一次
    assert rt._check_clock_skew() is not None


def test_clock_skew_ignored_when_offset_unknown(tmp_cfg):
    rt = _rt_with_offset(tmp_cfg, None)
    assert rt._check_clock_skew() is None


def test_clock_skew_reaches_server_end_to_end(tmp_cfg, mock_server):
    """端到端：偏移超阈值时事件真的落到服务端（P0，不被丢弃）。"""
    srv = mock_server()
    from trainlive.runtime import Runtime
    run = _init_direct(tmp_cfg(server=srv.url))
    try:
        run._rt.transport.clock = {"offset_ms": 7300.0, "rtt_ms": 18.0,
                                   "synced_at_unix_ms": int(time.time() * 1000),
                                   "skew_warn": True}
        assert run._rt._check_clock_skew() is not None
        assert _wait(lambda: [r for r in srv.all_records()
                              if r.get("kind") == "client.clock_skew"], 8.0)
        ev = [r for r in srv.all_records() if r.get("kind") == "client.clock_skew"][0]
        assert ev["severity"] == "warn" and ev["payload"]["offset_ms"] == 7300.0
    finally:
        run.finish("finished")
