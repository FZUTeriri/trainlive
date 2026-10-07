"""离线 WAL 缓冲（docs/02 §3.4，三态目录）。

```
<buffer_dir>/
├── tmp/       写入中：write → fsync → os.replace() 原子入队
├── pending/<seq_lo:010d>-<batch_id>-<attempts>.json.gz
├── inflight/  正在发送（崩溃后启动扫描回收 → pending）
└── dead/      4xx/毒丸批次，保留供诊断
```

- **绝不放在 NFS**（CP0 `/home` 是 NFS 172.16.8.100；NFS 上 `os.replace`/flock 语义不可靠），
  也**不放在 `/dev/shm`**（只有 64 MB）；
- 文件名里带 `attempts`，重启后毒丸批次不会无限重试；
- 所有方法都不抛异常（磁盘满/权限错只计数），保证上层 sender 线程不会被拖死。
"""

from __future__ import annotations

import errno
import gzip
import os
import re
import shutil
import time
from typing import Any, Optional

NAME_RE = re.compile(r"^(?P<seq>\d{10})-(?P<bid>[0-9a-fA-F-]{36})-(?P<att>\d+)\.json\.gz$")


def _mkdir(path: str) -> bool:
    try:
        os.makedirs(path, exist_ok=True)
        return True
    except Exception:
        return False


