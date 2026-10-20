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


def hidden_projects() -> list[str]:
    """内部哨兵 project：不作为"训练 run"展示（见 collector_pull.NODE_LEVEL_PROJECT）。

    这类伪 run 是"节点级硬件采集"的宿主（`hw_samples.run_id` 有 FK → runs），
    既不是训练、也没有训练语义，混进 run 列表/统计会让页面出现"不存在的任务"。
    显式按 project 过滤请求时仍可查到它们（排查用）。
    """
    return _csv("TRAINLIVE_HIDDEN_PROJECTS", ["__node_monitor__"])


def run_abandon_ms() -> int:
    """running 但断心跳超过该时长 ⇒ 服务端收尾为 aborted（默认 6 h）。

    为什么需要：docs/02 §7.5 规定 3×heartbeat（90 s）只在**读取时**标 stale，不置终态，
    恢复后自动回到 running —— 这依赖客户端还能回来。但客户端被 `kill -9`、机器长期断电，
    或验收脚本用裸 HTTP 造了 run 却没发 `run.finish` 时，既没有心跳也没有终态，
    run 会**永远**停在 running（实测最长 9.4 天）→ 主页永久显示"正在运行/疑似失联"的幽灵任务。

    阈值给得足够宽（6 h ≫ 断网 1 h 的恢复窗口，docs/02 §7.5），且迟到的 `run.finish`
    仍会覆盖状态（finish_run 无条件写 status），所以正常训练不受影响。
    """
    return _int("TRAINLIVE_RUN_ABANDON_MS", 6 * 3600_000)


def job_abandon_ms() -> int:
    """归档作业排队/租约过期超过该时长 ⇒ 服务端置 failed（默认 6 h）。

    作业状态机（docs/02 §7.3）只有"租约过期重新可领"，**没有**队列存活期：
    目标节点永远不来领取（节点已下线/是测试节点）时，作业会永远停在 queued
    → 页面显示"正在排队"的幽灵任务。
    """
    return _int("TRAINLIVE_JOB_ABANDON_MS", 6 * 3600_000)


def sweep_interval_s() -> int:
    """服务端收尾巡检（reaper）间隔秒；0 = 关闭（默认 60 s）。"""
    return _int("TRAINLIVE_SWEEP_INTERVAL_S", 60)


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
