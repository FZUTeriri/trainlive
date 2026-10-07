"""MindSpeed-MM 训练日志解析（基线：docs/recon/cp0-mlflow_trace.py 的正则与容错逻辑，F11）。

正则是**逐字**从 CP0 上实际运行的 58 KB 新版 `mlflow_trace.py` 抄来的（METRIC_RE /
RANK_RE / SAVE_RE / VAL_RE / TRAIN_END_RE），只在此基础上增加：
- 失败/ OOM / NaN 的识别（F8 结束判定、docs/02 §2.4 事件枚举）；
- 疑似行未命中的 `parser_miss` 统计（docs/02 §4.6，最多保留 5 条样本）；
- 增量 tail（inode/size 轮转检测，编码 errors="replace"）。

真实日志样例见 docs/recon/cp0-recon.md §3.3，测试 fixture 直接使用原文。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from typing import Any, Callable, Iterator, Optional

from .util import truncate

# ---------------------------------------------------------------------------
# 正则（逐字对齐 CP0 版 mlflow_trace.py）
# ---------------------------------------------------------------------------

METRIC_RE = re.compile(
    r"iteration\s+(?P<step>\d+)\s*/\s*(?P<total>\d+)\s*\|"
    r"\s*consumed samples:\s*(?P<samples>\d+)\s*\|"
    r"\s*elapsed time per iteration \(ms\):\s*(?P<elapsed>[0-9.]+)\s*\|"
    r"\s*learning rate:\s*(?P<lr>[0-9.Ee+-]+)\s*\|"
    r"\s*global batch size:\s*(?P<batch>\d+)\s*\|"
    r"\s*loss:\s*(?P<loss>[0-9.Ee+-]+)\s*\|"
    r"\s*grad norm:\s*(?P<grad>[0-9.Ee+-]+)"
)

RANK_RE = re.compile(r"\[Rank\s+(?P<rank>\d+)\s*\|\s*Local Rank\s+(?P<local>\d+)\]")

SAVE_RE = re.compile(
    r"(?:Saved checkpoint to[^\n]{0,200}?iter[_ ]?(?P<iter1>\d+)"
    r"|Saving checkpoint at iteration[^\d]{0,10}(?P<iter2>\d+))",
    re.IGNORECASE,
)

VAL_RE = re.compile(
    r"validation after iteration\s+(?P<iter>\d+).*?validation loss:\s*(?P<loss>[0-9.Ee+-]+)")

# v1.1 F14：val loss **存在**（被 `val_interval: 0` 关闭），真实格式为独立一行、仅 Rank0：
#   [Rank 0 | Local Rank 0] ... =>  [2026-10-05 12:03:41] ** validation after iteration 100 **
#   | validation steps: 20 | validation loss: 1.234567E-01 |
# 注意 `%.6E` 是**大写 E**；保留上面的旧分支做兼容。
VAL_RE_V11 = re.compile(
    r"\*\*\s*validation after iteration\s+(?P<iter>\d+)\s*\*\*"
    r"[^\n]*?validation steps:\s*(?P<steps>\d+)"
    r"[^\n]*?validation loss:\s*(?P<loss>[0-9.Ee+-]+)")

TRAIN_END_RE = re.compile(r"^\s*EXIT_CODE=", re.MULTILINE)

# --- 下面是本平台新增（CP0 版没有事件模型；格式来自 cp0-recon §3.3 实测）---
TRAIN_FAIL_RE = re.compile(r"\bFAILED\b|ERR99999", re.IGNORECASE)
OOM_RE = re.compile(
    r"NPU out of memory|out of memory|OOM|errno\s*361001|EJ0001|HBM.*not enough",
    re.IGNORECASE)
NAN_LOSS_RE = re.compile(r"loss:\s*(?P<v>nan|inf|-inf)", re.IGNORECASE)
# 收尾/异常行（仅用于识别，不改变指标口径）
EXCEPTION_RE = re.compile(r"Traceback \(most recent call last\)|RuntimeError:|AssertionError:")

# 有 iteration/loss 字样但主正则没命中 → 记 parser_miss（docs/02 §4.6）
MISS_HINT_RE = re.compile(r"iteration", re.IGNORECASE)
MISS_HINT2_RE = re.compile(r"loss|grad norm", re.IGNORECASE)

# 训练指标 key（docs/02 §2.3 冻结口径）
TRAIN_METRIC_KEYS = (
    "train/loss",
    "train/lr",
    "train/grad_norm",
    "train/iteration_time_ms",
    "train/consumed_samples",
    "train/global_batch_size",
)


def parse_metric_line(line: str) -> Optional[dict]:
    """iteration 行 → row（字段名与 CP0 版一致）。"""
    m = METRIC_RE.search(line)
    if not m:
        return None
    g = m.groupdict()
    row = {
        "step": int(g["step"]),
        "total": int(g["total"]),
        "consumed_samples": int(g["samples"]),
        "iteration_time_ms": float(g["elapsed"]),
        "learning_rate": float(g["lr"]),
        "global_batch_size": int(g["batch"]),
        "loss": float(g["loss"]),
        "grad_norm": float(g["grad"]),
    }
    return row


def parse_rank(line: str) -> Optional[int]:
    m = RANK_RE.search(line)
    return int(m.group("rank")) if m else None


def parse_local_rank(line: str) -> Optional[int]:
    m = RANK_RE.search(line)
    return int(m.group("local")) if m else None


def parse_save(line: str) -> Optional[int]:
    m = SAVE_RE.search(line)
    if not m:
        return None
    it = m.group("iter1") or m.group("iter2")
    return int(it) if it is not None else None


def parse_val(line: str) -> Optional[tuple]:
    """validation 行 → (iteration, val_loss)。

    F7/F14：找不到就返回 None —— **绝不发 val/loss**（UI 显示"未启用验证"）。
    优先匹配 v1.1 实测格式（含 validation steps），再回落到兼容分支。
    """
    m = VAL_RE_V11.search(line)
    if m:
        return int(m.group("iter")), float(m.group("loss"))
    m = VAL_RE.search(line)
    if not m:
        return None
    return int(m.group("iter")), float(m.group("loss"))


def parse_val_steps(line: str) -> Optional[int]:
    m = VAL_RE_V11.search(line)
    return int(m.group("steps")) if m else None


def parse_failure(line: str) -> Optional[str]:
    if TRAIN_FAIL_RE.search(line):
        return truncate(line.strip(), 500)
    return None


def is_oom(line: str) -> bool:
    return bool(OOM_RE.search(line))


def parse_nan_loss(line: str) -> Optional[str]:
    m = NAN_LOSS_RE.search(line)
    return m.group("v") if m else None


def metric_values(row: dict) -> dict:
    """row → docs/02 §2.3 的冻结指标键（一条记录承载一个 step 的全部指标）。

    注意：CP0 旧 mlflow 脚本用的 key 是 `train/iteration_time_s`，本平台契约为
    `train/iteration_time_ms`（docs/02 §2.3 表格）。两者单位显式，不混用。
    """
    return {
        "train/loss": row["loss"],
        "train/lr": row["learning_rate"],
        "train/grad_norm": row["grad_norm"],
        "train/iteration_time_ms": row["iteration_time_ms"],
        "train/consumed_samples": row["consumed_samples"],
        "train/global_batch_size": row["global_batch_size"],
    }


# ---------------------------------------------------------------------------
# 有状态解析器
# ---------------------------------------------------------------------------

class LogParser:
    """逐行喂入 → 输出结构化事件列表（纯逻辑，无 IO，方便单测）。

    `feed()` 返回的元素形如：
      {"kind": "metric", "row": {...}, "line_no": n}
      {"kind": "val", "step": i, "loss": x}
      {"kind": "checkpoint", "step": i, "message": line}
      {"kind": "failure"|"oom"|"nan_loss"|"parse_miss"|"step_regression"|"train_end", ...}
    """

    def __init__(self, *, rank_filter: int = 0, duplicate_policy: str = "keep-first",
                 max_miss_samples: int = 5, step_regression_delta: int = 100):
        self.rank_filter = int(rank_filter)
        self.duplicate_policy = duplicate_policy if duplicate_policy in (
            "keep-first", "keep-last") else "keep-first"
        self.max_miss_samples = int(max_miss_samples)
        self.step_regression_delta = int(step_regression_delta)

        self.seen_steps: set = set()
        self.last_step: Optional[int] = None
        self.last_total: Optional[int] = None
        self.seen_saves: set = set()
        self.miss_total = 0
        self.miss_samples: list = []
        self.skipped_rank_lines = 0
        self.duplicate_steps: list = []
        self.failures_seen = 0
        self.line_no = 0

    # ------------------------------------------------------------------
    def feed(self, line: str) -> list:
        self.line_no += 1
        line = line.rstrip("\n")
        out: list = []

        if TRAIN_END_RE.search(line):
            out.append({"kind": "train_end", "line_no": self.line_no})

        rank = parse_rank(line)
        if self.rank_filter >= 0 and rank is not None and rank != self.rank_filter:
            if METRIC_RE.search(line):
                self.skipped_rank_lines += 1
            # 非目标 rank 的行完全忽略（含它的 val/checkpoint 噪声）
            return out

        row = parse_metric_line(line)
        if row is not None:
            step = row["step"]
            if self.last_step is not None and step < self.last_step - self.step_regression_delta:
                out.append({"kind": "step_regression", "step": step,
                            "last_step": self.last_step, "line_no": self.line_no})
            dup = step in self.seen_steps
            if dup:
                self.duplicate_steps.append(step)
                if self.duplicate_policy == "keep-first":
                    return out
            self.seen_steps.add(step)
            self.last_step = step
            self.last_total = row["total"]
            out.append({"kind": "metric", "row": row, "line_no": self.line_no})
            return out   # metric 行同时含 "loss:"，避免被 NaN 分支误判

        nan = parse_nan_loss(line)
        if nan is not None:
            out.append({"kind": "nan_loss", "token": nan, "line_no": self.line_no})

        val = parse_val(line)
        if val is not None:
            out.append({"kind": "val", "step": val[0], "loss": val[1],
                        "steps": parse_val_steps(line),
                        "line_no": self.line_no})

        save = parse_save(line)
        if save is not None and save not in self.seen_saves:
            self.seen_saves.add(save)
            out.append({"kind": "checkpoint", "step": save, "message": line.strip(),
                        "line_no": self.line_no})

        fail = parse_failure(line)
        if fail is not None:
            self.failures_seen += 1
            out.append({"kind": "failure", "excerpt": fail, "line_no": self.line_no})

        if is_oom(line):
            out.append({"kind": "oom", "excerpt": truncate(line.strip(), 500),
                        "line_no": self.line_no})

        if (not out and MISS_HINT_RE.search(line) and MISS_HINT2_RE.search(line)
                and "iteration" in line.lower()):
            self.miss_total += 1
            if len(self.miss_samples) < self.max_miss_samples:
                sample = truncate(line.strip(), 200)
                self.miss_samples.append(sample)
                out.append({"kind": "parse_miss", "sample": sample,
                            "miss_count": self.miss_total, "line_no": self.line_no})
        return out

    def stats(self) -> dict:
        return {
            "parse_miss_total": self.miss_total,
            "skipped_non_rank0_lines": self.skipped_rank_lines,
            "duplicate_steps": len(set(self.duplicate_steps)),
            "last_step": self.last_step,
            "last_total": self.last_total,
            "lines": self.line_no,
            "failures_seen": self.failures_seen,
        }


# ---------------------------------------------------------------------------
# 增量 tail
# ---------------------------------------------------------------------------

class LogTailer:
    """只跟踪新增行的 tail（inode/size 轮转检测；编码 errors="replace"）。

    所有 IO 都由调用方所在线程执行（运行时里是 daemon 线程）。
    """

    def __init__(self, path: str, *, from_start: bool = False,
                 poll_interval_s: float = 1.0, max_partial: int = 4096,
                 logger: Any = None):
        self.path = str(path)
        self.from_start = bool(from_start)
        self.poll_interval_s = max(0.05, float(poll_interval_s))
        self.max_partial = int(max_partial)
        self.logger = logger

        self._fh = None
        self._ino: Optional[int] = None
        self._pos = 0
        self._partial = b""
        self.rotations = 0
        self.lines_read = 0
        self.waiting_for_file = True

    # ------------------------------------------------------------------
    def _open(self, start_at_beginning: bool = False) -> bool:
        try:
            st = os.stat(self.path)
        except OSError:
            return False
        try:
            fh = open(self.path, "rb")
        except OSError:
            return False
        self._fh = fh
        self._ino = st.st_ino
        self.waiting_for_file = False
        if self.from_start or start_at_beginning:
            self._pos = 0
            self.from_start = False       # 只回放一次
        else:
            fh.seek(0, os.SEEK_END)
            self._pos = fh.tell()
        return True

    def poll(self) -> list:
        """读一次新增内容，返回新行列表（没新内容返回 []）。"""
        if self._fh is None:
            if not self._open():
                return []
        assert self._fh is not None
        try:
            st = os.stat(self.path)
        except OSError:
            return []
        if st.st_ino != self._ino or st.st_size < self._pos:
            # 日志轮转/被重建：从头 tail，不重放旧内容
            self.rotations += 1
            try:
                self._fh.close()
            except Exception:
                pass
            self._fh = None
            self._partial = b""
            if self.logger:
                self.logger.warn("日志文件被轮转/重建（inode=%s→%s, size=%s），从头跟踪: %s"
                                 % (self._ino, st.st_ino, st.st_size, self.path))
            if not self._open(start_at_beginning=True):
                return []
            assert self._fh is not None
        try:
            chunk = self._fh.read()
        except Exception:
            return []
        if not chunk:
            return []
        self._pos += len(chunk)
        data = self._partial + chunk
        parts = data.split(b"\n")
        self._partial = parts.pop()          # 最后一段可能不完整
        if len(self._partial) > self.max_partial:
            # 超长行（>4KB）不再等换行，直接当一行处理，避免缓冲无限增长
            parts.append(self._partial)
            self._partial = b""
        lines = [p.decode("utf-8", errors="replace").rstrip("\r") for p in parts]
        self.lines_read += len(lines)
        return lines

    def flush_partial(self) -> list:
        if self._partial:
            line = self._partial.decode("utf-8", errors="replace").rstrip("\r")
            self._partial = b""
            return [line]
        return []

    def follow(self, stop_event: threading.Event,
               on_line: Callable[[str], None]) -> int:
        """循环 tail 直到 stop_event 置位；返回处理行数。异常全部吞掉。"""
        count = 0
        while not stop_event.is_set():
            try:
                lines = self.poll()
            except Exception:
                lines = []
            for line in lines:
                count += 1
                try:
                    on_line(line)
                except Exception:
                    pass
            if not lines:
                stop_event.wait(self.poll_interval_s)
        return count

    def close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except Exception:
                pass
            self._fh = None


# ---------------------------------------------------------------------------
# YAML 白名单键值抽取（不引入 PyYAML）
# ---------------------------------------------------------------------------

# 只抽这些 leaf key（docs/02 §2.2 示例 + cp0-recon §3.3 实测出现过的键）
CONFIG_KEY_WHITELIST = {
    "lr", "learning_rate", "min_lr", "lr_decay_style", "lr_decay_iters",
    "lr_warmup_ratio", "lr_warmup_iters", "weight_decay", "clip_grad",
    "adam_beta1", "adam_beta2", "adam_eps", "init_method_std", "seed",
    "train_iters", "train-iters", "save_interval", "val_interval", "eval_interval",
    "micro_batch_size", "gradient_accumulation_steps", "global_batch_size",
    "cutoff_len", "seq_length", "template", "dataset_dir", "dataset", "val_dataset",
    "save_path", "load", "ckpt_manager", "save_format", "save",
    "no_save_optim", "no_save_rng", "no_load_optim", "no_load_rng",
    "attn_implementation", "optimizer", "fully_shard_parallel_size",
    "ulysses_parallel_size", "expert_parallel_size", "tensor_model_parallel_size",
    "pipeline_model_parallel_size", "use_distributed_optimizer", "num_workers",
    "preprocess_on_fly", "image_max_pixels", "tokenizer_model", "tokenizer_type",
    "recompute", "recompute_granularity", "recompute_method", "recompute_num_layers",
    "npu_deterministic", "distributed_backend", "variable_seq_lengths",
}

_KEY_LINE_RE = re.compile(r"^(?P<indent>[ \t]*)(?P<key>[A-Za-z_][\w.\-]*)\s*:\s*(?P<val>.*)$")


def _parse_scalar(text: str) -> Any:
    s = text.strip()
    if not s:
        return None
    # 去掉行尾注释（只处理 " #" 形式，避免切断带 # 的字符串）
    if " #" in s and not s.startswith(("'", '"')):
        s = s.split(" #", 1)[0].strip()
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(x) for x in inner.split(",")]
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1]
    low = s.lower()
    if low in ("true", "false"):
        return low == "true"
    if low in ("null", "none", "~"):
        return None
    try:
        return int(s, 0) if re.fullmatch(r"[+-]?\d+", s) else float(s)
    except ValueError:
        return s


def extract_config_summary(yaml_text: Optional[str]) -> dict:
    """从 YAML 文本抽取白名单 leaf key 值；**抽不到就返回 {}，绝不猜**。"""
    if not yaml_text:
        return {}
    out: dict = {}
    for raw in yaml_text.splitlines():
        line = raw.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line.lstrip().startswith("- "):     # 列表项不抽
            continue
        m = _KEY_LINE_RE.match(line)
        if not m:
            continue
        key = m.group("key")
        leaf = key.split(".")[-1]
        if leaf not in CONFIG_KEY_WHITELIST:
            continue
        val = _parse_scalar(m.group("val"))
        if val is None or val == "":
            continue
        if leaf in out and leaf not in ("dataset", "dataset_dir", "val_dataset"):
            continue
        out[leaf] = val
    return out


def config_fingerprint(yaml_text: Optional[str]) -> Optional[str]:
    if yaml_text is None:
        return None
    return hashlib.sha256(yaml_text.encode("utf-8", errors="replace")).hexdigest()


def sha256_file(path: str, chunk: int = 1 << 20, limit: Optional[int] = None) -> Optional[str]:
    try:
        h = hashlib.sha256()
        total = 0
        with open(path, "rb") as fh:
            while True:
                b = fh.read(chunk)
                if not b:
                    break
                h.update(b)
                total += len(b)
                if limit is not None and total >= limit:
                    break
        return h.hexdigest()
    except Exception:
        return None


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def json_dumps_strict(obj: Any) -> bytes:
    """严格 JSON（禁止 NaN/Infinity：那不是合法 JSON）。"""
    return json.dumps(obj, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


def iter_file_lines(path: str, limit: int = 100) -> Iterator[str]:
    """只读前 N 行（数据集 schema 推断用，绝不整文件扫）。"""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                if i >= limit:
                    break
                yield line.rstrip("\n")
    except Exception:
        return


def wait_for_file(path: str, timeout_s: float = 30.0, interval_s: float = 0.2) -> bool:
    deadline = time.time() + max(0.0, timeout_s)
    while time.time() < deadline:
        if os.path.exists(path):
            return True
        time.sleep(interval_s)
    return os.path.exists(path)
