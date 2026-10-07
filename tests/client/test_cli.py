"""CLI 回归测试（P0：`python3 -m trainlive sidecar` 曾因 dest 与 Config 字段不一致而 100% 崩溃）。

包含三类：
1. 两个子命令 `--help` 都能跑（退出码 0）；
2. **argparse dest 全集 → Config 字段** 的对拍（以后加参数不会再崩）；
3. 真起一次 `doctor` 与一次 `sidecar`（含 SIGTERM 收尾）。
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time

import pytest

from conftest import CLIENT_DIR, client_env
from trainlive.__main__ import build_parser
from trainlive.config import CLI_ALIASES, Config

# 这些 CLI 开关只服务于子命令自身，不需要映射到 Config 字段
CLI_ONLY_DESTS = {"help", "cmd", "version", "skip_network", "skip_hw", "json",
                  "config_file"}   # config_file 是 Config.load() 的入参，不是 Config 字段


def _subcommands():
    parser = build_parser()
    for action in parser._actions:                                  # noqa: SLF001
        if isinstance(action, argparse._SubParsersAction):          # noqa: SLF001
            return action.choices
    return {}


def test_all_cli_dests_map_to_config_or_ignored():
    """对拍：每个子命令的每个 dest，要么能映射到 Config 字段，要么在显式忽略集里。"""
    fields = set(Config.__dataclass_fields__.keys())
    subcommands = _subcommands()
    assert set(subcommands) == {"sidecar", "doctor"}
    problems = []
    for name, sp in subcommands.items():
        for action in sp._actions:                                  # noqa: SLF001
            dest = action.dest
            if dest in CLI_ONLY_DESTS:
                continue
            key = CLI_ALIASES.get(dest, dest.replace("-", "_"))
            if key not in fields:
                problems.append("%s: --%s (dest=%s) 无法映射到 Config 字段"
                                % (name, action.option_strings, dest))
    assert not problems, problems


def test_help_runs_for_both_subcommands():
    for cmd in ("sidecar", "doctor"):
        p = subprocess.run([sys.executable, "-m", "trainlive", cmd, "--help"],
                           capture_output=True, text=True, env=client_env(),
                           timeout=60)
        assert p.returncode == 0, p.stderr
        assert "--" in p.stdout


def test_cli_dict_never_passes_unknown_keys():
    """`_cli_dict` 出来的键必须都能被 Config.load 吃掉（历史 bug：doctor 的开关）。"""
    from trainlive.__main__ import _cli_dict
    parser = build_parser()
    for argv in (["sidecar", "--log", "x.log", "--run-name", "r"],
                 ["doctor", "--skip-network", "--skip-hw", "--json"]):
        args = parser.parse_args(argv)
        flat = _cli_dict(args)
        cfg = Config.load(cli=flat, env={})
        assert cfg is not None
    # doctor 的 store_true 默认值不得被当成"显式传入"
    args = parser.parse_args(["doctor"])
    flat = _cli_dict(args)
    assert "skip_network" not in flat and "json" not in flat


def test_sidecar_log_dest_maps_to_log_path():
    parser = build_parser()
    args = parser.parse_args(["sidecar", "--log", "/tmp/x.log"])
    assert args.log_path == "/tmp/x.log"
    flat = __import__("trainlive.__main__", fromlist=["_cli_dict"])._cli_dict(args)
    cfg = Config.load(cli=flat, env={})
    assert cfg.log_path == "/tmp/x.log"


def test_doctor_real_run_exits_zero(tmp_path):
    token = tmp_path / "token"
    token.write_text("tok\n")
    ca = tmp_path / "ca.crt"
    ca.write_text("-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----\n")
    p = subprocess.run(
        [sys.executable, "-m", "trainlive", "doctor", "--skip-network", "--skip-hw",
         "--node", "cp0", "--buffer-dir", str(tmp_path / "buf"),
         "--token-file", str(token), "--ca-bundle", str(ca), "--json"],
        capture_output=True, text=True, env=client_env(), timeout=120)
    assert p.returncode == 0, "doctor 必须退出码 0，stderr=%s\nstdout=%s" % (p.stderr,
                                                                            p.stdout)
    data = json.loads(p.stdout)
    assert data["ok"] is True
    names = {r["check"] for r in data["results"]}
    assert {"zero_dependency", "node_id", "token_file", "buffer_dir",
            "python"} <= names


def test_sidecar_starts_parses_and_sigterm_finishes(tmp_path, mock_server):
    """真起一次 sidecar 子进程：能解析 metrics、SIGTERM 后干净收尾。"""
    srv = mock_server()
    log = tmp_path / "train.log"
    log.write_text("")                      # 先建空日志：模拟"sidecar 先起、训练后写"
    token = tmp_path / "token"
    token.write_text("tok\n")
    sidecar_log = tmp_path / "sidecar.log"
    fake = None
    proc = subprocess.Popen(
        [sys.executable, "-m", "trainlive", "sidecar", "--log", str(log),
         "--node", "cp0", "--server", srv.url, "--run-name", "cli-test",
         "--project", "cli-test", "--no-hw", "--poll-interval", "0.05",
         "--token-file", str(token), "--buffer-dir", str(tmp_path / "buf"),
         "--log-file", str(sidecar_log), "--max-seconds", "20",
         "--finish-idle-gap", "3", "--finish-grace", "3"],
        env=client_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        # 等 sidecar 完成注册（证明 tail 已就位）后再开始"训练"，避免 tail 语义
        # （默认只跟新增行）导致测试自身丢行
        deadline = time.time() + 20
        while time.time() < deadline and not srv.requests:
            if proc.poll() is not None:
                break
            time.sleep(0.05)
        fake = subprocess.Popen(
            [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                          "fake_train.py"),
             "--log", str(log), "--steps", "8", "--interval", "0.05"],
            env=client_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 25
        while time.time() < deadline:
            if len(srv.records_of_type("metrics")) >= 8:
                break
            if proc.poll() is not None:
                break
            time.sleep(0.1)
        metrics = srv.records_of_type("metrics")
        assert len(metrics) == 8, ("CLI 未把 metrics 报上来（进程 rc=%s）\n%s"
                                   % (proc.poll(), sidecar_log.read_text()[-3000:]))
        assert proc.poll() is None, "sidecar 不应提前退出"
        proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=40)
        assert rc == 0, "SIGTERM 后应正常退出，实际 rc=%s" % rc
        assert srv.finishes, "收尾必须显式发 run.finish"
        assert srv.finishes[-1]["status"] in ("aborted", "finished")
    finally:
        if fake is not None:
            fake.terminate()
            try:
                fake.wait(timeout=5)
            except Exception:
                fake.kill()
        if proc.poll() is None:
            proc.kill()
        out, err = proc.communicate(timeout=5)
        # sidecar 自己的日志不能污染训练日志（docs/02 §4.5-10）
        assert out == "", "sidecar 不应往 stdout 写东西（会污染 tee 日志）"
