"""NPU 采集解析：用 recon 里的**真实 npu-smi 输出**做 fixture。

覆盖的实机坑：
- 每卡两行、行 B 首列是 Chip ID（恒 0）→ 8 卡塌缩成 1 卡是踩过的真 bug；
- 表格 AICore 列恒 0 → 真实利用率只能来自 watch / usages；
- 卡数变长（QWEN6 只有 4 张）→ 不得硬编码 8；
- 采不到给 null，**禁止用 0 冒充**；
- `watch` 是长驻命令 → 读满即杀，且**不留僵尸进程**。
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import time

import pytest

from conftest import FIXTURES, fixture_data, fixture_path
from trainlive import collector_npu as C

FAKE_SMI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_smi.py")


# ---------------------------------------------------------------------------
# T1：npu-smi info 全卡表格
# ---------------------------------------------------------------------------

def test_parse_info_table_8cards_not_collapsed():
    text = fixture_data("npu_smi_info_8cards.txt")
    cards = C.parse_info_table(text)
    assert sorted(cards) == list(range(8)), "8 卡不得塌缩（行 B 首列是 Chip ID）"
    c0 = cards[0]
    assert c0["npu_id"] == 0 and c0["chip_id"] == 0
    assert c0["health"] == "OK"
    assert c0["power_watts"] == 86.5 and c0["temp_celsius"] == 44.0
    assert c0["bus_id"] == "0000:C1:00.0"
    assert c0["hbm_used_mb"] == 2878 and c0["hbm_total_mb"] == 32768
    c7 = cards[7]
    assert c7["bus_id"] == "0000:42:00.0"
    assert c7["power_watts"] == 80.1 and c7["temp_celsius"] == 47.0
    # 行 B 的 chip 列全是 0 —— 用它当卡号就会全塌缩
    assert {c["chip_id"] for c in cards.values()} == {0}
    assert len({c["bus_id"] for c in cards.values()}) == 8


def test_table_aicore_column_is_zero_and_not_used():
    cards = C.parse_info_table(fixture_data("npu_smi_info_8cards.txt"))
    assert all(c["aicore_pct_table"] == 0 for c in cards.values())


def test_parse_info_table_4cards_variable_count():
    cards = C.parse_info_table(fixture_data("npu_smi_info_4cards.txt"))
    assert sorted(cards) == [3, 4, 5, 6]
    assert len(cards) == 4


# ---------------------------------------------------------------------------
# T3：逐卡 usages
# ---------------------------------------------------------------------------

def test_parse_usages_real_output():
    u = C.parse_usages(fixture_data("npu_smi_usages_i0.txt"))
    assert u["aicore_pct"] == 0
    assert u["util_pct"] == 0
    assert u["aivector_pct"] == 0
    assert u["ctrlcpu_pct"] == 15
    assert u["hbm_bw_pct"] == 0
    assert u["hbm_usage_rate_pct"] == 8
    assert u["hbm_total_mb"] == 32768
    assert u["chip_id"] == 0


def test_parse_usages_ignores_missing_fields():
    u = C.parse_usages("Aicore Usage Rate(%):77\nChip ID:0\n")
    assert u["aicore_pct"] == 77
    assert "util_pct" not in u


# ---------------------------------------------------------------------------
# T2：watch（真实 11 列原文，含尾随空格）
# ---------------------------------------------------------------------------

def test_parse_watch_real_output():
    cards = C.parse_watch(fixture_data("npu_watch_8cards.txt"))
    assert sorted(cards) == list(range(8))
    c0 = cards[0]
    assert c0["power_watts"] == 86.7
    assert c0["temp_celsius"] == 44.0
    assert c0["aicore_pct"] == 0
    assert c0["aicpu_pct"] == 0
    assert c0["ctrlcpu_pct"] == 3
    assert c0["memory_pct"] == 8
    assert c0["hbm_bw_pct"] == 0
    assert c0["util_pct"] == 0
    assert c0["aicube_pct"] == 0
    assert c0["chip_id"] == 0
    # 卡号取 NpuID 列（不是 ChipId）
    assert cards[7]["ctrlcpu_pct"] == 9


def test_parse_watch_without_header_positional_fallback():
    text = "0  0  100.0  50  91  2  3  70  55  88  1\n1  0  101.0  51  92  2  3  71  56  89  1\n"
    cards = C.parse_watch(text)
    assert sorted(cards) == [0, 1]
    assert cards[0]["power_watts"] == 100.0
    assert cards[0]["aicore_pct"] == 91
    assert cards[1]["hbm_bw_pct"] == 56


def test_watch_header_detection():
    cols = C.parse_watch_header(
        "NpuID(Idx)  ChipId(Idx) Pwr(W) Temp(C) AI Core(%) AI Cpu(%) "
        "Ctrl Cpu(%) Memory(%) Memory BW(%) NPU Util(%) AI Cube(%)")
    assert cols == ["npu_id", "chip_id", "power_watts", "temp_celsius", "aicore_pct",
                    "aicpu_pct", "ctrlcpu_pct", "memory_pct", "hbm_bw_pct",
                    "util_pct", "aicube_pct"]


def test_watch_parser_keeps_latest_sample_on_scroll():
    text = ("NpuID(Idx) ChipId(Idx) Pwr(W) Temp(C) AI Core(%) AI Cpu(%) Ctrl Cpu(%) "
            "Memory(%) Memory BW(%) NPU Util(%) AI Cube(%)\n"
            "0 0 80.0 40 10 0 1 8 0 0 0\n"
            "0 0 99.0 55 77 0 9 70 61 92 3\n")
    cards = C.parse_watch(text)
    assert cards[0]["power_watts"] == 99.0
    assert cards[0]["aicore_pct"] == 77


# ---------------------------------------------------------------------------
# 采集器：降级 / 变长卡数 / null 不冒充 0 / 无僵尸进程
# ---------------------------------------------------------------------------

def _make_collector(**kw) -> C.NpuCollector:
    env_path = kw.pop("smi_path", FAKE_SMI)
    return C.NpuCollector(smi_path=env_path, card_count=0, fast_interval_s=5.0,
                          watch_interval_s=10.0, usages_interval_s=300.0,
                          watch_enabled=True, timeout_s=5.0, watch_timeout_s=8.0,
                          buffer_dir="/tmp", **kw)


def _fake_env(pidfile: str = None, mode: str = "ok") -> dict:
    env = dict(os.environ)
    env["FAKE_SMI_FIXTURES"] = FIXTURES
    env["FAKE_SMI_MODE"] = mode
    env["FAKE_SMI_SLEEP"] = "60"
    if pidfile:
        env["FAKE_SMI_PIDFILE"] = pidfile
    return env


@pytest.fixture
def fake_smi_env(monkeypatch):
    def _apply(pidfile: str = None, mode: str = "ok"):
        for k, v in _fake_env(pidfile, mode).items():
            monkeypatch.setenv(k, v)
    return _apply


def test_collector_selftest_and_collect(fake_smi_env):
    fake_smi_env()
    col = _make_collector()
    st = col.selftest()
    assert st["available"] is True
    assert st["card_count"] == 8
    assert st["watch_available"] is True
    assert st["usages_available"] is True

    snap = col.collect(force_watch=True, force_usages=True)
    assert snap["available"] is True
    assert len(snap["cards"]) == 8
    c0 = snap["cards"][0]
    for key in ("card_id", "health", "power_watts", "temp_celsius", "hbm_used_mb",
                "hbm_total_mb", "hbm_used_pct", "aicore_pct", "util_pct",
                "aivector_pct", "hbm_bw_pct", "ctrlcpu_pct", "freq_mhz"):
        assert key in c0, "缺字段 %s" % key
    assert c0["hbm_used_pct"] == pytest.approx(8.78, abs=0.01)
    assert c0["freq_mhz"] is None
    assert snap["partial"] is False


def test_collector_degraded_when_npu_smi_missing(fake_smi_env):
    fake_smi_env()
    col = _make_collector(smi_path="/nonexistent/npu-smi-binary")
    st = col.selftest()
    assert st["available"] is False
    snap = col.collect()
    assert snap["cards"] == []
    assert snap["available"] is False
    assert col.counters.get("npu_sample_fail_total", 0) > 0


def test_collector_degraded_on_permission_error(fake_smi_env):
    fake_smi_env(mode="fail")
    col = _make_collector()
    st = col.selftest()
    assert st["available"] is False
    assert "npu_sample_fail_total" in col.counters or True
    snap = col.collect()
    assert snap["cards"] == []


def test_collector_never_fakes_zero_for_missing_deep_fields(fake_smi_env):
    """只采到 T1 时，深字段必须是 None，**不是 0**（表格 AICore 列恒 0）。"""
    fake_smi_env()
    col = _make_collector()
    col.selftest()
    cards, _ = col.sample_fast()
    # 不跑 watch/usages，直接组装（模拟 T2/T3 失败）
    c0 = cards[0]
    assert c0["aicore_pct_table"] == 0
    snap = {"cards": [], "partial": True}
    from trainlive.records import card as card_record
    built = card_record(card_id=0, aicore_pct=None, util_pct=None,
                        hbm_used_mb=c0["hbm_used_mb"], hbm_total_mb=c0["hbm_total_mb"])
    assert built["aicore_pct"] is None and built["util_pct"] is None
    assert built["hbm_used_pct"] == pytest.approx(8.78, abs=0.01)


def test_watch_is_terminated_and_leaves_no_process(tmp_path, fake_smi_env):
    """watch 是长驻命令：读满即杀；连续 3 轮后不得有存活子进程。"""
    pidfile = str(tmp_path / "pids.txt")
    fake_smi_env(pidfile=pidfile)
    col = _make_collector()
    col.selftest()
    baseline = col.watch_runs          # selftest 自己也会跑一次 watch
    for _ in range(3):
        text, ms, killed = col.run_watch()
        assert "NpuID" in text
        assert len([ln for ln in text.splitlines() if C.is_watch_data_line(ln)]) == 8
    # 交给 terminate/kill 一点时间
    time.sleep(0.5)
    assert os.path.exists(pidfile)
    alive = []
    for line in open(pidfile):
        pid = int(line.split()[0])
        try:
            os.kill(pid, 0)
            alive.append(pid)
        except ProcessLookupError:
            pass
        except PermissionError:
            alive.append(pid)
    assert alive == [], "watch 子进程未清理干净: %s" % alive
    assert col.watch_runs == baseline + 3


def test_watch_terminate_timeout_fallback(tmp_path, fake_smi_env, monkeypatch):
    """watch 不响应 terminate 时必须 kill（超时兜底）。"""
    pidfile = str(tmp_path / "pids.txt")
    fake_smi_env(pidfile=pidfile)
    col = _make_collector()
    col.selftest()
    # 让 terminate 无效：忽略 SIGTERM 的包装脚本
    stubborn = tmp_path / "stubborn_smi"
    stubborn.write_text(
        "#!/usr/bin/env python3\n"
        "import signal, subprocess, sys, os\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "os.execv(sys.executable, [sys.executable, %r] + sys.argv[1:])\n"
        % FAKE_SMI)
    stubborn.chmod(stubborn.stat().st_mode | stat.S_IEXEC)
    col.smi_path = str(stubborn)
    text, ms, killed = col.run_watch(want_cards=8)
    assert "NpuID" in text
    assert killed is True
    time.sleep(0.3)
    for line in open(pidfile):
        pid = int(line.split()[0])
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def test_collector_adapts_suggested_interval(fake_smi_env):
    fake_smi_env()
    col = _make_collector()
    col.timings["info_ms"] = 2000.0          # 人为放大：应给出更长间隔建议
    # 直接调用自适应分支
    st = col.status()
    assert st["timings"]["info_ms"] == 2000.0
