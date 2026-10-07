"""通用工具：时间戳三元组、ID 生成、日志、安全读取。

设计约束（docs/03 F9）：
- 所有时间戳必须同时给「带时区的 ISO 字符串」与 `*_unix_ms`；
- `mono_ns` 只用于同进程内排序/间隔计算，不参与跨机比较。

本模块**不导入任何第三方包**，且导入期不产生 IO。
"""

from __future__ import annotations

import datetime as _dt
import os
import sys
import threading
import time
import uuid
from typing import Any, Optional, Tuple

# ---------------------------------------------------------------------------
# 时间
# ---------------------------------------------------------------------------

UTC = _dt.timezone.utc


def local_tz() -> _dt.tzinfo:
    """返回本机时区（CP0 容器是 UTC，cpu75 是 +08:00）。"""
    return _dt.datetime.now().astimezone().tzinfo or UTC


def unix_ms_now() -> int:
    return int(time.time() * 1000.0)


def iso_from_unix_ms(ms: int) -> str:
    """UTC 毫秒 → 带时区偏移的 ISO-8601 字符串（毫秒精度）。"""
    dt = _dt.datetime.fromtimestamp(ms / 1000.0, tz=UTC).astimezone(local_tz())
    return iso_from_dt(dt)


def iso_from_dt(dt: _dt.datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    # isoformat() 给 +00:00 / +08:00，符合 docs/02 §2.0 的「带时区偏移」要求
    return dt.isoformat(timespec="milliseconds")


def ts_triplet(ms: Optional[int] = None) -> Tuple[str, int, int]:
    """(ts ISO, ts_unix_ms, mono_ns) —— 记录里到处要用的三元组。"""
    if ms is None:
        ms = unix_ms_now()
    return iso_from_unix_ms(ms), int(ms), time.monotonic_ns()


def now_iso() -> str:
    return iso_from_dt(_dt.datetime.now().astimezone())


# ---------------------------------------------------------------------------
# ID
# ---------------------------------------------------------------------------


def new_id() -> str:
    """小写 UUID4 字符串（docs/02 §2.0：ID 一律小写 uuid4）。"""
    return str(uuid.uuid4())


def new_session_id() -> str:
    """会话 ID：可读前缀 + 随机尾巴，便于日志里肉眼定位。"""
    stamp = _dt.datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    return "s-%s-%s" % (stamp, uuid.uuid4().hex[:4])


# ---------------------------------------------------------------------------
# 日志（绝不写 stdout：避免污染 tee 出来的训练日志，docs/02 §4.5-10）
# ---------------------------------------------------------------------------

_LEVELS = {"debug": 10, "info": 20, "warn": 30, "warning": 30, "error": 40}


class Logger:
    """极简线程安全日志器。

    - 默认写 stderr；`enable_stdout()` 仅供 `doctor` 等交互式子命令使用；
    - `file_path` 给定时同时追加写文件（sidecar 自己一份日志）；
    - 任何写失败都吞掉：日志不能成为新的故障点。
    """

    def __init__(self, name: str = "trainlive", level: str = "info",
                 file_path: Optional[str] = None, to_stdout: bool = False):
        self.name = name
        self.level = _LEVELS.get(str(level).lower(), 20)
        self.file_path = file_path
        self.to_stdout = to_stdout
        self._lock = threading.Lock()
        self._fh = None
        self.write_failures = 0
        if file_path:
            self._open_file(file_path)

    def _open_file(self, path: str) -> None:
        try:
            d = os.path.dirname(os.path.abspath(path))
            if d and not os.path.isdir(d):
                os.makedirs(d, exist_ok=True)
            self._fh = open(path, "a", encoding="utf-8", errors="replace")
        except Exception:
            self._fh = None

    def _emit(self, level: str, msg: str) -> None:
        if _LEVELS.get(level, 20) < self.level:
            return
        line = "%s [%s] %s %s\n" % (
            _dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S,%f")[:-3],
            self.name, level.upper(), msg)
        with self._lock:
            try:
                stream = sys.stdout if self.to_stdout else sys.stderr
                stream.write(line)
                stream.flush()
            except Exception:
                pass
            if self._fh is not None:
                try:
                    self._fh.write(line)
                    self._fh.flush()
                except Exception:
                    self.write_failures += 1
                    try:
                        self._fh.close()
                    except Exception:
                        pass
                    self._fh = None

    def debug(self, msg: str) -> None:
        self._emit("debug", msg)

    def info(self, msg: str) -> None:
        self._emit("info", msg)

    def warn(self, msg: str) -> None:
        self._emit("warn", msg)

    warning = warn

    def error(self, msg: str) -> None:
        self._emit("error", msg)

    def close(self) -> None:
        with self._lock:
            if self._fh is not None:
                try:
                    self._fh.close()
                except Exception:
                    pass
                self._fh = None


# 全局默认日志器（sidecar 会替换成带文件的实例）
LOGGER = Logger("trainlive")


def set_default_logger(logger: Logger) -> None:
    global LOGGER
    LOGGER = logger


def get_logger() -> Logger:
    return LOGGER


# ---------------------------------------------------------------------------
# 安全读取 / 脱敏
# ---------------------------------------------------------------------------

# 键名或值命中即脱敏（docs/02 §2.2 env_redacted 规则）
REDACT_HINT = ("pass", "secret", "token", "key", "cred", "auth")


def is_secret_key(name: str) -> bool:
    low = str(name).lower()
    return any(h in low for h in REDACT_HINT)


def redact_env(env: Optional[dict] = None, allow: Optional[list] = None) -> dict:
    """环境变量白名单 + 脱敏：只保留允许的键，命中敏感词的键丢弃。"""
    env = dict(os.environ if env is None else env)
    allow = allow or []
    out: dict = {}
    for k in allow:
        if k not in env:
            continue
        if is_secret_key(k):
            out[k] = "[redacted]"
            continue
        v = env[k]
        if is_secret_key(v):
            out[k] = "[redacted]"
        else:
            out[k] = v
    return out


def read_text(path: str, limit: int = 1 << 20, errors: str = "replace") -> Optional[str]:
    """读文本文件；不存在/无权限/任何异常一律返回 None（绝不抛）。"""
    try:
        with open(path, "r", encoding="utf-8", errors=errors) as fh:
            return fh.read(limit)
    except Exception:
        return None


def read_first_line(path: str) -> Optional[str]:
    txt = read_text(path, limit=4096)
    if txt is None:
        return None
    for line in txt.splitlines():
        line = line.strip()
        if line:
            return line
    return None


def safe_float(value: Any) -> Optional[float]:
    """转 float；不可转/非有限值返回 None（严禁用 0 冒充「采不到」）。"""
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return f


def safe_int(value: Any) -> Optional[int]:
    f = safe_float(value)
    if f is None:
        return None
    try:
        return int(f)
    except (TypeError, ValueError):
        return None


def truncate(text: str, limit: int = 200) -> str:
    if text is None:
        return ""
    text = str(text)
    return text if len(text) <= limit else text[:limit] + "…"
