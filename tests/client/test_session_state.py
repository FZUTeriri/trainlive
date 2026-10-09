"""session.json 的 client_run_id 复用规则（真机 bug 回归）。

背景（2026-10-09 真机踩到）：
    客户端**无条件**复用 `buffer/state/session.json` 里的 `client_run_id`，
    于是第二天的新训练挂到了 1.5 天前那次训练的 run 上（`created=False`），
    新指标会被写进旧 run。

正确规则：
    ① 同一份训练日志 + 上次未正常收尾 → 复用（断网重放落到同一 run）；
    ② 换了训练日志 → 新建 run；
    ③ 上次干净收尾（finished=True）→ 新建 run；
    ④ 状态文件里没有 log_path（旧版本写的）→ 不复用（安全默认）；
    ⑤ 显式指定 client_run_id 时一切以显式值为准。
"""

import json
import os

from trainlive.config import Config
from trainlive.runtime import Runtime
from trainlive.util import Logger


def _rt(cfg):
    return Runtime(cfg, role="sidecar", logger=Logger("test", "error"))


def _write_state(cfg, **fields):
    d = os.path.join(cfg.buffer_dir, "state")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "session.json"), "w", encoding="utf-8") as fh:
        json.dump(fields, fh)


# ---------------------------------------------------------------------------
# ① 同一日志 + 未收尾 → 复用
# ---------------------------------------------------------------------------

def test_reuse_when_same_log_and_unfinished(tmp_cfg):
    cfg = tmp_cfg(log_path="/logs/train_same.log")
    _write_state(cfg, run_id="r-old", client_run_id="old-cp0",
                 log_path="/logs/train_same.log", finished=False)
    rt = _rt(cfg)
    assert rt.client_run_id == "old-cp0"


# ---------------------------------------------------------------------------
# ② 换了训练日志 → 新建（真机 bug 的直接回归）
# ---------------------------------------------------------------------------

def test_new_run_when_log_path_changed(tmp_cfg):
    cfg = tmp_cfg(log_path="/logs/train_20261009_074759.log")
    _write_state(cfg, run_id="r-old", client_run_id="old-cp0",
                 log_path="/logs/train_20261007_173241.log", finished=False)
    rt = _rt(cfg)
    assert rt.client_run_id != "old-cp0", "换了训练日志却复用了旧 run（真机 bug 复发）"
    assert "test-run" in rt.client_run_id          # 由当前 run_name 推导


# ---------------------------------------------------------------------------
# ③ 上次干净收尾 → 新建
# ---------------------------------------------------------------------------

def test_new_run_when_previous_finished(tmp_cfg):
    cfg = tmp_cfg(log_path="/logs/train_same.log")
    _write_state(cfg, run_id="r-old", client_run_id="old-cp0",
                 log_path="/logs/train_same.log", finished=True)
    rt = _rt(cfg)
    assert rt.client_run_id != "old-cp0"


# ---------------------------------------------------------------------------
# ④ 旧版状态文件（没有 log_path）→ 不复用
# ---------------------------------------------------------------------------

def test_no_reuse_when_state_lacks_log_path(tmp_cfg):
    cfg = tmp_cfg(log_path="/logs/train_x.log")
    _write_state(cfg, run_id="r-old", client_run_id="old-cp0", finished=False)
    rt = _rt(cfg)
    assert rt.client_run_id != "old-cp0"


# ---------------------------------------------------------------------------
# ⑤ 显式 client_run_id 优先
# ---------------------------------------------------------------------------

def test_explicit_client_run_id_wins(tmp_cfg):
    cfg = tmp_cfg(log_path="/logs/train_same.log", client_run_id="manual-run")
    _write_state(cfg, run_id="r-old", client_run_id="old-cp0",
                 log_path="/logs/train_same.log", finished=False)
    rt = _rt(cfg)
    assert rt.client_run_id == "manual-run"


# ---------------------------------------------------------------------------
# ⑥ 收尾后写回的状态必须带 finished=True + log_path（供下次判断）
# ---------------------------------------------------------------------------

def test_finish_marks_state_finished(tmp_cfg, tmp_path):
    log = tmp_path / "train.log"
    log.write_text("", encoding="utf-8")
    cfg = tmp_cfg(log_path=str(log))
    rt = _rt(cfg)
    rt.start()
    rt.finish(status="finished", exit_code=0)
    state = json.load(open(os.path.join(cfg.buffer_dir, "state", "session.json"),
                          encoding="utf-8"))
    assert state["finished"] is True
    assert state["log_path"] == str(log)
    assert state["client_run_id"] == rt.client_run_id
