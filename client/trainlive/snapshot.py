"""系统配置快照 `sys.snapshot` 采集（docs/02 §2.6 + 契约 F2/F3）。

每 run 发一次，此后每 6 小时或关键项变化时重发。全部来自 `/proc`、`/etc`、
`npu-smi -t board`；取不到的字段给 `null` 并进 `collection.warnings`，**绝不瞎猜**。

驱动版本代理值：CP0 上 `/usr/local/Ascend/driver/version.info` **不存在**
（driver 目录是宿主只读 bind mount），因此用 `npu-smi info -t board` 的
`Software Version`（25.5.1）+ `Firmware Version`（7.8.0.6.201）作代理（cp0-recon §7.4）。
"""

from __future__ import annotations

import os
import platform
import re
import socket
import sys
import time
from typing import Any, Optional

from .util import read_text, safe_float


def _first_match(text: Optional[str], pattern: str) -> Optional[str]:
    if not text:
        return None
    m = re.search(pattern, text, re.MULTILINE)
    return m.group(1).strip() if m else None


def os_release(root: str = "/") -> dict:
    txt = read_text(os.path.join(root, "etc/os-release"))
    pretty = _first_match(txt, r'^PRETTY_NAME="?([^"\n]+)"?')
    version = _first_match(txt, r'^VERSION="?([^"\n]+)"?')
    name = _first_match(txt, r'^NAME="?([^"\n]+)"?')
    out = {"os": pretty or (("%s %s" % (name, version)).strip() if name else None)}
    return out


def cpu_info(root: str = "/") -> dict:
    txt = read_text(os.path.join(root, "proc/cpuinfo"), limit=1 << 20)
    model = None
    cores = None
    if txt:
        model = _first_match(txt, r"^(?:model name|Model|Hardware|CPU part)\s*:\s*(.+)$")
    try:
        cores = os.cpu_count()
    except Exception:
        cores = None
    return {"cpu_model": model, "cpu_cores": cores}


def mem_total_mb(root: str = "/") -> Optional[float]:
    txt = read_text(os.path.join(root, "proc/meminfo"))
    if not txt:
        return None
    m = re.search(r"^MemTotal:\s+(\d+)", txt, re.MULTILINE)
    return round(int(m.group(1)) / 1024.0, 1) if m else None


def timezone_name() -> Optional[str]:
    try:
        link = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in link:
            return link.split("zoneinfo/", 1)[1]
    except Exception:
        pass
    try:
        return time.tzname[0] if time.tzname else None
    except Exception:
        return None


def containerized(root: str = "/") -> dict:
    runtime = None
    cid = None
    is_ctr = False
    if os.path.exists(os.path.join(root, ".dockerenv")):
        is_ctr, runtime = True, "docker"
    cg = read_text(os.path.join(root, "proc/1/cgroup"), limit=65536)
    if cg:
        if "kubepods" in cg or "kubepods.slice" in cg:
            is_ctr, runtime = True, "containerd/k8s"
        elif "docker" in cg:
            is_ctr, runtime = True, "docker"
        m = re.search(r"cri-containerd[-:]([0-9a-f]{12,})", cg) or \
            re.search(r"docker[-/]([0-9a-f]{12,})", cg)
        if m:
            cid = m.group(1)[:12]
    return {"containerized": is_ctr, "container_runtime": runtime,
            "container_id_short": cid}


def cann_version(root: str = "/") -> dict:
    """CANN 版本：CP0 实测 `Ascend-cann-toolkit 9.1.0`（§7.4）。"""
    paths = [
        "usr/local/Ascend/ascend-toolkit/latest/aarch64-linux/ascend_toolkit_install.info",
        "usr/local/Ascend/ascend-toolkit/latest/ascend_toolkit_install.info",
        "usr/local/Ascend/ascend-toolkit/latest/version.cfg",
        "usr/local/Ascend/cann-9.1.0/version.info",
    ]
    for rel in paths:
        txt = read_text(os.path.join(root, rel))
        if not txt:
            continue
        ver = _first_match(txt, r"^version\s*=\s*(\S+)") or \
            _first_match(txt, r"^version=(\S+)")
        if ver:
            return {"cann_version": ver,
                    "cann_path": os.path.dirname(os.path.join(root, rel))}
    return {"cann_version": None, "cann_path": None}


def package_version(name: str) -> Optional[str]:
    """用 importlib.metadata 读版本（**不 import torch**，零副作用）。"""
    try:
        from importlib import metadata
        return metadata.version(name)
    except Exception:
        return None


def nics(root: str = "/") -> list:
    """数据面网卡（name/mtu/ipv4/role）。取不到就少给字段，不编造。"""
    names = []
    txt = read_text(os.path.join(root, "proc/net/dev"), limit=65536)
    if txt:
        for line in txt.splitlines()[2:]:
            if ":" not in line:
                continue
            name = line.split(":", 1)[0].strip()
            if name and name != "lo":
                names.append(name)
    ips = []
    trie = read_text(os.path.join(root, "proc/net/fib_trie"), limit=1 << 20)
    if trie:
        cur = None
        for line in trie.splitlines():
            m = re.search(r"\|\s*--\s*(\d+\.\d+\.\d+\.\d+)\s*$", line)
            if m:
                cur = m.group(1)
                continue
            if "host LOCAL" in line and cur and cur not in ips:
                ips.append(cur)
    out = []
    for i, name in enumerate(names):
        out.append({"name": name, "mtu": None, "speed_mbps": None,
                    "ipv4": [ips[i]] if i < len(ips) else [],
                    "role": "data" if i == 0 else None})
    return out


