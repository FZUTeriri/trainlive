"""NPU 采集（docs/03 **v1.1 F3 三级通道** + F2 变长卡数）。

实测事实（cp0-recon §3.2 / §7.1）：
- `npu-smi` **必须 root**，否则 `dcmi module initialize failed. ret is -8005`；
- **T1** `npu-smi info` 全卡一次 **1.14 s**（健康/功耗/温度/HBM 用量，每卡两行）；
- **T2** `npu-smi info watch -s ptaicmbnu -d 1` 单次可出**全卡 9 指标**
  （Pwr/Temp/AICore/AICpu/CtrlCpu/Memory%/MemBW%/NPUUtil/AICube），单样本 **2.08–2.40 s**；
  ⚠️ 这是**长驻滚动命令**：必须读满所需行数立即 `terminate()`，并在 `finally` 里兜底 `kill()`；
- **T3** 逐卡 `npu-smi info -t usages -i N` **0.73 s/卡**（AIVector/HBM BW/CtrlCPU 等长尾）；
- `npu-smi info -t usages` **不带 `-i` 直接报错**（`This command must input card id.`）；
- `npu-smi info` 表格里 **AICore 列恒为 0**，真实利用率只能来自 T2/T3。

取不到的字段一律 `None`，**绝不用 0 冒充**。
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from typing import Any, Optional

from .records import card as card_record
from .util import safe_float, safe_int

# --- 逐字来自 CP0 版 mlflow_trace.py（parse_npu_text 用的两条正则）---
ROW_A_RE = re.compile(
    r"\|\s*(?P<id>\d+)\s+(?P<name>\S+)\s*\|\s*(?P<health>\S+)\s*\|\s*"
    r"(?P<power>[0-9.]+)\s+(?P<temp>[0-9.]+)\s+(?P<huge>\d+)\s*/\s*(?P<huge_tot>\d+)\s*\|"
)
ROW_B_RE = re.compile(
    r"\|\s*(?P<chip>\d+)\s*\|\s*(?P<bus>[0-9A-Fa-f:.]+)\s*\|\s*"
    r"(?P<aicore>\d+)\s+(?P<ddr_used>\d+)\s*/\s*(?P<ddr_tot>\d+)\s+"
    r"(?P<hbm_used>\d+)\s*/\s*(?P<hbm_tot>\d+)\s*\|"
)

# 逐字来自 CP0 版（字段名 → 本包内部键）
USAGE_FIELD_MAP = {
    "Aicore Usage Rate(%)": "aicore_pct",
    "NPU Utilization(%)": "util_pct",
    "Aivector Usage Rate(%)": "aivector_pct",
    "HBM Usage Rate(%)": "hbm_usage_rate_pct",
    "HBM Bandwidth Usage Rate(%)": "hbm_bw_pct",
    "Ctrlcpu Usage Rate(%)": "ctrlcpu_pct",
    "Aicpu Usage Rate(%)": "aicpu_pct",
    "Aicube Usage Rate(%)": "aicube_pct",
    "DDR Bandwidth Usage Rate(%)": "ddr_bw_pct",
    "HBM Capacity(MB)": "hbm_total_mb",
    "DDR Capacity(MB)": "ddr_total_mb",
}

# ---------------------------------------------------------------------------
# T2 `watch -s ptaicmbnu` 的列映射
#
# 实机原文（cp0-recon §7.1，含尾随空格）：
#   'NpuID(Idx)  ChipId(Idx) Pwr(W)      Temp(C)     AI Core(%)  AI Cpu(%)   '
#   'Ctrl Cpu(%) Memory(%)   Memory BW(%) NPU Util(%)  AI Cube(%)  \n'
#   '0           0           86.7        44          0           0           3           8           0            0            0           \n'
# 要点：**11 列 = NpuID + ChipId + 9 指标**；ChipId 恒 0，**不能当卡标识**；
#       表头只打印一次，之后每个 `-d` 秒滚动 8 行样本。
# 解析策略：**优先按表头名定位**，无表头时按 `-s` 字母顺序位置兜底（双保险）。
# ---------------------------------------------------------------------------
WATCH_DEFAULT_SPEC = "ptaicmbnu"
WATCH_LETTER_FIELDS = {
    "p": "power_watts",
    "t": "temp_celsius",
    "a": "aicore_pct",
    "i": "aicpu_pct",
    "c": "ctrlcpu_pct",
    "m": "memory_pct",
    "b": "hbm_bw_pct",
    "n": "util_pct",
    "u": "aicube_pct",
}

_WATCH_COL_PAT = re.compile(
    r"NpuID|ChipId|Pwr|Temp|AI\s*Core|AI\s*Cpu|Ctrl\s*Cpu|Memory\s*BW|Memory|NPU\s*Util|AI\s*Cube",
    re.IGNORECASE)
_WATCH_COL_FIELD = (
    ("npuid", "npu_id"), ("chipid", "chip_id"), ("pwr", "power_watts"),
    ("temp", "temp_celsius"), ("aicore", "aicore_pct"), ("aicpu", "aicpu_pct"),
    ("ctrlcpu", "ctrlcpu_pct"), ("memorybw", "hbm_bw_pct"), ("memory", "memory_pct"),
    ("npuutil", "util_pct"), ("aicube", "aicube_pct"),
)
_NUM_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_NUM_ANY_RE = re.compile(r"[+-]?\d+(?:\.\d+)?")


def _watch_field_for(text: str) -> Optional[str]:
    norm = re.sub(r"[\s_()%]+", "", text).lower()
    for prefix, field in _WATCH_COL_FIELD:
        if norm.startswith(prefix):
            return field
    return None


def parse_watch_header(line: str) -> Optional[list]:
    """识别 watch 表头行 → 列字段顺序（识别不到返回 None）。"""
    cols: list = []
    for m in _WATCH_COL_PAT.finditer(line):
        field = _watch_field_for(m.group(0))
        if field and field not in cols:
            cols.append(field)
    return cols if len(cols) >= 3 else None


def is_watch_data_line(line: str) -> bool:
    """数据行：以数字开头且含 ≥3 个数值列。"""
    s = line.strip()
    if not s or not s[0].isdigit():
        return False
    return len(_NUM_ANY_RE.findall(s)) >= 3


def _card_ids_from_text(text: str) -> list:
    ids = []
    for line in text.splitlines():
        m = ROW_A_RE.search(line)
        if m:
            cid = int(m.group("id"))
            if cid not in ids:
                ids.append(cid)
    return ids


PERM_ERROR_PAT = re.compile(
    r"dcmi module initialize failed|ret is -8005|Permission denied|"
    r"Operation not permitted|command not found|must input card id",
    re.IGNORECASE)

_HEALTH_RE = re.compile(r"Health:\s*(?P<h>\w+)")


def parse_info_table(text: str) -> dict:
    """解析 `npu-smi info` 全卡表格 → {card_id: {...}}。

    行 A（NPU ID / Name / Health / Power / Temp）与行 B（Chip / Bus-Id / AICore /
    DDR / HBM）**严格配对**；行 B 首列是 Chip ID（恒 0），绝不当卡号。
    """
    cards: dict = {}
    pending: Optional[int] = None
    for line in text.splitlines():
        if "No running processes found" in line:
            continue
        ma = ROW_A_RE.search(line)
        if ma:
            cid = int(ma.group("id"))
            pending = cid
            c = cards.setdefault(cid, {"card_id": cid})
            c["npu_id"] = cid
            c["name"] = ma.group("name")
            c["health"] = ma.group("health")
            c["power_watts"] = safe_float(ma.group("power"))
            c["temp_celsius"] = safe_float(ma.group("temp"))
            c["hugepages_used"] = safe_int(ma.group("huge"))
            c["hugepages_total"] = safe_int(ma.group("huge_tot"))
            continue
        mb = ROW_B_RE.search(line)
        if mb and pending is not None:
            c = cards.setdefault(pending, {"card_id": pending})
            c["chip_id"] = safe_int(mb.group("chip"))
            c["bus_id"] = mb.group("bus")
            # 表格里的 AICore 列本机恒 0：只作参考，绝不当作真实利用率
            c["aicore_pct_table"] = safe_float(mb.group("aicore"))
            c["ddr_used_mb"] = safe_float(mb.group("ddr_used"))
            c["ddr_total_mb"] = safe_float(mb.group("ddr_tot"))
            c["hbm_used_mb"] = safe_float(mb.group("hbm_used"))
            c["hbm_total_mb"] = safe_float(mb.group("hbm_tot"))
            pending = None
    return cards


_KV_RE = re.compile(r"([A-Za-z][A-Za-z0-9 _()%/.\-]*?)\s*:\s*(-?\d+(?:\.\d+)?)")


def parse_usages(text: str) -> dict:
    """解析 `npu-smi info -t usages -i N` 的 `Key: value` 文本（T3）。

    ⚠️ 真实输出**一行含多个字段**（例如 `Aicore Usage Rate(%):0   Aivector Usage Rate(%):0`），
    因此必须逐行扫描**所有** `Key: value` 对，不能只取每行第一个。
    """
    out: dict = {}
    for line in text.splitlines():
        for m in _KV_RE.finditer(line):
            key = m.group(1).strip()
            num = safe_float(m.group(2))
            if num is None:
                continue
            if key == "Chip ID":
                out["chip_id"] = safe_int(num)
                continue
            if key == "NPU ID":
                out["npu_id"] = safe_int(num)
                continue
            field = USAGE_FIELD_MAP.get(key)
            if field:
                out[field] = num
    return out


def parse_watch(text: str, spec: str = WATCH_DEFAULT_SPEC) -> dict:
    """解析 `npu-smi info watch -s <spec> -d 1` 输出 → {card_id: {...}}。

    - 表头行优先用于确定列顺序（真实表头：NpuID/ChipId/Pwr/Temp/AICore/AICpu/
      CtrlCpu/Memory/Memory BW/NPUUtil/AICube）；
    - 无表头时按 `spec` 字母顺序位置兜底（`ptaicmbnu` = 9 指标）；
    - 同一卡在滚动输出里出现多次时**后者覆盖前者**（最后一行最新）。
    """
    spec_fields = [WATCH_LETTER_FIELDS[ch] for ch in spec if ch in WATCH_LETTER_FIELDS]
    cols: Optional[list] = None
    cards: dict = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        header = parse_watch_header(line)
        if header:
            cols = header
            continue
        if line.startswith(("+", "-", "=", "|")):
            continue
        if not is_watch_data_line(line):
            continue
        tokens = [safe_float(t) for t in _NUM_ANY_RE.findall(line)]
        tokens = [t for t in tokens if t is not None]
        if len(tokens) < 2:
            continue
        if cols and len(cols) == len(tokens):
            mapping = list(zip(cols, tokens))
        else:
            # 位置兜底：[npu_id, chip_id] + spec 顺序
            names = ["npu_id", "chip_id"] + spec_fields
            if len(tokens) == len(names):
                mapping = list(zip(names, tokens))
            elif len(tokens) == 1 + len(spec_fields):
                mapping = list(zip(["npu_id"] + spec_fields, tokens))
            else:
                mapping = list(zip((["npu_id", "chip_id"] + spec_fields)[:len(tokens)],
                                   tokens))
        rec: dict = {}
        for name, val in mapping:
            rec[name] = safe_int(val) if name in ("npu_id", "chip_id") else val
        cid = rec.get("npu_id")
        if cid is None:
            continue
        dst = cards.setdefault(int(cid), {"card_id": int(cid), "npu_id": int(cid)})
        for name, val in rec.items():
            if val is not None:
                dst[name] = val
    return cards


def parse_health(text: str) -> Optional[str]:
    m = _HEALTH_RE.search(text)
    return m.group("h") if m else None


# ---------------------------------------------------------------------------
# 主机指标（/proc，纯标准库）
# ---------------------------------------------------------------------------

class HostSampler:
    """CPU/内存/负载/网卡速率/磁盘余量。取不到给 None。"""

    def __init__(self) -> None:
        self._prev_cpu: Optional[tuple] = None
        self._prev_net: Optional[tuple] = None
        self._prev_net_ts: Optional[float] = None

    def _read(self, path: str, limit: int = 1 << 20) -> Optional[str]:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                return fh.read(limit)
        except Exception:
            return None

    def cpu_util_pct(self) -> Optional[float]:
        txt = self._read("/proc/stat", 8192)
        if not txt:
            return None
        for line in txt.splitlines():
            if line.startswith("cpu "):
                parts = line.split()[1:]
                try:
                    vals = [int(x) for x in parts]
                except ValueError:
                    return None
                idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
                total = sum(vals)
                prev = self._prev_cpu
                self._prev_cpu = (total, idle)
                if prev is None or total - prev[0] <= 0:
                    return None
                dt = total - prev[0]
                di = idle - prev[1]
                return round(100.0 * (dt - di) / dt, 2)
        return None

    def memory(self) -> dict:
        txt = self._read("/proc/meminfo", 65536)
        if not txt:
            return {"mem_used_mb": None, "mem_total_mb": None, "mem_used_pct": None}
        info: dict = {}
        for line in txt.splitlines():
            if ":" not in line:
                continue
            k, _, v = line.partition(":")
            num = v.strip().split()
            if not num:
                continue
            try:
                info[k.strip()] = int(num[0]) / 1024.0     # kB → MB
            except ValueError:
                continue
        total = info.get("MemTotal")
        avail = info.get("MemAvailable")
        if total is None:
            return {"mem_used_mb": None, "mem_total_mb": None, "mem_used_pct": None}
        used = None if avail is None else max(0.0, total - avail)
        pct = None if used is None or total <= 0 else round(100.0 * used / total, 2)
        return {"mem_used_mb": None if used is None else round(used, 1),
                "mem_total_mb": round(total, 1), "mem_used_pct": pct}

    def load1(self) -> Optional[float]:
        txt = self._read("/proc/loadavg", 256)
        if not txt:
            return None
        try:
            return float(txt.split()[0])
        except (IndexError, ValueError):
            return None

    def net_rates(self) -> dict:
        txt = self._read("/proc/net/dev", 65536)
        if not txt:
            return {"net_rx_bytes_per_s": None, "net_tx_bytes_per_s": None}
        rx = tx = 0
        for line in txt.splitlines()[2:]:
            if ":" not in line:
                continue
            name, _, rest = line.partition(":")
            if name.strip() == "lo":
                continue
            parts = rest.split()
            if len(parts) < 9:
                continue
            try:
                rx += int(parts[0])
                tx += int(parts[8])
            except ValueError:
                continue
        now = time.monotonic()
        prev = self._prev_net
        self._prev_net = (rx, tx)
        dt = None if self._prev_net_ts is None else now - self._prev_net_ts
        self._prev_net_ts = now
        if prev is None or not dt or dt <= 0:
            return {"net_rx_bytes_per_s": None, "net_tx_bytes_per_s": None}
        return {"net_rx_bytes_per_s": max(0, int((rx - prev[0]) / dt)),
                "net_tx_bytes_per_s": max(0, int((tx - prev[1]) / dt))}

    @staticmethod
    def disk(path: str) -> dict:
        try:
            st = os.statvfs(path)
            return {"free_bytes": st.f_bavail * st.f_frsize,
                    "total_bytes": st.f_blocks * st.f_frsize}
        except Exception:
            return {"free_bytes": None, "total_bytes": None}

    def sample(self, buffer_dir: Optional[str] = None) -> dict:
        mem = self.memory()
        host = {
            "cpu_util_pct": self.cpu_util_pct(),
            "load1": self.load1(),
            "mem_used_mb": mem["mem_used_mb"],
            "mem_total_mb": mem["mem_total_mb"],
            "mem_used_pct": mem["mem_used_pct"],
        }
        host.update(self.net_rates())
        d = self.disk("/")
        host["local_disk_free_bytes"] = d["free_bytes"]
        host["local_disk_total_bytes"] = d["total_bytes"]
        bd = self.disk(buffer_dir) if buffer_dir else {"free_bytes": None}
        host["buffer_dir_free_bytes"] = bd.get("free_bytes")
        return host


# ---------------------------------------------------------------------------
# 采集器
# ---------------------------------------------------------------------------

class NpuCollector:
    """三级 NPU 采集器（T1 快层 / T2 watch / T3 逐卡 usages）。

    - `collect()` 每次执行 T1，按各自的到期时间顺带刷新 T2/T3；
    - T2/T3 的取值进缓存，T1 采样时合并；缓存过期（>2 个周期）即重新变 `None`；
    - `partial=True` 表示本次采样存在缺失字段（缺失项为 null）。
    """

    def __init__(self, *, smi_path: str = "npu-smi", card_count: int = 0,
                 fast_interval_s: float = 5.0, watch_interval_s: float = 10.0,
                 usages_interval_s: float = 300.0, usages_cards_per_tick: int = 0,
                 watch_enabled: bool = True, timeout_s: float = 20.0,
                 watch_timeout_s: float = 15.0, buffer_dir: Optional[str] = None,
                 logger: Any = None, counters: Optional[dict] = None):
        self.smi_path = smi_path
        self.card_count_cfg = int(card_count or 0)
        self.fast_interval_s = max(1.0, float(fast_interval_s))
        self.watch_interval_s = max(1.0, float(watch_interval_s))
        self.usages_interval_s = max(1.0, float(usages_interval_s))
        self.usages_cards_per_tick = max(0, int(usages_cards_per_tick))
        self.watch_enabled = bool(watch_enabled)
        self.timeout_s = max(1.0, float(timeout_s))
        self.watch_timeout_s = max(2.0, float(watch_timeout_s))
        self.buffer_dir = buffer_dir
        self.logger = logger
        self.counters = counters if counters is not None else {}

        self.card_ids: list = []
        self.available: Optional[bool] = None
        self.watch_available: Optional[bool] = None
        self.usages_available: Optional[bool] = None
        self.last_error: Optional[str] = None
        self.uses_root = os.geteuid() == 0 if hasattr(os, "geteuid") else True
        self.timings: dict = {"info_ms": None, "watch_ms": None, "usages_single_ms": None}
        self.suggested_interval_s: Optional[float] = None
        self.warnings: list = []

        self._watch_cache: dict = {}      # card_id -> (ts, fields)
        self._usages_cache: dict = {}     # card_id -> (ts, fields)
        self._next_watch_at = 0.0
        self._next_usages_at = 0.0
        self._watch_cursor = 0
        self.host = HostSampler()
        # 运行时统计（测试断言用）
        self.watch_runs = 0
        self.watch_terminated = 0

    # ------------------------------------------------------------------
    def _run(self, argv: list, timeout_s: Optional[float] = None) -> tuple:
        """执行只读命令：固定 argv、无 shell、有限超时。返回 (rc, stdout, stderr, ms)。"""
        if not argv:
            return -3, "", "empty argv", 0.0
        t0 = time.monotonic()
        env = dict(os.environ)
        env.setdefault("LC_ALL", "C")
        env.setdefault("LANG", "C")
        try:
            p = subprocess.run(argv, capture_output=True, text=True,
                               timeout=timeout_s or self.timeout_s,
                               errors="replace", env=env)
            return p.returncode, p.stdout or "", p.stderr or "", \
                (time.monotonic() - t0) * 1000.0
        except subprocess.TimeoutExpired:
            return -9, "", "timeout(%ss)" % (timeout_s or self.timeout_s), \
                (time.monotonic() - t0) * 1000.0
        except FileNotFoundError as exc:
            return -2, "", "%s" % exc, (time.monotonic() - t0) * 1000.0
        except Exception as exc:                      # noqa: BLE001
            return -1, "", "%s: %s" % (type(exc).__name__, exc), \
                (time.monotonic() - t0) * 1000.0

    def _fail(self, reason: str) -> None:
        self.last_error = reason
        self.counters["npu_sample_fail_total"] = \
            self.counters.get("npu_sample_fail_total", 0) + 1
        if self.logger:
            self.logger.warn("npu-smi 采集失败（字段置 null，不影响训练）: %s" % reason)

    # ------------------------------------------------------------------
    # T2：watch（长驻滚动命令 —— 读满即杀，绝不常驻）
    # ------------------------------------------------------------------
    def run_watch(self, spec: str = WATCH_DEFAULT_SPEC,
                  want_cards: Optional[int] = None) -> tuple:
        """跑一次 `watch`，**读满全部卡的样本行即终止**。返回 (text, ms, killed)。

        实机（cp0-recon §7.1）：表头只打印一次（1 行），随后每 `-d` 秒滚动 8 行
        （每卡一行）；读到"表头 + 8 卡"共 9 行即为第 1 个样本，实测首样本 1.35–2.40 s。

        ⚠️ `watch` 是长驻命令：无论成功/超时/异常，`finally` 里必须
        `terminate()` → `wait(timeout)` → `kill()`，否则节点上会累积 npu-smi 进程。
        """
        self.watch_runs += 1
        n_cards = int(want_cards or len(self.card_ids) or self.card_count_cfg or 8)
        max_lines = n_cards * 3 + 4                  # 防御：异常输出也不能无限读
        argv = [self.smi_path, "info", "watch", "-s", spec, "-d", "1"]
        env = dict(os.environ)
        env.setdefault("LC_ALL", "C")
        env.setdefault("LANG", "C")
        lines: list = []
        stderr_txt = ""
        killed = False
        t0 = time.monotonic()
        proc = None
        reader = None
        try:
            proc = subprocess.Popen(argv, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True,
                                    errors="replace", env=env, bufsize=1)
            assert proc.stdout is not None

            # ⚠️ 不能用 select 判断"有没有下一行"：Python 的 TextIOWrapper/BufferedReader
            # 会预读一大块进用户态缓冲，底层 fd 变"不可读"，select 会误判并卡到超时。
            # 用一个 daemon 读取线程持续 readline 最稳。
            def _reader() -> None:
                try:
                    for line in proc.stdout:            # type: ignore[union-attr]
                        lines.append(line.rstrip("\n"))
                        if len(lines) >= max_lines:
                            break
                except Exception:
                    pass

            reader = threading.Thread(target=_reader, name="npu-watch-reader",
                                      daemon=True)
            reader.start()
            deadline = time.monotonic() + self.watch_timeout_s
            while time.monotonic() < deadline:
                if sum(1 for ln in lines if is_watch_data_line(ln)) >= n_cards:
                    break                            # 读满全卡 → 立刻收手
                if len(lines) >= max_lines:
                    break
                if proc.poll() is not None and not lines:
                    break
                time.sleep(0.05)
        except Exception as exc:                      # noqa: BLE001
            self._fail("watch 启动失败: %s: %s" % (type(exc).__name__, exc))
        finally:
            if proc is not None:
                try:
                    if proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=2.0)
                        except subprocess.TimeoutExpired:
                            killed = True
                            proc.kill()
                            try:
                                proc.wait(timeout=2.0)
                            except subprocess.TimeoutExpired:
                                pass
                    if killed:
                        self.watch_terminated += 1
                except Exception:
                    pass
                try:
                    if proc.stderr is not None:
                        stderr_txt = proc.stderr.read() or ""
                except Exception:
                    stderr_txt = ""
                for stream in (proc.stdout, proc.stderr):
                    try:
                        if stream is not None:
                            stream.close()
                    except Exception:
                        pass
        ms = (time.monotonic() - t0) * 1000.0
        if stderr_txt.strip():
            self.warnings.append("watch stderr: %s" % stderr_txt.strip()[:200])
        return "\n".join(lines), ms, killed

    def sample_watch(self, spec: str = WATCH_DEFAULT_SPEC) -> tuple:
        """T2 采样：全卡真实利用率/HBM 带宽。返回 ({card_id: fields}, ms)。"""
        text, ms, _killed = self.run_watch(spec)
        cards = parse_watch(text, spec)
        if not cards and text.strip():
            self._fail("watch 输出未解析出任何卡（格式变化？）")
        if self.logger:
            self.logger.debug("T2 watch：%d 卡 %.0fms 读入 %d 行（长驻命令已终止）"
                              % (len(cards), ms, len(text.splitlines())))
        return cards, ms

    # ------------------------------------------------------------------
    def selftest(self) -> dict:
        """启动自测：测三级命令耗时、探测卡数、决定是否需要拉长间隔。"""
        rc, out, err, ms = self._run([self.smi_path, "info"])
        self.timings["info_ms"] = round(ms, 1)
        if rc != 0 or PERM_ERROR_PAT.search(err or "") or not out.strip():
            self.available = False
            self._fail("npu-smi info 不可用 rc=%s err=%s" % (rc, (err or "").strip()[:200]))
            return self.status()

        self.available = True
        table = parse_info_table(out)
        self.card_ids = sorted(table.keys()) or _card_ids_from_text(out)
        if not self.card_ids:
            self.card_ids = self._dev_davinci_ids()
            self.warnings.append("npu-smi info 表格未解析到卡，卡数改用 /dev/davinci* 推断")
        if self.card_count_cfg:
            self.card_ids = list(range(self.card_count_cfg))

        # T2 自测
        if self.watch_enabled and self.card_ids:
            text, ms2, killed = self.run_watch()
            self.timings["watch_ms"] = round(ms2, 1)
            cards = parse_watch(text)
            self.watch_available = bool(cards)
            if not self.watch_available:
                self._fail("watch 未解析出全卡指标（rc/格式问题）")
                self.warnings.append("T2 不可用：真实利用率/HBM 带宽将缺失（null）")
            else:
                self.card_ids = sorted(set(self.card_ids) | set(cards.keys()))
            if killed:
                self.warnings.append("watch 未在超时内自然退出，已 kill（节点无残留）")
        else:
            self.watch_available = False

        # T3 自测（单卡一次）
        if self.card_ids:
            rc3, out3, err3, ms3 = self._run(
                [self.smi_path, "info", "-t", "usages", "-i", str(self.card_ids[0])])
            self.timings["usages_single_ms"] = round(ms3, 1)
            self.usages_available = bool(rc3 == 0 and parse_usages(out3))
            if not self.usages_available:
                self._fail("usages 不可用 rc=%s err=%s" % (rc3, (err3 or "").strip()[:120]))
                self.warnings.append("T3 不可用：AIVector 等长尾字段将缺失（null）")
        else:
            self.usages_available = False

        # 自适应：单次采集耗时应 < 间隔的 10%
        fast_ms = self.timings.get("info_ms") or 0.0
        if fast_ms and fast_ms / 1000.0 > 0.1 * self.fast_interval_s:
            self.suggested_interval_s = round(max(self.fast_interval_s, fast_ms / 100.0), 1)
            self.warnings.append(
                "npu-smi info 耗时 %.0f ms 超过 T1 间隔 %.0fs 的 10%%，建议间隔 ≥ %.1fs"
                % (fast_ms, self.fast_interval_s, self.suggested_interval_s))
        return self.status()

    def _dev_davinci_ids(self) -> list:
        try:
            return sorted(int(n[len("davinci"):]) for n in os.listdir("/dev")
                          if n.startswith("davinci") and n[len("davinci"):].isdigit())
        except Exception:
            return []

    def status(self) -> dict:
        return {
            "available": self.available,
            "watch_available": self.watch_available,
            "usages_available": self.usages_available,
            "card_count": len(self.card_ids) or None,
            "card_ids": list(self.card_ids),
            "timings": dict(self.timings),
            "root": bool(self.uses_root),
            "suggested_interval_s": self.suggested_interval_s,
            "last_error": self.last_error,
            "warnings": list(self.warnings),
            "watch_runs": self.watch_runs,
            "watch_killed": self.watch_terminated,
        }

    # ------------------------------------------------------------------
    def sample_fast(self) -> tuple:
        """T1：`npu-smi info` 全卡一次。返回 ({card_id: {...}}, duration_ms)。"""
        rc, out, err, ms = self._run([self.smi_path, "info"])
        if rc != 0 or not out.strip():
            self.available = False
            self._fail("info rc=%s err=%s" % (rc, (err or "").strip()[:160]))
            return {}, ms
        self.available = True
        cards = parse_info_table(out)
        if not cards:
            self._fail("info 输出未解析出任何卡（表格格式变化？）")
            return {}, ms
        self.card_ids = sorted(cards.keys())
        if self.logger:
            self.logger.debug("T1 npu-smi info：%d 卡 %.0fms" % (len(cards), ms))
        return cards, ms

    def sample_usages(self, card_ids: list) -> tuple:
        """T3：逐卡 `-t usages`。返回 ({card_id: fields}, duration_ms)。"""
        out_map: dict = {}
        t0 = time.monotonic()
        for cid in card_ids:
            rc, text, err, _ = self._run(
                [self.smi_path, "info", "-t", "usages", "-i", str(cid)])
            if rc != 0 or not (text or "").strip():
                self._fail("usages -i %s rc=%s err=%s" % (cid, rc, (err or "").strip()[:120]))
                continue
            fields = parse_usages(text)
            if not fields:
                self._fail("usages -i %s 输出未解析" % cid)
                continue
            out_map[cid] = fields
        dt = (time.monotonic() - t0) * 1000.0
        if self.logger:
            self.logger.debug("T3 usages：%d 卡 %.0fms（%.0fms/卡）"
                              % (len(out_map), dt, dt / max(1, len(card_ids))))
        return out_map, dt

    # ------------------------------------------------------------------
    def _usages_target_cards(self) -> list:
        if not self.card_ids:
            return []
        k = self.usages_cards_per_tick or len(self.card_ids)
        k = min(k, len(self.card_ids))
        picked = [self.card_ids[(self._watch_cursor + i) % len(self.card_ids)]
                  for i in range(k)]
        if k < len(self.card_ids):
            self._watch_cursor = (self._watch_cursor + k) % len(self.card_ids)
        return picked

    def refresh_watch(self) -> dict:
        out_map, _ms = self.sample_watch()
        now = time.monotonic()
        for cid, fields in out_map.items():
            self._watch_cache[cid] = (now, fields)
        self._next_watch_at = now + self.watch_interval_s
        return out_map

    def refresh_usages(self, card_ids: Optional[list] = None) -> dict:
        ids = list(card_ids) if card_ids else self._usages_target_cards()
        if not ids:
            return {}
        out_map, _ms = self.sample_usages(ids)
        now = time.monotonic()
        for cid, fields in out_map.items():
            self._usages_cache[cid] = (now, fields)
        self._next_usages_at = now + self.usages_interval_s
        return out_map

    @staticmethod
    def _cache_get(cache: dict, cid: int, max_age_s: float) -> dict:
        item = cache.get(cid)
        if not item:
            return {}
        ts, fields = item
        if time.monotonic() - ts > max_age_s:
            return {}
        return dict(fields)

    def watch_values(self, cid: int) -> dict:
        return self._cache_get(self._watch_cache, cid, 2 * self.watch_interval_s)

    def usages_values(self, cid: int) -> dict:
        return self._cache_get(self._usages_cache, cid, 2 * self.usages_interval_s)

    # ------------------------------------------------------------------
    def collect(self, *, force_watch: bool = False, force_usages: bool = False,
                ts_ms: Optional[int] = None) -> dict:
        """采一次 hw.sample 载荷（T1 为主，按到期刷新 T2/T3 并合并缓存）。"""
        t0 = time.monotonic()
        fast, _fast_ms = self.sample_fast()
        refreshed_watch: list = []
        if self.available and self.watch_enabled and (
                force_watch or time.monotonic() >= self._next_watch_at):
            refreshed_watch = list(self.refresh_watch().keys())
        if self.available and (force_usages or time.monotonic() >= self._next_usages_at):
            self.refresh_usages()

        if not fast:
            return {"cards": [], "host": self.host.sample(self.buffer_dir), "partial": True,
                    "sample_duration_ms": round((time.monotonic() - t0) * 1000.0, 1),
                    "watch_refreshed": refreshed_watch, "available": False}

        cards: list = []
        missing = 0
        for cid in sorted(fast.keys()):
            f = fast[cid]
            w = self.watch_values(cid)
            u = self.usages_values(cid)
            hbm_used = f.get("hbm_used_mb")
            hbm_total = f.get("hbm_total_mb")
            hbm_pct = None
            if hbm_used is not None and hbm_total:
                hbm_pct = round(100.0 * hbm_used / hbm_total, 2)
            elif w.get("memory_pct") is not None:
                hbm_pct = w.get("memory_pct")
            elif u.get("hbm_usage_rate_pct") is not None:
                hbm_pct = u.get("hbm_usage_rate_pct")

            # 优先级：T2 watch（全卡真实利用率）> T3 usages（长尾）
            aicore = w.get("aicore_pct", u.get("aicore_pct"))
            util = w.get("util_pct", u.get("util_pct"))
            ctrlcpu = w.get("ctrlcpu_pct", u.get("ctrlcpu_pct"))
            hbm_bw = w.get("hbm_bw_pct", u.get("hbm_bw_pct"))
            aivector = u.get("aivector_pct")
            if None in (aicore, util, ctrlcpu, hbm_bw, aivector, hbm_pct):
                missing += 1
            cards.append(card_record(
                card_id=cid,
                npu_id=f.get("npu_id", cid),
                chip_id=u.get("chip_id", f.get("chip_id")),
                health=f.get("health"),
                bus_id=f.get("bus_id"),
                # 表格里的 aicore 列恒 0，真实值只来自 T2/T3（取不到 → null）
                aicore_pct=aicore,
                util_pct=util,
                aivector_pct=aivector,
                hbm_bw_pct=hbm_bw,
                ctrlcpu_pct=ctrlcpu,
                hbm_used_mb=hbm_used,
                hbm_total_mb=hbm_total,
                temp_celsius=f.get("temp_celsius"),
                power_watts=f.get("power_watts"),
                freq_mhz=None,
            ))
        host = self.host.sample(self.buffer_dir)
        duration_ms = round((time.monotonic() - t0) * 1000.0, 1)
        if self.logger:
            self.logger.debug(
                "hw 采样：%d 卡 partial=%s 缺字段卡数=%d 耗时=%.0fms 本tick刷新=%s "
                "（T2缓存 %d 卡 / T3缓存 %d 卡）"
                % (len(cards), bool(missing), missing, duration_ms, refreshed_watch,
                   len(self._watch_cache), len(self._usages_cache)))
        return {
            "cards": cards,
            "host": host,
            # partial = 本次采样存在缺失字段（T2/T3 未覆盖或调用失败），缺失项为 null
            "partial": bool(missing),
            "sample_duration_ms": duration_ms,
            "watch_refreshed": refreshed_watch,
            "available": True,
        }

    # ------------------------------------------------------------------
    def accelerator_info(self) -> dict:
        """加速器静态信息（sys.snapshot 用）：型号 / 卡数 / 单卡 HBM。"""
        info = {"vendor": "Huawei", "model": None, "soc": "ascend910b",
                "count": len(self.card_ids) or None, "hbm_total_mb_per_card": None,
                "npu_smi_path": self.smi_path}
        rc, out, _err, _ms = self._run([self.smi_path, "info"])
        if rc == 0 and out.strip():
            cards = parse_info_table(out)
            names = [c.get("name") for c in cards.values() if c.get("name")]
            if names:
                info["model"] = names[0] if names[0].lower().startswith("ascend") \
                    else "Ascend %s" % names[0]
            totals = [c.get("hbm_total_mb") for c in cards.values()
                      if c.get("hbm_total_mb")]
            if totals:
                info["hbm_total_mb_per_card"] = totals[0]
            info["count"] = len(cards) or info["count"]
        return info

    def board_info(self) -> dict:
        """`npu-smi info -t board -i 0` 的静态字段（驱动/固件/卡序列号）。"""
        if not self.card_ids:
            return {}
        rc, out, _err, _ms = self._run(
            [self.smi_path, "info", "-t", "board", "-i", str(self.card_ids[0])])
        if rc != 0 or not out.strip():
            return {}
        fields: dict = {}
        for key, name in (("Serial Number", "card_serial"),
                          ("Software Version", "driver_version"),
                          ("Firmware Version", "firmware_version"),
                          ("Product Name", "product_name"),
                          ("PCIe Bus Info", "pcie_bus_info")):
            for line in out.splitlines():
                if key in line:
                    _, _, val = line.partition(":")
                    val = val.strip()
                    if val and val.upper() != "NA":
                        fields[name] = val
        return fields

    def topo_info(self) -> Optional[str]:
        """`npu-smi info -t topo`（T0 静态快照素材，取不到返回 None）。"""
        rc, out, _err, _ms = self._run([self.smi_path, "info", "-t", "topo"], timeout_s=10.0)
        return out.strip() if rc == 0 and out.strip() else None
