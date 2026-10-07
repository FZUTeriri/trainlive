"""日志解析：用 recon 里的**真实日志样例**做 fixture（F11 基线对齐）。"""

from __future__ import annotations

import os

import pytest

from conftest import fixture_lines, fixture_path, read_fixture
from trainlive import parser as P


# ---------------------------------------------------------------------------
# 真实 iteration 行（cp0-recon §3.3 原文）
# ---------------------------------------------------------------------------

def test_parse_real_iteration_line_fields():
    lines = fixture_lines("train_log_ok.log")
    iters = [ln for ln in lines if P.METRIC_RE.search(ln)]
    assert len(iters) == 4                       # 1,2,3,30
    row = P.parse_metric_line(iters[0])
    assert row == {
        "step": 1, "total": 30, "consumed_samples": 8,
        "iteration_time_ms": 55721.0, "learning_rate": 0.0,
        "global_batch_size": 8, "loss": 1.141715, "grad_norm": 71.416,
    }
    row30 = P.parse_metric_line(iters[-1])
    assert row30["step"] == 30 and row30["total"] == 30
    assert row30["loss"] == pytest.approx(1.637468e-02)
    assert row30["learning_rate"] == pytest.approx(3.380821e-08)
    assert row30["grad_norm"] == pytest.approx(3.324)


def test_metric_values_use_frozen_keys():
    """docs/02 §2.3 冻结键名（不是 CP0 旧脚本的 iteration_time_s）。"""
    row = P.parse_metric_line(fixture_lines("train_log_ok.log")[2])
    values = P.metric_values(row)
    assert set(values) == set(P.TRAIN_METRIC_KEYS)
    assert values["train/iteration_time_ms"] == 55721.0
    assert "train/iteration_time_s" not in values


def test_rank_filter_only_rank0():
    """F16：iteration 行 30/30 全来自 Rank0；非 rank0 行必须被忽略。"""
    log = read_fixture("train_log_ok.log")
    lp = P.LogParser(rank_filter=0)
    items = []
    for line in log.splitlines():
        items.extend(lp.feed(line))
    metrics = [i for i in items if i["kind"] == "metric"]
    assert [m["row"]["step"] for m in metrics] == [1, 2, 3, 30]
    assert lp.skipped_rank_lines == 0            # rank1 行不含 metric


def test_val_line_real_format_v11():
    """F14：真实格式 `** validation after iteration N ** | validation steps: S | validation loss: X |`。"""
    log = read_fixture("train_log_ok.log")
    lp = P.LogParser()
    vals = []
    for line in log.splitlines():
        vals.extend([i for i in lp.feed(line) if i["kind"] == "val"])
    assert len(vals) == 1
    assert vals[0]["step"] == 2
    assert vals[0]["loss"] == pytest.approx(1.234567e-01)
    assert vals[0]["steps"] == 20


def test_no_val_line_means_no_val_metric():
    """F7：无 val 行时**不得**产生任何 val 记录。"""
    log = read_fixture("train_log_no_val.log")
    lp = P.LogParser()
    items = []
    for line in log.splitlines():
        items.extend(lp.feed(line))
    assert [i for i in items if i["kind"] == "val"] == []


def test_legacy_val_format_still_parsed():
    """兼容旧分支：`validation after iteration N ... validation loss: X`。"""
    line = ("[Rank 0 | Local Rank 0] 2026-10-05 03:26:00 INFO [x] => "
            "validation after iteration 7 ... validation loss: 2.5E-02")
    assert P.parse_val(line) == (7, 0.025)


def test_checkpoint_line_parsed():
    lines = fixture_lines("train_log_ok.log")
    saves = [P.parse_save(ln) for ln in lines]
    saves = [s for s in saves if s is not None]
    assert saves == [30]


def test_checkpoint_saving_variant():
    assert P.parse_save("Saving checkpoint at iteration 42 ...") == 42
    assert P.parse_save("[Rank 0] Saved checkpoint to /x/save_path/iter_0000100") == 100


def test_train_end_and_failure_markers():
    log = read_fixture("train_log_failed.log")
    lp = P.LogParser(rank_filter=-1)
    items = []
    for line in log.splitlines():
        items.extend(lp.feed(line))
    kinds = [i["kind"] for i in items]
    assert "failure" in kinds
    assert "oom" in kinds
    # 成功日志没有哨兵；失败日志也不该凭空产生 train_end
    assert "train_end" not in kinds


def test_exit_code_marker_detected():
    assert P.TRAIN_END_RE.search("EXIT_CODE=0")


def test_duplicate_step_keep_first():
    line = fixture_lines("train_log_ok.log")[2]
    lp = P.LogParser()
    first = lp.feed(line)
    second = lp.feed(line)
    assert [i["kind"] for i in first] == ["metric"]
    assert second == []
    assert lp.duplicate_steps == [1]


def test_duplicate_step_keep_last():
    line = fixture_lines("train_log_ok.log")[2]
    lp = P.LogParser(duplicate_policy="keep-last")
    lp.feed(line)
    assert [i["kind"] for i in lp.feed(line)] == ["metric"]


