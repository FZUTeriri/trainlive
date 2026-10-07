"""端到端集成：**假训练写真实格式日志 → sidecar 子进程 → mock 服务端**。

验收点（task-7 第 3 条 + F7/F8/F13/F14）：
- 上报的记录数与日志里解析出的行数**一一对应**（批次数与 seq 连续性可核）；
- val 行（`val_interval>0`）产生 stream=val 的 `val/loss`，无 val 行时不产生；
- checkpoint 落盘 → `checkpoint.saved` 事件 + （F13 合格时）`asset.register`；
- 结束判定（F8 三条件）自动收尾，进程自行退出且 rc=0，WAL 排空。
"""

from __future__ import annotations

import gzip
import json
import os
import subprocess
import sys
import time

from conftest import CLIENT_DIR, client_env
from trainlive.parser import parse_metric_line, parse_save, parse_val

HERE = os.path.dirname(os.path.abspath(__file__))
FAKE_TRAIN = os.path.join(HERE, "fake_train.py")

CONFIG_YAML = """\
training:
  train_iters: 12
  global_batch_size: 8
  micro_batch_size: 1
  gradient_accumulation_steps: 1
  lr: 1.0e-5
  min_lr: 1.0e-7
  lr_decay_style: cosine
  weight_decay: 0.01
  seq_length: 512
  save_interval: 12
  val_interval: 2
  save: ./save_path
  ckpt_manager: dcp
  save_format: dcp
"""


def _wait(pred, timeout=40.0, interval=0.1):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if pred():
                return True
        except Exception:
            pass
        time.sleep(interval)
    return False