class WalBuffer:
    def __init__(self, root: str, *, max_bytes: int = 512 * 1024 * 1024,
                 warn_pct: float = 80.0, drop_to_pct: float = 70.0,
                 logger: Any = None, counters: Optional[dict] = None):
        self.root = os.path.abspath(root)
        self.tmp_dir = os.path.join(self.root, "tmp")
        self.pending_dir = os.path.join(self.root, "pending")
        self.inflight_dir = os.path.join(self.root, "inflight")
        self.dead_dir = os.path.join(self.root, "dead")
        self.max_bytes = max(1, int(max_bytes))
        self.warn_pct = float(warn_pct)
        self.drop_to_pct = float(drop_to_pct)
        self.logger = logger
        self.counters = counters if counters is not None else {}
        self.enabled = True
        self.last_error: Optional[str] = None
        self.recovered = 0
        self._quota_warned = False

    # ------------------------------------------------------------------
    def init_dirs(self) -> bool:
        ok = all(_mkdir(d) for d in (self.root, self.tmp_dir, self.pending_dir,
                                     self.inflight_dir, self.dead_dir))
        if not ok:
            self.enabled = False
            self.last_error = "buffer 目录不可用: %s" % self.root
            if self.logger:
                self.logger.warn(self.last_error + "（进入内存直发模式，仍不阻塞训练）")
            return False
        # 目录权限 0700（可能含 run 名/路径等元信息）
        try:
            os.chmod(self.root, 0o700)
        except Exception:
            pass
        return True

    def recover(self) -> int:
        """启动扫描：inflight/* → pending/*（至少一次投递，服务端幂等兜底）。"""
        if not self.enabled:
            return 0
        n = 0
        try:
            for name in os.listdir(self.inflight_dir):
                src = os.path.join(self.inflight_dir, name)
                dst = os.path.join(self.pending_dir, name)
                if os.path.exists(dst):
                    dst = os.path.join(self.pending_dir, name.replace(".json.gz", ".r.json.gz"))
                try:
                    os.replace(src, dst)
                    n += 1
                except Exception:
                    pass
        except Exception:
            pass
        self.recovered = n
        if n and self.logger:
            self.logger.info("WAL 崩溃回收：%d 个 inflight 批次搬回 pending" % n)
        return n

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------
    def write_batch(self, stream: str, seq_lo: int, batch_id: str, blob: bytes,
                    attempts: int = 0) -> Optional[str]:
        """原子入队：tmp 写+fsync → os.replace(pending)。返回 pending 路径。"""
        if not self.enabled:
            return None
        name = "%010d-%s-%d.json.gz" % (int(seq_lo), batch_id, int(attempts))
        tmp_path = os.path.join(self.tmp_dir, name + ".part")
        dst = os.path.join(self.pending_dir, name)
        try:
            with open(tmp_path, "wb") as fh:
                fh.write(blob)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, dst)
            if self.logger:
                self.logger.debug("WAL enqueue: %s (%d B, stream=%s, seq=%d)"
                                  % (os.path.basename(dst), len(blob), stream, seq_lo))
            return dst
        except Exception as exc:                       # noqa: BLE001
            self.last_error = "%s: %s" % (type(exc).__name__, exc)
            if self.logger:
                self.logger.warn("WAL 写盘失败（该批转内存直发）: %s" % self.last_error)
            try:
                os.unlink(tmp_path)
            except Exception:
                pass
            return None

    # ------------------------------------------------------------------
    # 读取 / 状态迁移
    # ------------------------------------------------------------------
    def pending_paths(self) -> list:
        """按文件名（seq 前缀）升序 = FIFO。"""
        if not self.enabled:
            return []
        try:
            names = [n for n in os.listdir(self.pending_dir) if NAME_RE.match(n)]
        except Exception:
            return []
        names.sort()
        return [os.path.join(self.pending_dir, n) for n in names]

    @staticmethod
    def parse_name(path: str) -> dict:
        m = NAME_RE.match(os.path.basename(path))
        if not m:
            return {}
        return {"seq_lo": int(m.group("seq")), "batch_id": m.group("bid"),
                "attempts": int(m.group("att"))}

    def lease(self, path: str) -> Optional[str]:
        dst = os.path.join(self.inflight_dir, os.path.basename(path))
        try:
            os.replace(path, dst)
            if self.logger:
                self.logger.debug("WAL lease: %s → inflight" % os.path.basename(dst))
            return dst
        except FileNotFoundError:
            return None
        except Exception:
            return None

    def ack(self, leased: Optional[str]) -> bool:
        if not leased:
            return False
        try:
            os.unlink(leased)
            if self.logger:
                self.logger.debug("WAL ack: %s 已确认并删除" % os.path.basename(leased))
            return True
        except Exception:
            return False

    def nack(self, leased: Optional[str], attempts: int) -> Optional[str]:
        """回 pending 并把 attempts 写进文件名（重启后不丢重试计数）。"""
        if not leased:
            return None
        base = os.path.basename(leased)
        m = NAME_RE.match(base)
        if m:
            new_base = "%010d-%s-%d.json.gz" % (int(m.group("seq")), m.group("bid"),
                                                int(attempts))
        else:
            new_base = base
        dst = os.path.join(self.pending_dir, new_base)
        try:
            os.replace(leased, dst)
            if self.logger:
                self.logger.debug("WAL nack: %s → pending(attempts=%d)"
                                  % (os.path.basename(dst), attempts))
            return dst
        except Exception:
            return None

    def bury(self, leased: Optional[str], reason: str = "") -> bool:
        """移入 dead/（4xx/毒丸）。"""
        if not leased:
            return False
        base = os.path.basename(leased)
        dst = os.path.join(self.dead_dir, base)
        try:
            os.replace(leased, dst)
            self.counters["buffer_dead_total"] = \
                self.counters.get("buffer_dead_total", 0) + 1
            if self.logger:
                self.logger.debug("WAL bury: %s → dead/（%s）" % (base, reason))
            if self.logger:
                self.logger.warn("批次移入 dead/（%s）: %s" % (reason or "http_4xx", base))
            return True
        except Exception:
            return False

    # ------------------------------------------------------------------
    # 容量
    # ------------------------------------------------------------------
    def used_bytes(self) -> int:
        total = 0
        for d in (self.pending_dir, self.inflight_dir, self.dead_dir):
            try:
                with os.scandir(d) as it:
                    for entry in it:
                        try:
                            if entry.is_file():
                                total += entry.stat().st_size
                        except Exception:
                            continue
            except Exception:
                continue
        return total

    def inflight_count(self) -> int:
        try:
            return len([n for n in os.listdir(self.inflight_dir) if NAME_RE.match(n)])
        except Exception:
            return 0

    def backlog(self) -> dict:
        """待发批次 = pending + inflight（in-flight 尚未确认，不能算已发完）。"""
        return {"batches": len(self.pending_paths()) + self.inflight_count(),
                "bytes": self.used_bytes()}

    def enforce_quota(self) -> int:
        """超配额按优先级删最老 pending（P2 先删）。返回删除批次数。

        WAL 内的批次按 stream 前缀区分优先级：文件名不带 stream，因此调用方应在
        写入时把 stream 写进 payload；这里采用「最老优先 + hw 优先」的近似策略：
        先删含 `"stream":"hw"` 的最老批次，再删其它最老批次。
        """
        if not self.enabled:
            return 0
        used = self.used_bytes()
        if used <= self.max_bytes * self.warn_pct / 100.0:
            return 0
        if used > self.max_bytes and self.logger:
            self.logger.warn("WAL 超配额 %.1f MB / %d MB，开始按优先级丢弃"
                             % (used / 1048576.0, self.max_bytes // 1048576))
        target = self.max_bytes * self.drop_to_pct / 100.0
        dropped = 0
        paths = self.pending_paths()
        hw_first = [p for p in paths if self._is_hw(p)] + \
                   [p for p in paths if not self._is_hw(p)]
        for p in hw_first:
            if used <= target:
                break
            try:
                sz = os.path.getsize(p)
            except Exception:
                sz = 0
            try:
                os.unlink(p)
                used -= sz
                dropped += 1
            except Exception:
                continue
        if dropped:
            self.counters["buffer_quota_dropped_batches"] = \
                self.counters.get("buffer_quota_dropped_batches", 0) + dropped
            if self.logger:
                self.logger.warn("WAL 配额丢弃 %d 个最老批次（hw 优先）" % dropped)
        return dropped

    @staticmethod
    def _is_hw(path: str) -> bool:
        try:
            with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
                head = fh.read(4096)
            return '"stream":"hw"' in head or '"stream": "hw"' in head
        except Exception:
            return False

    def read_batch(self, path: str) -> Optional[bytes]:
        try:
            with open(path, "rb") as fh:
                return fh.read()
        except Exception:
            return None

    def dead_count(self) -> int:
        try:
            return len([n for n in os.listdir(self.dead_dir) if n.endswith(".json.gz")])
        except Exception:
            return 0

    def purge_dead(self, older_than_s: float = 7 * 86400.0) -> int:
        """dead/ 保留 7 天（docs/02 §3.4）。"""
        n = 0
        now = time.time()
        try:
            for name in os.listdir(self.dead_dir):
                p = os.path.join(self.dead_dir, name)
                try:
                    if now - os.path.getmtime(p) > older_than_s:
                        os.unlink(p)
                        n += 1
                except Exception:
                    continue
        except Exception:
            pass
        return n

    def clear(self, subdir: Optional[str] = None) -> None:
        """仅供测试/doctor 使用：清空指定子目录。"""
        targets = [subdir] if subdir else [self.tmp_dir, self.pending_dir,
                                           self.inflight_dir, self.dead_dir]
        for d in targets:
            try:
                shutil.rmtree(d, ignore_errors=True)
            except Exception:
                pass


def free_bytes(path: str) -> Optional[int]:
    try:
        st = os.statvfs(path)
        return st.f_bavail * st.f_frsize
    except Exception:
        return None


def errno_name(exc: BaseException) -> str:
    code = getattr(exc, "errno", None)
    if code is None:
        return type(exc).__name__
    try:
        return errno.errorcode.get(code, str(code))
    except Exception:
        return str(code)