def test_step_regression_detected():
    lp = P.LogParser()
    lp.feed("[Rank 0 | Local Rank 0] iteration  500/ 1000 | consumed samples: 1 | "
            "elapsed time per iteration (ms): 1.0 | learning rate: 1E-05 | "
            "global batch size: 1 | loss: 1.0 | grad norm: 1.0 |")
    items = lp.feed("[Rank 0 | Local Rank 0] iteration  100/ 1000 | consumed samples: 2 | "
                    "elapsed time per iteration (ms): 1.0 | learning rate: 1E-05 | "
                    "global batch size: 1 | loss: 1.0 | grad norm: 1.0 |")
    assert any(i["kind"] == "step_regression" for i in items)


def test_parser_miss_counted_with_sample():
    lp = P.LogParser()
    line = "[Rank 0 | Local Rank 0] iteration 7/30 some new format loss: 1.0"
    items = lp.feed(line)
    assert items and items[0]["kind"] == "parse_miss"
    assert lp.miss_total == 1
    assert len(lp.miss_samples) == 1
    # 最多保留 5 条样本，之后只计数（防日志洪水）
    for _ in range(20):
        lp.feed(line)
    assert lp.miss_total == 21
    assert len(lp.miss_samples) == 5


def test_malformed_line_no_crash():
    lp = P.LogParser()
    for line in ("", "   ", "\x00\xff garbage", "iteration", "loss:",
                 "[Rank 0] iteration NaN/NaN | loss: abc"):
        lp.feed(line)          # 不应抛异常


def test_nan_loss_detected():
    lp = P.LogParser()
    items = lp.feed("[Rank 0 | Local Rank 0] loss: nan | grad norm: 0.0")
    assert any(i["kind"] == "nan_loss" for i in items)


# ---------------------------------------------------------------------------
# 配置白名单抽取（F14：UI 靠 val_interval 判断是否启用验证）
# ---------------------------------------------------------------------------

def test_config_summary_whitelist_real_yaml():
    text = read_fixture("qwen3_6_35B_verify_config.yaml")
    summary = P.extract_config_summary(text)
    for key in ("val_interval", "train_iters", "global_batch_size", "lr", "min_lr",
                "lr_decay_style", "weight_decay", "seq_length"):
        assert key in summary, "白名单缺 %s（F14 要求必须有）" % key
    assert summary["val_interval"] == 0
    assert summary["train_iters"] == 30
    assert summary["global_batch_size"] == 8
    assert summary["save_interval"] == 10
    assert summary["save_format"] == "dcp"
    assert summary["no_save_optim"] is True
    assert summary["fully_shard_parallel_size"] == "auto"


def test_config_summary_ignores_comments_and_unknown_keys():
    text = read_fixture("qwen3_6_35B_verify_config.yaml")
    summary = P.extract_config_summary(text)
    assert summary.get("train_iters") != 99999          # 注释里的假键不得生效
    assert "training" not in summary                    # 块名不在白名单
    assert "val_dataset_param" not in summary           # 块名不在白名单
    assert P.extract_config_summary("") == {}
    assert P.extract_config_summary(None) == {}


def test_config_fingerprint_stable():
    a = P.config_fingerprint("x: 1\n")
    b = P.config_fingerprint("x: 1\n")
    c = P.config_fingerprint("x: 2\n")
    assert a == b and a != c and len(a) == 64


def test_json_dumps_strict_rejects_nan():
    import math
    with pytest.raises(ValueError):
        P.json_dumps_strict({"v": math.nan})
    assert P.json_dumps_strict({"v": 1.5}) == b'{"v":1.5}'


# ---------------------------------------------------------------------------
# 增量 tail（轮转 / 编码 / 部分行）
# ---------------------------------------------------------------------------

def test_tailer_reads_new_lines_and_handles_rotation(tmp_path):
    p = tmp_path / "train.log"
    p.write_text("old line\n", encoding="utf-8")
    tailer = P.LogTailer(str(p), poll_interval_s=0.01)
    assert tailer.poll() == []                     # 默认从末尾开始
    with open(p, "a", encoding="utf-8") as fh:
        fh.write("new line 1\nnew line 2\n")
    assert tailer.poll() == ["new line 1", "new line 2"]
    # 轮转：重建文件
    p.write_text("after-rotation\n", encoding="utf-8")
    os.utime(str(p))
    assert tailer.poll() == ["after-rotation"]
    assert tailer.rotations == 1
    tailer.close()


def test_tailer_from_start_replays_history(tmp_path):
    p = tmp_path / "train.log"
    p.write_text("l1\nl2\n", encoding="utf-8")
    tailer = P.LogTailer(str(p), from_start=True)
    assert tailer.poll() == ["l1", "l2"]
    assert tailer.poll() == []
    tailer.close()


def test_tailer_handles_non_utf8_and_partial_line(tmp_path):
    p = tmp_path / "train.log"
    p.write_bytes(b"good\n\xff\xfe bad bytes\npartial")
    tailer = P.LogTailer(str(p), from_start=True)
    lines = tailer.poll()
    assert lines[0] == "good"
    assert len(lines) == 2                          # 坏字节行不崩
    assert tailer.flush_partial() == ["partial"]
    tailer.close()