def mounts(paths: Optional[list] = None, root: str = "/") -> list:
    """按需给出挂载点的 fstype / 容量（决定归档模式的关键证据）。"""
    wanted = paths or ["/", "/home", "/share", "/tmp", "/dev/shm"]
    table = []
    txt = read_text(os.path.join(root, "proc/mounts") if root != "/" else "/proc/mounts",
                    limit=1 << 20)
    entries = []
    if txt:
        for line in txt.splitlines():
            parts = line.split()
            if len(parts) >= 3:
                entries.append((parts[1], parts[2], parts[0]))
    for p in wanted:
        real = os.path.realpath(p) if root == "/" else p
        hit = None
        for mp, fs, src in entries:
            if real == mp or real.startswith(mp.rstrip("/") + "/"):
                if hit is None or len(mp) > len(hit[0]):
                    hit = (mp, fs, src)
        if not hit:
            continue
        size = free = None
        try:
            if root == "/":
                st = os.statvfs(p)
                size = st.f_blocks * st.f_frsize
                free = st.f_bavail * st.f_frsize
        except Exception:
            pass
        table.append({"path": p, "fstype": hit[1], "size_bytes": size,
                      "free_bytes": free})
    return table


def collect_snapshot(*, node_id: str, identity: Any = None, collector: Any = None,
                     config_summary: Optional[dict] = None, root: str = "/",
                     card_count: Optional[int] = None, warnings: Optional[list] = None,
                     hostname: Optional[str] = None, pod_ip: Optional[str] = None) -> dict:
    """采集一份 sys.snapshot 载荷（不含 seq/ts，由 records.sys_snapshot 补）。"""
    t0 = time.monotonic()
    warns = list(warnings or [])
    osr = os_release(root)
    cpu = cpu_info(root)
    ctr = containerized(root)
    cann = cann_version(root)

    accel = {"vendor": "Huawei", "model": None, "soc": "ascend910b",
             "count": card_count, "hbm_total_mb_per_card": None, "npu_smi_path": None}
    if accel["count"] is None:
        # 无 npu-smi（如 --no-hw）时用 /dev/davinci* 数卡：这是**真实证据**，不是猜
        try:
            ids = [int(n[len("davinci"):]) for n in os.listdir(os.path.join(root, "dev"))
                   if n.startswith("davinci") and n[len("davinci"):].isdigit()]
            if ids:
                accel["count"] = len(ids)
                warns.append("accelerator.count 由 /dev/davinci* 推断（%d 张）" % len(ids))
        except Exception:
            pass
    if collector is not None:
        try:
            info = collector.accelerator_info()
            for k, v in info.items():
                if v is not None:
                    accel[k] = v
        except Exception as exc:                          # noqa: BLE001
            warns.append("accelerator_info 失败: %s" % type(exc).__name__)

    board = {}
    if collector is not None:
        try:
            board = collector.board_info()
        except Exception:
            board = {}
    if not accel.get("model"):
        warns.append("npu 型号取不到（npu-smi 不可用？）")

    py = platform.python_version()
    software = {
        "driver_version": board.get("driver_version"),
        "firmware_version": board.get("firmware_version"),
        "cann_version": cann.get("cann_version"),
        "cann_path": cann.get("cann_path"),
        "python": py,
        "torch": package_version("torch"),
        "torch_npu": package_version("torch_npu") or package_version("torch-npu"),
        "transformers": package_version("transformers"),
        "accelerate": package_version("accelerate"),
        "mindspeed_mm_commit": None,
    }
    if software["driver_version"] is None:
        warns.append("driver version.info 不存在，driver_version 置 null（CP0 实测如此）")

    hostname = hostname or socket.gethostname()
    topo = {
        "nodes": 1,
        "cards_per_node": accel.get("count"),
        "parallel": {
            "fully_shard_parallel_size": (config_summary or {}).get(
                "fully_shard_parallel_size"),
            "ulysses_parallel_size": (config_summary or {}).get("ulysses_parallel_size"),
            "expert_parallel_size": (config_summary or {}).get("expert_parallel_size"),
        },
        "rank_map": [],
    }
    n = int(accel.get("count") or 0)
    for i in range(n):
        topo["rank_map"].append({"global_rank": i, "node_id": node_id,
                                 "local_rank": i, "npu_id": i})

    host = {
        "hostname": hostname,
        "os": osr.get("os"),
        "kernel": platform.release(),
        "arch": platform.machine(),
        "cpu_model": cpu.get("cpu_model"),
        "cpu_cores": cpu.get("cpu_cores"),
        "mem_total_mb": mem_total_mb(root),
        "timezone": timezone_name(),
        "containerized": ctr.get("containerized"),
        "container_runtime": ctr.get("container_runtime"),
        "container_id_short": ctr.get("container_id_short"),
    }
    collection = {
        "duration_ms": round((time.monotonic() - t0) * 1000.0, 1),
        "warnings": warns,
        "node_id_source": getattr(identity, "source", None),
        "evidence": identity.evidence() if identity is not None else None,
        "pod_ip": pod_ip if pod_ip is not None else getattr(identity, "pod_ip", None),
        "python_executable": sys.executable,
    }
    return {"host": host, "accelerator": accel, "software": software,
            "nics": nics(root), "mounts": mounts(root=root), "topology": topo,
            "collection": collection}
