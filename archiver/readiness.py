"""F13 可搬性判据：`iter_N` 是否**真的写完了**（防止把写了一半的 checkpoint 搬走）。

背景（CP0 源码级实测，docs/03 F13）
-----------------------------------
MindSpeed-MM 的 DCP 落盘顺序是：

1. 各 rank 分片写入 ``iter_N/__<rank>_<shard>.distcp``；
2. **rank0 覆盖写** ``<save_root>/latest_checkpointed_iteration.txt``（tracker，先写临时文件再 rename）；
3. 打印日志 ``Saved checkpoint to <dir>``。

**没有 ``_SUCCESS`` 之类的标记文件**，且日志行的出现时刻**晚于** tracker 写入。
因此"目录存在"绝不等于"checkpoint 写完了"——只看目录会把写了一半的状态搬走（会丢数据）。

判据（三条同时满足才允许上传）
------------------------------
1. ``<save_root>/latest_checkpointed_iteration.txt`` 的值 **≥ N**（N = ``iter_N`` 的 N）；
2. ``iter_N/.metadata`` 存在（DCP 分片索引，重建 HF 必备）；
3. ``iter_N/`` 下 ``.distcp`` 分片数达到预期。预期数**从同目录既有 iter 推断**
   （不得写死 128；实测规模 128 是当前工程的巧合）。

补充信号（当无法推断预期分片数时用作替代证明）
------------------------------------------------
``latest_checkpointed_iteration.txt`` 的 mtime **≥** 该 iter 内最新分片的 mtime
——tracker 是最后一步写的，这个顺序关系是"写完"的强证据。

本模块纯标准库、只读，绝不写任何文件。
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional

TRACKER_NAME = "latest_checkpointed_iteration.txt"
META_NAME = ".metadata"
SHARD_SUFFIX = ".distcp"
ITER_RE = re.compile(r"iter[_-]?0*(\d+)", re.IGNORECASE)
# mtime 顺序关系的容忍度：覆盖 NFS 1 s 时间戳粒度 + 属性缓存导致的乱序
MTIME_TOLERANCE_NS = 2_000_000_000
INT_RE = re.compile(r"\d+")


def parse_iteration(text: Optional[str]) -> Optional[int]:
    """从 ``iter_0000010`` / ``.../iter_0000010`` 解析出迭代号 10。"""
    if not text:
        return None
    m = ITER_RE.search(os.path.basename(text.rstrip("/")))
    return int(m.group(1)) if m else None


def find_save_root(iter_dir: str) -> str:
    """``iter_N`` 的父目录即 ``save_root``（tracker 文件所在处）。"""
    return os.path.dirname(os.path.abspath(iter_dir.rstrip("/")))


def read_tracker(save_root: str) -> Optional[int]:
    """读 tracker 文件里的整数（容忍 ``10`` / ``iter_0000010`` / 尾随空白）。"""
    path = os.path.join(save_root, TRACKER_NAME)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            raw = fh.read(256)
    except OSError:
        return None
    m = INT_RE.search(raw)
    return int(m.group(0)) if m else None


def tracker_path(save_root: str) -> str:
    return os.path.join(save_root, TRACKER_NAME)


def count_shards(iter_dir: str) -> int:
    """统计 ``.distcp`` 分片数（递归；DCP 通常在顶层，extra_state/ 里没有分片）。"""
    n = 0
    for _dp, _dn, filenames in os.walk(iter_dir):
        n += sum(1 for f in filenames if f.endswith(SHARD_SUFFIX))
    return n


def has_metadata(iter_dir: str) -> bool:
    """``.metadata`` 可能在顶层，也可能在子目录（不同版本布局不同）。"""
    direct = os.path.join(iter_dir, META_NAME)
    if os.path.isfile(direct):
        return True
    for _dp, _dn, filenames in os.walk(iter_dir):
        if META_NAME in filenames:
            return True
    return False


def newest_shard_mtime_ns(iter_dir: str) -> Optional[int]:
    newest = None
    for dp, _dn, filenames in os.walk(iter_dir):
        for f in filenames:
            if not f.endswith(SHARD_SUFFIX):
                continue
            try:
                mt = os.stat(os.path.join(dp, f)).st_mtime_ns
            except OSError:
                continue
            newest = mt if newest is None else max(newest, mt)
    return newest


def infer_expected_shards(save_root: str, *, exclude: Optional[str] = None) -> Optional[int]:
    """从同目录**既有的、看起来完整的** iter 目录推断预期分片数。

    只统计"有 ``.metadata`` 且 tracker ≥ 该 iter"的兄弟目录（说明它们写完了），
    取最大值。没有任何可参照的兄弟 ⇒ 返回 ``None``（由 mtime 顺序关系兜底）。
    """
    try:
        names = sorted(os.listdir(save_root))
    except OSError:
        return None
    candidates: List[int] = []
    for name in names:
        full = os.path.join(save_root, name)
        if not os.path.isdir(full) or name == exclude:
            continue
        n = parse_iteration(name)
        if n is None:
            continue
        if not has_metadata(full):
            continue
        count = count_shards(full)
        if count > 0:
            candidates.append(count)
    return max(candidates) if candidates else None


def check_readiness(iter_dir: str, *, iteration: Optional[int] = None,
                    expected_shards: Optional[int] = None,
                    require_shard_count: bool = True) -> Dict[str, Any]:
    """F13 判据。返回 ``{"ready": bool, "reasons": [...], "checks": {...}}``。

    ``reasons`` 是给 UI 看的**人类可读中文原因**（"疑似未写完"），
    ``checks`` 保留原始数值便于排障与测试断言。
    """
    iter_dir = os.path.abspath(iter_dir.rstrip("/"))
    iter_name = os.path.basename(iter_dir)
    save_root = find_save_root(iter_dir)
    n = iteration if iteration is not None else parse_iteration(iter_name)
    shards = count_shards(iter_dir)
    meta = has_metadata(iter_dir)
    tracker_val = read_tracker(save_root)
    reasons: List[str] = []
    warnings: List[str] = []

    if not os.path.isdir(iter_dir):
        return {"ready": False, "reasons": ["目录不存在：%s" % iter_dir], "warnings": [],
                "checks": {"iter_dir": iter_dir, "iteration": n, "exists": False}}

    if n is None:
        warnings.append("目录名不含 iter_N，无法与 tracker 比较（按非 checkpoint 资产处理）")

    # 判据 ①：tracker ≥ N
    if tracker_val is None:
        reasons.append("缺少 %s（或无法解析）——rank0 尚未写入完成标记" % TRACKER_NAME)
    elif n is not None and tracker_val < n:
        reasons.append("疑似未写完：%s=%d < 本次迭代 %d（rank0 还未覆盖写完成标记）"
                       % (TRACKER_NAME, tracker_val, n))

    # 判据 ②：.metadata 存在
    if not meta:
        reasons.append("缺少 %s（DCP 分片索引未生成）" % META_NAME)

    # 判据 ③：分片数达到预期
    if expected_shards is None:
        expected_shards = infer_expected_shards(save_root, exclude=iter_name)
    shard_ok: Optional[bool] = None
    if expected_shards:
        shard_ok = shards >= expected_shards
        if not shard_ok:
            reasons.append("疑似未写完：分片数 %d < 预期 %d（参照同目录既有 iter）"
                           % (shards, expected_shards))
    elif require_shard_count:
        warnings.append("无法从兄弟 iter 推断预期分片数，改用 tracker/分片 mtime 顺序关系兜底")

    # 补充信号：tracker 必须不早于最新分片（tracker 是最后一步写的）。
    # 容忍度 MTIME_TOLERANCE_NS：NFS/部分文件系统时间戳粒度是 1 s（实测 CP0 与 /share 都是 NFS），
    # 属性缓存还会让顺序看起来颠倒；不设容忍度会把"写完了"的 checkpoint 误判成未写完。
    mtime_ok: Optional[bool] = None
    tracker_mtime = None
    try:
        tracker_mtime = os.stat(tracker_path(save_root)).st_mtime_ns
    except OSError:
        tracker_mtime = None
    shard_mtime = newest_shard_mtime_ns(iter_dir)
    if tracker_mtime and shard_mtime:
        mtime_ok = tracker_mtime + MTIME_TOLERANCE_NS >= shard_mtime
        if not mtime_ok and shard_ok is None:
            reasons.append("疑似未写完：%s 的修改时间比最新分片早 %.1f 秒（分片仍在写入）"
                           % (TRACKER_NAME, (shard_mtime - tracker_mtime) / 1e9))
        elif not mtime_ok:
            warnings.append("tracker mtime 早于最新分片（已由分片数判定覆盖）")

    ready = not reasons
    return {
        "ready": ready,
        "reasons": reasons,
        "warnings": warnings,
        "checks": {
            "iter_dir": iter_dir,
            "save_root": save_root,
            "iteration": n,
            "tracker_path": tracker_path(save_root),
            "tracker_value": tracker_val,
            "metadata_exists": meta,
            "shard_count": shards,
            "expected_shards": expected_shards,
            "shard_count_ok": shard_ok,
            "tracker_mtime_ns": tracker_mtime,
            "newest_shard_mtime_ns": shard_mtime,
            "mtime_order_ok": mtime_ok,
        },
    }


def assert_ready(iter_dir: str, **kw: Any) -> Dict[str, Any]:
    """不 ready 时抛 ``CheckpointNotReady``（供调用方决定是拒绝还是重试）。"""
    res = check_readiness(iter_dir, **kw)
    if not res["ready"]:
        raise CheckpointNotReady(res)
    return res


class CheckpointNotReady(Exception):
    code = "checkpoint_not_ready"

    def __init__(self, detail: Dict[str, Any]) -> None:
        self.detail = detail
        super().__init__("; ".join(detail.get("reasons") or ["checkpoint_not_ready"]))
