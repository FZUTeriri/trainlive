"""运行时配置（全部来自环境变量；读取时求值，便于测试 monkeypatch）。

约定：不把任何 token/密码写入日志；只引用路径与环境变量名。
"""
from __future__ import annotations

import os
from pathlib import Path

DEFAULT_DSN = "postgresql://trainlive:trainlive@127.0.0.1:5432/trainlive"


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _csv(name: str, default: list[str]) -> list[str]:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return list(default)
    return [p for p in (x.strip() for x in raw.split(os.pathsep)) if p]


def dsn() -> str:
    return os.environ.get("TRAINLIVE_DB_DSN", DEFAULT_DSN)


def admin_token() -> str | None:
    """管理员 token（O3/O4/O6 与破坏性归档动作）。未配置返回 None。"""
    raw = os.environ.get("TRAINLIVE_ADMIN_TOKEN")
    return raw if raw else None


def archive_root() -> str:
    return os.environ.get(
        "TRAINLIVE_ARCHIVE_ROOT", "/share/users/liangzhu/trainlive-archive/artifacts"
    )


def archive_allowed_roots() -> list[str]:
    return _csv("TRAINLIVE_ARCHIVE_ROOTS", [archive_root()])


def archive_quota_bytes() -> int:
    """F6：配额 1.0 TB。"""
    return _int("TRAINLIVE_ARCHIVE_QUOTA_BYTES", 1099511627776)


def archive_space_guard_ratio() -> float:
    """F6：入队前预检 free - needed > ratio * total。"""
    return _float("TRAINLIVE_ARCHIVE_SPACE_GUARD", 0.20)


def preview_roots() -> list[str]:
    return _csv(
        "TRAINLIVE_PREVIEW_ROOTS",
        ["/home/finetune_qwen3_6_35B/MindSpeed-MM", "/share/users/liangzhu"],
    )


def hw_retention_days() -> int:
    return _int("TRAINLIVE_HW_RETENTION_DAYS", 90)


def max_batch_bytes() -> int:
    return _int("TRAINLIVE_MAX_BATCH_BYTES", 1048576)


def max_batch_records() -> int:
    return _int("TRAINLIVE_MAX_BATCH_RECORDS", 1000)


def max_blob_bytes() -> int:
    return _int("TRAINLIVE_MAX_BLOB_BYTES", 67108864)


def max_request_bytes() -> int:
    """解压前的 HTTP 体上限（防御性；gzip 炸弹由 middleware 限制）。"""
    return _int("TRAINLIVE_MAX_REQUEST_BYTES", 268435456)


def max_gzip_inflate_bytes() -> int:
    return _int("TRAINLIVE_MAX_INFLATE_BYTES", 134217728)


def stale_after_ms() -> int:
    """running 但超过该时长无心跳 → 读取时报告 stale（docs/02 §7.5：3× heartbeat）。"""
    return _int("TRAINLIVE_STALE_AFTER_MS", 180000)


def pool_min() -> int:
    return _int("TRAINLIVE_POOL_MIN", 1)


def pool_max() -> int:
    # 16 而不是 8：负载演练实测——池上限 8 时 10 并发 Q9 会把池占满并等到 10 s 超时
    # （p50 10,028 ms → 修复嵌套取连接后 11 ms）；16 给一倍余量，4 worker×16=64 < PG 默认 100。
    # 依据见 tests/load/RESULTS.md §5「缺陷 1」。
    return _int("TRAINLIVE_POOL_MAX", 16)


def auto_migrate() -> bool:
    return os.environ.get("TRAINLIVE_AUTO_MIGRATE", "1") not in ("0", "false", "False")


def migrate_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "migrations"


def hint_hw_interval_s() -> int:
    """F3：快层默认 15 s（客户端可用 hint 覆盖）。"""
    return _int("TRAINLIVE_HINT_HW_INTERVAL_S", 15)


def slow_request_ms() -> int:
    """超过该耗时的请求写 WARN 日志（等价于 nginx 的 `rt=`），便于定位"哪个端点慢"。"""
    return _int("TRAINLIVE_SLOW_REQUEST_MS", 1000)


def slow_db_wait_ms() -> int:
    """从连接池取连接等待超过该值就告警（区分"池被占满"与"SQL 本身慢"）。"""
    return _int("TRAINLIVE_SLOW_DB_WAIT_MS", 200)
