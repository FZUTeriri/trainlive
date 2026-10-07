"""资产（checkpoint / 日志 / 配置）登记与清单（docs/02 §2.7 + 契约 F13）。

**F13 是正确性关键**：MindSpeed-MM 的 DCP 落盘顺序是
「建目录 → extra_state → `.metadata` + 128 个 `__{rank}_{shard}.distcp` →
rank0 覆盖写 `<save_root>/latest_checkpointed_iteration.txt` → 打印日志行」，
**没有 `_SUCCESS` 之类的标记文件**，只判断"目录存在"会搬到写了一半的 checkpoint。

因此归档/登记前必须用 `checkpoint_ready()`：tracker 值 ≥ N 且 `.metadata` 与分片齐全。
"""

from __future__ import annotations

import hashlib
import os
import re
import time
from typing import Any, Optional

STEP_DIR_RE = re.compile(r"iter[_ ]?(\d+)")
TRACKER_NAME = "latest_checkpointed_iteration.txt"
DEFAULT_EXPECTED_SHARDS = 128       # 实测：33 GB / 137 文件 / 128 个 .distcp


def step_dir_name(step: int) -> str:
    return "iter_%07d" % int(step)


def checkpoint_dir_for(save_root: str, step: int) -> Optional[str]:
    """定位 `iter_N` 目录：先按 `iter_{:07d}`，再退化为 `*<N>*` 目录匹配。"""
    if not save_root:
        return None
    cand = os.path.join(save_root, step_dir_name(step))
    if os.path.isdir(cand):
        return cand
    try:
        want = str(int(step))
        best = None
        for name in sorted(os.listdir(save_root)):
            m = STEP_DIR_RE.search(name)
            if m and m.group(1).lstrip("0") == want.lstrip("0"):
                p = os.path.join(save_root, name)
                if os.path.isdir(p):
                    best = p
        return best
    except Exception:
        return None


# ---------------------------------------------------------------------------
# F13：checkpoint 完成判据
# ---------------------------------------------------------------------------

def tracker_iteration(save_root: str) -> Optional[int]:
    """读 `<save_root>/latest_checkpointed_iteration.txt`（3 字节、无换行）。"""
    try:
        with open(os.path.join(save_root, TRACKER_NAME), "r",
                  encoding="utf-8", errors="replace") as fh:
            return int(fh.read(64).strip())
    except Exception:
        return None


def count_shards(ckpt_dir: str) -> int:
    try:
        return len([n for n in os.listdir(ckpt_dir)
                    if n.startswith("__") and n.endswith(".distcp")])
    except Exception:
        return 0


def checkpoint_ready(save_root: str, step: int,
                     expected_shards: int = DEFAULT_EXPECTED_SHARDS) -> dict:
    """判断第 `step` 个 checkpoint 是否**真正写完、可以搬**（F13）。

    返回 {ready, tracker_iter, dir, metadata_exists, shard_count, expected_shards, reasons}
    """
    out = {"ready": False, "tracker_iter": None, "dir": None, "metadata_exists": False,
           "shard_count": 0, "expected_shards": int(expected_shards), "reasons": []}
    d = checkpoint_dir_for(save_root, step)
    out["dir"] = d
    if not d:
        out["reasons"].append("checkpoint_dir_missing")
        return out
    n = tracker_iteration(save_root)
    out["tracker_iter"] = n
    if n is None or n < int(step):
        out["reasons"].append("tracker_not_advanced(tracker=%s < %s)" % (n, step))
    out["metadata_exists"] = os.path.isfile(os.path.join(d, ".metadata"))
    if not out["metadata_exists"]:
        out["reasons"].append("metadata_missing")
    shards = count_shards(d)
    out["shard_count"] = shards
    if expected_shards > 0 and shards < expected_shards:
        out["reasons"].append("shards_incomplete(%d/%d)" % (shards, expected_shards))
    elif shards <= 0:
        out["reasons"].append("no_shards")
    out["ready"] = not out["reasons"]
    return out


# ---------------------------------------------------------------------------
# 目录清单
# ---------------------------------------------------------------------------

def dir_manifest(path: str, *, max_entries: int = 100000,
                 timeout_s: float = 60.0) -> dict:
    """目录清单：file_count / size_bytes / largest_file_bytes / manifest_sha256。

    - `manifest_sha256` 是**文件清单哈希**（`相对路径\\tsize\\n` 排序后 sha256），
      不是文件内容哈希（33 GB 逐字节哈希太慢，docs/02 §2.7）；
    - 超出 `max_entries` 或超时 → `partial=True`，只报已统计部分（绝不无限扫）。
    """
    t0 = time.monotonic()
    entries: list = []
    total = 0
    largest = 0
    partial = False
    if not os.path.isdir(path):
        return {"file_count": None, "size_bytes": None, "largest_file_bytes": None,
                "manifest_sha256": None, "partial": True, "elapsed_ms": 0.0,
                "exists": False}
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            it = os.scandir(cur)
        except Exception:
            partial = True
            continue
        with it:
            for entry in it:
                if len(entries) >= max_entries or \
                        (time.monotonic() - t0) > timeout_s:
                    partial = True
                    stack = []
                    break
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                        continue
                    st = entry.stat(follow_symlinks=False)
                except Exception:
                    partial = True
                    continue
                rel = os.path.relpath(entry.path, path)
                entries.append((rel, st.st_size))
                total += st.st_size
                largest = max(largest, st.st_size)
    entries.sort()
    h = hashlib.sha256()
    for rel, size in entries:
        h.update(("%s\t%d\n" % (rel, size)).encode("utf-8", errors="replace"))
    return {
        "file_count": len(entries),
        "size_bytes": total,
        "largest_file_bytes": largest or None,
        "manifest_sha256": h.hexdigest(),
        "partial": partial,
        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
        "exists": True,
    }


