"""基础工具：清单生成、哈希、限速、原子写、日志缓冲。

**纯标准库**（节点侧 CP0 无公网 PyPI，装包需 cpu75 中转；归档 agent 不允许引入依赖）。

关键概念（docs/03 F5）
----------------------
- **apparent bytes**：目录内所有文件 ``st_size`` 之和（用户直觉上的"目录多大"）。
- **unique bytes**：按 ``(st_dev, st_ino)`` 去重后的字节数 —— 同一 inode 只算一次，
  这才是真正需要传输的字节数。CP0 上相邻 iteration 的 ``.distcp`` 是硬链接
  （``nlink=2``），去重率极高（实测 ``du`` 295 G vs 10×33 G=330 G）。
- **manifest_sha256**：文件清单指纹 = ``"relpath\\tsize\\n"`` 排序后拼接的 sha256，
  **不是**文件内容哈希（131 GB 逐字节哈希太慢，见 docs/02 §2.7）。
- **blob_sha256**：文件内容哈希，在上传流式读取时顺带计算（零额外 IO）。
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

CHUNK = 1024 * 1024  # 1 MiB 读块


# --------------------------------------------------------------------------- #
# 时间 / 格式化
# --------------------------------------------------------------------------- #
def now_ms() -> int:
    return int(time.time() * 1000)


def iso_utc(ms: Optional[int] = None) -> str:
    """ISO-8601（UTC，带 Z）。契约要求时间戳同时给 ISO 与 *_unix_ms（F9）。"""
    ms = now_ms() if ms is None else ms
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ms / 1000.0)) + ".%03dZ" % (ms % 1000)


def human_bytes(n: Optional[float]) -> str:
    if n is None:
        return "?"
    n = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if abs(n) < 1024.0 or unit == "PiB":
            return ("%.0f %s" if unit == "B" else "%.2f %s") % (n, unit)
        n /= 1024.0
    return "%.2f PiB" % n


def human_duration(seconds: Optional[float]) -> str:
    if seconds is None or seconds < 0:
        return "?"
    seconds = int(seconds)
    if seconds < 60:
        return "%ds" % seconds
    if seconds < 3600:
        return "%dm%02ds" % (seconds // 60, seconds % 60)
    return "%dh%02dm" % (seconds // 3600, (seconds % 3600) // 60)


# --------------------------------------------------------------------------- #
# 哈希
# --------------------------------------------------------------------------- #
def sha256_file(path: str, *, buf: int = CHUNK,
                on_bytes: Optional[Callable[[int], None]] = None,
                max_bytes: Optional[int] = None) -> str:
    """流式 sha256。``on_bytes`` 用于限速回调（每块调用一次，传入块大小）。"""
    h = hashlib.sha256()
    read = 0
    with open(path, "rb") as fh:
        while True:
            if max_bytes is not None and read >= max_bytes:
                break
            want = buf if max_bytes is None else min(buf, max_bytes - read)
            block = fh.read(want)
            if not block:
                break
            h.update(block)
            read += len(block)
            if on_bytes is not None:
                on_bytes(len(block))
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def manifest_sha256(files: Iterable[Dict[str, Any]]) -> str:
    """清单指纹：``relpath\\tsize\\n`` 按 relpath 排序后拼接的 sha256。"""
    lines = sorted("%s\t%d\n" % (f["relpath"], int(f["size"])) for f in files)
    h = hashlib.sha256()
    for line in lines:
        h.update(line.encode("utf-8"))
    return h.hexdigest()


# --------------------------------------------------------------------------- #
# 清单
# --------------------------------------------------------------------------- #
def _relpath(root: str, path: str) -> str:
    return os.path.relpath(path, root).replace(os.sep, "/")


def scan_tree(root: str, *, follow_symlinks: bool = False,
              ignore_names: Tuple[str, ...] = (".trainlive-tmp",)) -> List[Dict[str, Any]]:
    """扫描目录，返回按 relpath 排序的文件条目（含硬链接信息）。

    每个条目：``relpath, size, dev, ino, nlink, mtime_ns, mode``。
    符号链接默认**不跟随**（避免把归档根绕出去；归档只搬真实文件）。
    """
    root = os.path.abspath(root)
    if not os.path.isdir(root):
        raise NotADirectoryError("source is not a directory: %s" % root)
    out: List[Dict[str, Any]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=follow_symlinks):
        dirnames[:] = sorted(d for d in dirnames if d not in ignore_names)
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            try:
                st = os.stat(full, follow_symlinks=follow_symlinks)
            except OSError:
                continue
            if not os.path.isfile(full):
                # 非常规文件（FIFO/socket/device/断链符号链接）跳过：归档只搬普通文件
                continue
            out.append({
                "relpath": _relpath(root, full),
                "size": int(st.st_size),
                "dev": int(st.st_dev),
                "ino": int(st.st_ino),
                "nlink": int(st.st_nlink),
                "mtime_ns": int(st.st_mtime_ns),
                "mode": int(st.st_mode),
            })
    out.sort(key=lambda f: f["relpath"])
    return out


def build_manifest(root: str, *, kind: str = "checkpoint") -> Dict[str, Any]:
    """生成归档清单：逐文件 (relpath,size) + 硬链接组 + apparent/unique 字节。

    返回结构（同时作为 ``source_manifest`` 持久化到 archive_jobs）::

        {
          "version": 1, "kind": …, "root": …,
          "files": [{relpath,size,dev,ino,nlink,group,blob_sha256,uploaded}],
          "hardlink_groups": [{"inode":"dev:ino","nlink":2,"size":…,"relpaths":[…]}, …],
          "file_count": 137, "apparent_bytes": …, "unique_bytes": …,
          "largest_file_bytes": …, "manifest_sha256": …, "scanned_at_ms": …
        }
    """
    root = os.path.abspath(root)
    files = scan_tree(root)
    groups: Dict[str, List[str]] = {}
    order: List[str] = []
    for f in files:
        key = "%d:%d" % (f["dev"], f["ino"])
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(f["relpath"])
        f["group"] = key
        f["blob_sha256"] = None
        f["uploaded"] = False

    apparent = sum(int(f["size"]) for f in files)
    # 同一 inode 只算一次 → unique bytes
    unique = 0
    seen_inode: Dict[str, int] = {}
    for f in files:
        if f["group"] not in seen_inode:
            seen_inode[f["group"]] = int(f["size"])
            unique += int(f["size"])

    hardlink_groups = [
        {
            "inode": key,
            "nlink": max(f["nlink"] for f in files if f["group"] == key),
            "size": seen_inode[key],
            "relpaths": sorted(groups[key]),
        }
        for key in order
        if len(groups[key]) > 1
    ]

    return {
        "version": 1,
        "kind": kind,
        "root": root,
        "files": files,
        "hardlink_groups": hardlink_groups,
        "file_count": len(files),
        "apparent_bytes": apparent,
        "unique_bytes": unique,
        "largest_file_bytes": max([int(f["size"]) for f in files], default=0),
        "manifest_sha256": manifest_sha256(files),
        "scanned_at_ms": now_ms(),
    }


def estimate_transfer(manifest: Dict[str, Any], *, bwlimit_kbps: Optional[int] = None,
                      bytes_already_done: int = 0) -> Dict[str, Any]:
    """dry-run 估算：预计传输字节 / 去重率 / 耗时（写入 M7 供 UI 展示）。"""
    apparent = int(manifest.get("apparent_bytes") or 0)
    unique = int(manifest.get("unique_bytes") or 0)
    to_send = max(0, unique - int(bytes_already_done or 0))
    dedup_ratio = 1.0 - (unique / apparent) if apparent else 0.0
    eta_s = None
    if bwlimit_kbps:
        eta_s = int(to_send / (float(bwlimit_kbps) * 1024.0 / 8.0)) if bwlimit_kbps > 0 else None
    return {
        "apparent_bytes": apparent,
        "unique_bytes": unique,
        "bytes_to_send": to_send,
        "dedup_ratio": round(dedup_ratio, 6),
        "file_count": int(manifest.get("file_count") or 0),
        "hardlink_groups": len(manifest.get("hardlink_groups") or []),
        "bwlimit_kbps": bwlimit_kbps,
        "eta_s_at_limit": eta_s,
    }


# --------------------------------------------------------------------------- #
# 限速
# --------------------------------------------------------------------------- #
class RateLimiter:
    """令牌桶限速（``kbps`` 为千比特/秒；``None``/0 表示不限）。

    训练网络优先：默认 0（不限），运维脚本建议 ``--bwlimit-kbps 1600000``（200 MB/s）。
    """

    def __init__(self, kbps: Optional[int] = None) -> None:
        self.kbps = int(kbps) if kbps else 0
        self._t0 = time.monotonic()
        self._bytes = 0

    @property
    def enabled(self) -> bool:
        return self.kbps > 0

    def consume(self, nbytes: int) -> None:
        if not self.enabled or nbytes <= 0:
            return
        self._bytes += nbytes
        rate_bps = self.kbps * 1024.0 / 8.0
        expected = self._bytes / rate_bps
        actual = time.monotonic() - self._t0
        if expected > actual:
            time.sleep(min(expected - actual, 5.0))


# --------------------------------------------------------------------------- #
# 原子写 / JSON
# --------------------------------------------------------------------------- #
def atomic_write_json(path: str, obj: Any, *, mode: int = 0o644) -> None:
    tmp = path + ".tmp.%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def read_json(path: str, default: Any = None) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


# --------------------------------------------------------------------------- #
# 日志
# --------------------------------------------------------------------------- #
class LogBuffer:
    """带时间戳的日志 + 最近 N 行环形缓冲（用于 M7 ``log_tail``）。"""

    def __init__(self, prefix: str = "archiver", tail: int = 50, stream=None) -> None:
        self.prefix = prefix
        self.tail = tail
        self.lines: List[str] = []
        self.stream = stream if stream is not None else sys.stderr

    def __call__(self, msg: str, *args: Any, level: str = "info") -> None:
        text = msg % args if args else msg
        line = "%s [%s] %s %s" % (iso_utc(), level, self.prefix, text)
        self.lines.append(line)
        if len(self.lines) > self.tail:
            del self.lines[: len(self.lines) - self.tail]
        try:
            self.stream.write(line + "\n")
            self.stream.flush()
        except Exception:
            pass

    def tail_lines(self, n: int = 20) -> List[str]:
        return list(self.lines[-n:])


# --------------------------------------------------------------------------- #
# 路径安全
# --------------------------------------------------------------------------- #
def safe_relpath(relpath: str) -> str:
    """校验并归一化归档相对路径，拒绝逃逸（``..`` / 绝对路径 / 空 / 反斜杠）。

    这是服务端写盘的**唯一入口**（M6 的 ``relpath`` 来自网络，必须当作不可信输入）。
    返回以 ``/`` 分隔、无前后斜杠的 POSIX 相对路径。
    """
    if not relpath or not isinstance(relpath, str):
        raise ValueError("empty relpath")
    if "\x00" in relpath or "\\" in relpath:
        raise ValueError("illegal character in relpath")
    p = relpath.replace("\\", "/")
    if p.startswith("/"):
        raise ValueError("absolute relpath not allowed")
    parts = [seg for seg in p.split("/") if seg not in ("", ".")]
    if not parts:
        raise ValueError("empty relpath")
    for seg in parts:
        if seg == "..":
            raise ValueError("relpath escapes target root")
    return "/".join(parts)


def join_under(root: str, relpath: str) -> str:
    """把已校验的 relpath 拼到 root 下，并二次确认真实路径仍在 root 内。"""
    rel = safe_relpath(relpath)
    full = os.path.abspath(os.path.join(root, rel))
    root_abs = os.path.abspath(root)
    if full != root_abs and not full.startswith(root_abs + os.sep):
        raise ValueError("resolved path escapes target root")
    return full


def dir_size_bytes(path: str) -> int:
    """目录内容字节数（apparent，按 inode 去重）——用于水位/复核。"""
    seen: Dict[Tuple[int, int], int] = {}
    for dirpath, dirnames, filenames in os.walk(path):
        for name in filenames:
            full = os.path.join(dirpath, name)
            try:
                st = os.stat(full)
            except OSError:
                continue
            seen[(st.st_dev, st.st_ino)] = int(st.st_size)
    return sum(seen.values())


def iter_file_chunks(path: str, *, offset: int = 0, chunk: int = CHUNK) -> Iterator[bytes]:
    with open(path, "rb") as fh:
        if offset:
            fh.seek(offset)
        while True:
            block = fh.read(chunk)
            if not block:
                return
            yield block


def parse_content_range(header: Optional[str]) -> Optional[Dict[str, int]]:
    """解析 ``Content-Range: bytes <start>-<end>/<total>``（``*`` 表示未知）。

    返回 ``{"start":…, "end":…, "total":…|None}``；格式不符返回 ``None``。
    服务端靠它得知"文件总大小"，从而判断最后一个分块是否到齐（M6 契约）。
    """
    if not header:
        return None
    h = header.strip()
    if not h.lower().startswith("bytes "):
        return None
    body = h[6:].strip()
    if "/" not in body:
        return None
    rng, _, total_s = body.partition("/")
    if "-" not in rng:
        return None
    start_s, _, end_s = rng.partition("-")
    try:
        out: Dict[str, int] = {"start": int(start_s), "end": int(end_s), "total": None}
    except ValueError:
        return None
    total_s = total_s.strip()
    if total_s and total_s != "*":
        try:
            out["total"] = int(total_s)
        except ValueError:
            return None
    return out