def _run_sidecar_case(tmp_path, mock_server, *, steps: int, val_every: int,
                      with_checkpoint: bool, extra_args=(), finish_idle_gap=2.0):
    srv = mock_server()
    log = tmp_path / "train.log"
    log.write_text("")
    cfg = tmp_path / "config.yaml"
    cfg.write_text(CONFIG_YAML)
    token = tmp_path / "token"
    token.write_text("tok\n")
    save_root = tmp_path / "save_path"
    save_root.mkdir(exist_ok=True)
    sidecar_log = tmp_path / "sidecar.log"

    argv = [sys.executable, "-m", "trainlive", "sidecar", "--log", str(log),
            "--config", str(cfg), "--node", "cp0", "--server", srv.url,
            "--run-name", "itest", "--project", "itest", "--no-hw",
            "--poll-interval", "0.05", "--token-file", str(token),
            "--buffer-dir", str(tmp_path / "buf"), "--log-file", str(sidecar_log),
            "--checkpoint-root", str(save_root), "--finish-idle-gap",
            str(finish_idle_gap), "--finish-grace", "5", "--max-seconds", "40"]
    argv.extend(extra_args)
    proc = subprocess.Popen(argv, env=client_env(), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    # 等 sidecar 注册完成（tail 就位）再"开始训练" —— 默认 tail 只跟新增行
    assert _wait(lambda: srv.requests, timeout=25), "sidecar 未在 25s 内启动"
    train_argv = [sys.executable, FAKE_TRAIN, "--log", str(log), "--steps", str(steps),
                  "--interval", "0.05", "--val-every", str(val_every)]
    if with_checkpoint:
        train_argv += ["--save-root", str(save_root)]
    fake = subprocess.Popen(train_argv, env=client_env(), stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    return srv, proc, fake, log, save_root, sidecar_log


def test_sidecar_end_to_end_counts_match_log_lines(tmp_path, mock_server):
    steps, val_every = 12, 3
    srv, proc, fake, log, save_root, sidecar_log = _run_sidecar_case(
        tmp_path, mock_server, steps=steps, val_every=val_every, with_checkpoint=True)
    try:
        fake.wait(timeout=30)
        # 等 sidecar 自行收尾（F8：达到 total_iters + checkpoint 落盘 + 日志静默）
        rc = proc.wait(timeout=40)
        assert rc == 0, "sidecar 应自行退出且 rc=0，实际 %s\n%s" % (
            rc, sidecar_log.read_text()[-2000:])

        # --- 日志侧的"真值"（独立解析，不用产品代码的运行时）---
        lines = log.read_text().splitlines()
        parsed_metrics = [parse_metric_line(ln) for ln in lines]
        parsed_metrics = [r for r in parsed_metrics if r]
        parsed_vals = [parse_val(ln) for ln in lines]
        parsed_vals = [v for v in parsed_vals if v]
        parsed_saves = [parse_save(ln) for ln in lines]
        parsed_saves = [s for s in parsed_saves if s is not None]
        assert len(parsed_metrics) == steps
        assert len(parsed_vals) == steps // val_every
        assert parsed_saves == [steps]

        # --- 上报侧：metrics 一一对应 ---
        metrics = [r for r in srv.records_of_type("metrics") if r["stream"] == "train"]
        assert len(metrics) == len(parsed_metrics), \
            "上报 metrics 条数 %d ≠ 解析行数 %d" % (len(metrics), len(parsed_metrics))
        assert [m["step"] for m in metrics] == [r["step"] for r in parsed_metrics]
        assert all(m["values"]["train/loss"] == r["loss"]
                   for m, r in zip(metrics, parsed_metrics))
        assert all(m["values"]["train/iteration_time_ms"]
                   == r["iteration_time_ms"] for m, r in zip(metrics, parsed_metrics))

        # --- val：stream=val 且 step 对齐 ---
        vals = [r for r in srv.records_of_type("metrics") if r["stream"] == "val"]
        assert [v["step"] for v in vals] == [p[0] for p in parsed_vals]
        assert all(abs(v["values"]["val/loss"] - p[1]) < 1e-12
                   for v, p in zip(vals, parsed_vals))

        # --- checkpoint 事件 + 资产登记（F13）---
        events = [r for r in srv.all_records() if r["type"] == "event"]
        kinds = [e["kind"] for e in events]
        assert "checkpoint.saved" in kinds
        assets = srv.records_of_type("asset.register")
        assert assets, "F13 合格的 checkpoint 必须产生 asset.register"
        asset = [a for a in assets if a["kind"] == "checkpoint.dcp"][0]
        assert asset["step"] == steps
        assert asset["file_count"] == 129            # 128 分片 + .metadata
        assert asset["size_bytes"] > 0
        assert asset["keep"] is True
        assert asset["archive"]["state"] == "none"
        # F17：location.node_id 必填（真机曾因缺它被服务端整批拒收）
        assert asset["location"]["node_id"] == "cp0"
        assert isinstance(asset["location"]["storage"], str) and asset["location"]["storage"]

        # --- run.register 的配置摘要（F14：UI 靠 val_interval 判断是否启用验证）---
        # run.register 走 A2 `POST /api/v1/runs`（单条记录），不在 batches 里
        reg_reqs = [r for r in srv.requests if r["path"] == "/api/v1/runs"]
        assert reg_reqs, "必须调用 A2 注册 run"
        reg = json.loads(reg_reqs[-1]["body"].decode("utf-8"))
        assert reg["type"] == "run.register"
        kp = reg["config"]["key_params"]
        assert kp["val_interval"] == 2 and kp["train_iters"] == 12
        assert "val/loss" in reg["expected"]["metric_keys"]
        assert reg["config"]["sha256"]
        assert reg["extra"]["identity"]["dmi_serial"] or reg["nodes"][0]["node_id"] == "cp0"

        # --- 收尾：finish 记录 + WAL 排空 ---
        assert srv.finishes and srv.finishes[-1]["status"] == "finished"
        assert srv.finishes[-1]["final"]["last_step"] == steps
        buf = tmp_path / "buf"
        pending = os.path.join(buf, "pending")
        assert os.path.isdir(pending) and os.listdir(pending) == [], "WAL 必须排空"

        # --- 批维度：batch_id 唯一、seq 连续、gzip 正确 ---
        envs = srv.batch_envelopes()
        ids = [e["batch_id"] for e in envs]
        assert len(ids) == len(set(ids)), "batch_id 必须唯一"
        for env in envs:
            assert env["seq_lo"] <= env["seq_hi"]
            assert env["client"]["node_id"] == "cp0"
            exp = [r["seq"] for r in env["records"]]
            assert exp == list(range(env["seq_lo"], env["seq_hi"] + 1)), \
                "同一批内 seq 必须连续"
        assert all(r["headers"].get("content-encoding") == "gzip"
                   for r in srv.requests if r["path"].endswith("/batches"))
        # sidecar 自己的日志不写 stdout（不污染 tee 日志）
        out, _err = proc.communicate(timeout=5)
        assert out == ""
    finally:
        if proc.poll() is None:
            proc.kill()
        if fake.poll() is None:
            fake.kill()


def test_sidecar_without_val_and_without_checkpoint(tmp_path, mock_server):
    """F7：没有 val 行就不发 val/loss；没有 checkpoint 目录也不报错。"""
    srv, proc, fake, log, save_root, sidecar_log = _run_sidecar_case(
        tmp_path, mock_server, steps=6, val_every=0, with_checkpoint=False,
        finish_idle_gap=2.0, extra_args=["--no-register-assets"])
    try:
        fake.wait(timeout=20)
        rc = proc.wait(timeout=40)
        assert rc == 0, sidecar_log.read_text()[-2000:]
        assert [r for r in srv.records_of_type("metrics") if r["stream"] == "val"] == []
        assert srv.records_of_type("asset.register") == []
        metrics = [r for r in srv.records_of_type("metrics") if r["stream"] == "train"]
        assert len(metrics) == 6
    finally:
        if proc.poll() is None:
            proc.kill()
        if fake.poll() is None:
            fake.kill()


def test_sidecar_from_start_replays_history(tmp_path, mock_server):
    """--from-start 回放已有历史日志（导入历史 run 用）。"""
    srv = mock_server()
    log = tmp_path / "train.log"
    subprocess.run([sys.executable, FAKE_TRAIN, "--log", str(log), "--steps", "5",
                    "--interval", "0.0"], env=client_env(), check=True, timeout=60)
    token = tmp_path / "token"
    token.write_text("tok\n")
    sidecar_log = tmp_path / "sidecar.log"
    proc = subprocess.Popen(
        [sys.executable, "-m", "trainlive", "sidecar", "--log", str(log),
         "--node", "cp0", "--server", srv.url, "--run-name", "replay", "--no-hw",
         "--poll-interval", "0.05", "--token-file", str(token),
         "--buffer-dir", str(tmp_path / "buf"), "--log-file", str(sidecar_log),
         "--from-start", "--finish-idle-gap", "1", "--max-seconds", "20",
         "--no-exit-on-parent-exit"],
        env=client_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert _wait(lambda: len([r for r in srv.records_of_type("metrics")]) >= 5,
                     timeout=30), sidecar_log.read_text()[-2000:]
        assert proc.wait(timeout=40) == 0
        assert len(srv.records_of_type("metrics")) == 5
    finally:
        if proc.poll() is None:
            proc.kill()
