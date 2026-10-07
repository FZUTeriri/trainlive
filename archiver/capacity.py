"""F6 容量闸门与水位（配额 1.0 TB，预留比例 20%）。

规则（docs/03 F6，与 server/app/db/settings.py 使用同一组环境变量名）
-------------------------------------------------------------------
入队前预检：``target_free_bytes - needed_bytes > guard_ratio × target_total``
不足 ⇒ ``409 insufficient_space``（本模块抛 :class:`InsufficientSpace`，由 API 层翻译）。

另外叠加**配额**：``archive_quota_bytes`` 默认 1.0 TB。
生效上限 = ``min(文件系统 total, 配额)``，水位按生效上限计算。

环境变量
--------
``TRAINLIVE_ARCHIVE_QUOTA_BYTES``  默认 1099511627776 (1.0 TB)
``TRAINLIVE_ARCHIVE_SPACE_GUARD``  默认 0.20
"""

from __future__ import annotations

import os
import time
from typing import Any, Dict, Optional

from .common import now_ms

DEFAULT_QUOTA_BYTES = 1099511627776  # 1.0 TB（F6）
DEFAULT_GUARD_RATIO = 0.20


def quota_bytes(env: Optional[Dict[str, str]] = None) -> int:
    raw = (env or os.environ).get("TRAINLIVE_ARCHIVE_QUOTA_BYTES")
    try:
        return int(raw) if raw else DEFAULT_QUOTA_BYTES
    except ValueError:
        return DEFAULT_QUOTA_BYTES


def guard_ratio(env: Optional[Dict[str, str]] = None) -> float:
    raw = (env or os.environ).get("TRAINLIVE_ARCHIVE_SPACE_GUARD")
    try:
        return float(raw) if raw else DEFAULT_GUARD_RATIO
    except ValueError:
        return DEFAULT_GUARD_RATIO


class InsufficientSpace(Exception):
    """容量/配额不足 —— 对应 ``409 insufficient_space``。"""

    code = "insufficient_space"
    http_status = 409

    def __init__(self, detail: Dict[str, Any]) -> None:
        self.detail = detail
        super().__init__(detail.get("reason", "insufficient_space"))


def _statvfs(path: str) -> Dict[str, int]:
    """``os.statvfs`` 包装：不存在时向上找最近的已存在祖先（目标目录可能尚未创建）。"""
    probe = os.path.abspath(path)
    while not os.path.exists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    st = os.statvfs(probe)
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    used = total - st.f_bfree * st.f_frsize
    return {"total_bytes": int(total), "free_bytes": int(free), "used_bytes": int(used),
            "probe_path": probe}


def watermark(target_root: str, *, quota: Optional[int] = None,
              used_bytes: Optional[int] = None) -> Dict[str, Any]:
    """归档水位（给 UI 顶栏）。

    ``used_bytes`` 由调用方给出「本平台已占字节」（服务端统计），缺省用文件系统已用量。
    """
    q = quota if quota is not None else quota_bytes()
    fs = _statvfs(target_root)
    effective_total = min(fs["total_bytes"], q)
    used = fs["used_bytes"] if used_bytes is None else int(used_bytes)
    pct = (used / effective_total) if effective_total else 0.0
    return {
        "target_root": os.path.abspath(target_root),
        "probe_path": fs["probe_path"],
        "fs_total_bytes": fs["total_bytes"],
        "fs_free_bytes": fs["free_bytes"],
        "quota_bytes": q,
        "effective_total_bytes": effective_total,
        "used_bytes": used,
        "used_pct": round(pct, 6),
        "guard_ratio": guard_ratio(),
        "reserve_bytes": int(effective_total * guard_ratio()),
        "checked_at_ms": now_ms(),
    }


def precheck(target_root: str, needed_bytes: int, *, quota: Optional[int] = None,
             ratio: Optional[float] = None, used_bytes: Optional[int] = None,
             fs_free_bytes: Optional[int] = None,
             fs_total_bytes: Optional[int] = None) -> Dict[str, Any]:
    """入队前容量预检。返回 precheck 字典；不足则抛 :class:`InsufficientSpace`。

    ``fs_free_bytes`` / ``fs_total_bytes`` 可注入（测试用），缺省走 ``os.statvfs``。
    判定（与 docs/03 F6 一致）::

        ok = (free - needed) > ratio × min(total, quota)
             且 used + needed ≤ quota
    """
    q = quota if quota is not None else quota_bytes()
    r = ratio if ratio is not None else guard_ratio()
    if fs_free_bytes is None or fs_total_bytes is None:
        fs = _statvfs(target_root)
        fs_free_bytes = fs["free_bytes"] if fs_free_bytes is None else fs_free_bytes
        fs_total_bytes = fs["total_bytes"] if fs_total_bytes is None else fs_total_bytes
    needed = max(0, int(needed_bytes))
    effective_total = min(int(fs_total_bytes), q)
    reserve = int(effective_total * r)
    free_after = int(fs_free_bytes) - needed
    used = int(used_bytes) if used_bytes is not None else max(0, int(fs_total_bytes) - int(fs_free_bytes))

    ok_space = free_after > reserve
    ok_quota = (used + needed) <= q
    detail = {
        "target_root": os.path.abspath(target_root),
        "target_total_bytes": int(fs_total_bytes),
        "target_free_bytes": int(fs_free_bytes),
        "quota_bytes": q,
        "effective_total_bytes": effective_total,
        "guard_ratio": r,
        "reserve_bytes": reserve,
        "needed_bytes": needed,
        "free_after_bytes": free_after,
        "used_bytes": used,
        "ok": bool(ok_space and ok_quota),
        "checked_at_ms": now_ms(),
    }
    if not detail["ok"]:
        if not ok_quota:
            detail["reason"] = "quota_exceeded"
            detail["suggestion"] = (
                "归档配额 %.2f TB 已用 %.2f TB，本次需 %.2f TB；请清理旧归档或提高配额"
                % (q / 2 ** 40, used / 2 ** 40, needed / 2 ** 40)
            )
        else:
            detail["reason"] = "insufficient_space"
            detail["suggestion"] = (
                "目标 %s 剩余 %.2f TB，扣除本次 %.2f TB 后低于 %.0f%% 保留线（%.2f TB）；"
                "请先清理或改用其它 target_root"
                % (detail["target_root"], fs_free_bytes / 2 ** 40, needed / 2 ** 40,
                   r * 100, reserve / 2 ** 40)
            )
        raise InsufficientSpace(detail)
    return detail