def classify_storage(path: str, *, node_id: Optional[str] = None,
                     mounts_file: str = "/proc/mounts", root: str = "/") -> dict:
    """判定资产落在哪种存储（决定归档可行性，docs/02 §2.7 + 契约 **F17**）。

    **F17 冻结形状**：`location` 必须是结构化 dict，且 `node_id` 与 `storage` 都是字符串
    （服务端 `_validate_asset_register` 硬校验这两个键；缺 `node_id` 会整批 400）：

    ```json
    {"node_id": "cp0", "storage": "nfs", "server": "172.16.8.100",
     "export": "/AI_space/.../home-train-cp0", "mount_point": "/home",
     "fstype": "nfs4", "real_path": "/home/.../iter_0000006"}
    ```

    `storage` 词表：`container-local-disk` | `host-disk` | `nfs` | `object-store`
    （另有 `tmpfs` / `bind` / `unknown` 作为更精确的补充值；**NFS 细节放 server/export**，
    绝不塞进 storage 字符串）。
    """
    try:
        real = os.path.realpath(path)
    except Exception:
        real = path
    mount_point = None
    fstype = None
    source = None
    best_len = -1
    try:
        mf = os.path.join(root, mounts_file.lstrip("/")) if root != "/" else mounts_file
        with open(mf, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 3:
                    continue
                src, mp, fs = parts[0], parts[1], parts[2]
                base = mp.rstrip("/") or "/"
                prefix = base if base.endswith("/") else base + "/"
                hit = any(c == base or c == mp or c.startswith(prefix)
                          for c in (real, path))
                if hit and len(mp) > best_len:
                    best_len = len(mp)
                    mount_point, fstype, source = mp, fs, src
    except Exception:
        pass

    fs = (fstype or "").lower()
    server = None
    export = None
    if fs.startswith("nfs") or (source and ":" in (source or "") and fs.startswith("nfs")):
        storage = "nfs"
        server = (source or "?").split(":", 1)[0]
        export = (source or "").split(":", 1)[1] if ":" in (source or "") else None
    elif fs == "overlay":
        storage = "container-local-disk"
    elif fs in ("tmpfs", "ramfs", "devtmpfs"):
        storage = "tmpfs"
    elif fs in ("ext4", "ext3", "ext2", "xfs", "btrfs", "zfs", "f2fs"):
        storage = "host-disk"
    elif fs in ("", "none") and source and str(source).startswith("/"):
        storage = "bind"
    elif fs:
        storage = fs
    else:
        storage = "unknown"

    return {
        "node_id": node_id,                 # F17：必填
        "storage": storage,
        "server": server,
        "export": export,
        "mount_point": mount_point,
        "fstype": fstype,
        "real_path": real,
    }


def file_sha256(path: str, *, max_bytes: Optional[int] = None) -> Optional[str]:
    try:
        h = hashlib.sha256()
        total = 0
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(1 << 20)
                if not chunk:
                    break
                h.update(chunk)
                total += len(chunk)
                if max_bytes is not None and total >= max_bytes:
                    break
        return h.hexdigest()
    except Exception:
        return None


def register_checkpoint_fields(save_root: str, step: int, *,
                               compute_manifest: bool = True,
                               expected_shards: int = DEFAULT_EXPECTED_SHARDS,
                               node_id: Optional[str] = None) -> dict:
    """汇总登记一个 checkpoint 需要的字段（含 F13 就绪判据）。"""
    d = checkpoint_dir_for(save_root, step)
    if not d:
        return {"path": None, "ready": False, "reason": "dir_missing"}
    ready = checkpoint_ready(save_root, step, expected_shards)
    man = dir_manifest(d) if compute_manifest else {}
    out = {
        "path": os.path.realpath(d),
        "name": os.path.basename(d.rstrip("/")),
        "step": int(step),
        "ready": ready["ready"],
        "readiness": ready,
        "location": classify_storage(d, node_id=node_id),
        "size_bytes": man.get("size_bytes"),
        "file_count": man.get("file_count"),
        "largest_file_bytes": man.get("largest_file_bytes"),
        "manifest_sha256": man.get("manifest_sha256"),
        "manifest_partial": man.get("partial"),
        "format": "dcp",
    }
    return out
