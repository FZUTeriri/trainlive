"""节点身份（docs/03 F1 冻结修正）。

规则（顺序固定，测试会断言）：
1. **显式** `--node` / `TRAINLIVE_NODE_ID` 优先；
2. 否则读运维一次性写入的 `/etc/trainlive/node_id`；
3. 否则 `/sys/class/dmi/id/product_serial`（物理机级、Pod 重建不变）；
4. 否则 `/proc/sys/kernel/hostname` 规范化。

**严禁**把下列值当节点主键（已实机验证会撞键/会变）：
- `/etc/machine-id`：CP0 与 NPU1 **完全相同**（镜像烘焙值）；
- Pod 名（含 ReplicaSet 哈希，重建即变）、Pod IP（重建即变）、PCIe bus-id。

同时上报 `dmi_serial` / `boot_id` / `hostname` / `pod_ip` 作为佐证字段。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Optional

MAX_NODE_ID_LEN = 32
_INVALID = re.compile(r"[^a-z0-9-]+")
_DASHES = re.compile(r"-{2,}")

# 明确声明「禁止用于身份」的文件路径：写在这里是为了让测试可以断言它**只**出现在注释/黑名单里，
# 而不会被当作身份来源读取。resolve() 不会打开它。
FORBIDDEN_IDENTITY_SOURCES = (
    "/etc/machine-id",
    "/var/lib/dbus/machine-id",
)


def normalize_node_id(raw: Optional[str]) -> Optional[str]:
    """小写、非法字符→`-`、压缩连字符、截断 32 字符（docs/02 §4.7 规则 3）。"""
    if raw is None:
        return None
    s = str(raw).strip().lower()
    if not s:
        return None
    s = _INVALID.sub("-", s)
    s = _DASHES.sub("-", s).strip("-")
    if not s:
        return None
    return s[:MAX_NODE_ID_LEN]


def _read(root: str, rel: str) -> Optional[str]:
    try:
        with open(os.path.join(root, rel), "r", encoding="utf-8", errors="replace") as fh:
            val = fh.read(4096).strip()
        return val or None
    except Exception:
        return None


def pod_ip(root: str = "/") -> Optional[str]:
    """Pod IP：仅作排障字段（绝不用于身份）。优先 /proc/net/fib_trie，避免起子进程。"""
    txt = _read(root, "proc/net/fib_trie")
    if not txt:
        return None
    cur = None
    for line in txt.splitlines():
        m = re.search(r"\|\s*--\s*(\d+\.\d+\.\d+\.\d+)\s*$", line)
        if m:
            cur = m.group(1)
            continue
        if "host LOCAL" in line and cur:
            return cur
    return None


@dataclass
class NodeIdentity:
    node_id: str
    source: str                    # explicit|file|product_serial|hostname|fallback
    dmi_serial: Optional[str] = None
    board_serial: Optional[str] = None
    product_uuid: Optional[str] = None
    boot_id: Optional[str] = None
    hostname: Optional[str] = None
    pod_ip: Optional[str] = None

    def evidence(self) -> dict:
        """上报用的佐证字段（不含任何禁止项）。

        实测（cp0-recon §7.7）：`product_serial` / `board_serial` / `product_uuid`
        三次读取完全一致 → 可作身份锚点；`boot_id` 仅作"运行实例 ID"。
        """
        return {
            "dmi_serial": self.dmi_serial,
            "board_serial": self.board_serial,
            "product_uuid": self.product_uuid,
            "boot_id": self.boot_id,
            "hostname": self.hostname,
            "pod_ip": self.pod_ip,
        }


def resolve(explicit: Optional[str] = None, root: str = "/",
            env: Optional[dict] = None) -> NodeIdentity:
    """解析节点身份。任何异常都不抛出（返回 fallback）。"""
    env = os.environ if env is None else env

    dmi = _read(root, "sys/class/dmi/id/product_serial")
    board = _read(root, "sys/class/dmi/id/board_serial")
    puuid = _read(root, "sys/class/dmi/id/product_uuid")
    boot = _read(root, "proc/sys/kernel/random/boot_id")
    host = _read(root, "proc/sys/kernel/hostname") or _read(root, "etc/hostname")
    ip = pod_ip(root)

    candidate = explicit or env.get("TRAINLIVE_NODE_ID") or env.get("NODE_ID")
    source = "explicit"
    if not candidate:
        # /etc/trainlive/node_id 是运维一次性写入的**显式配置**（docs/02 §4.7 规则 2）
        candidate = _read(root, "etc/trainlive/node_id")
        source = "file"
    if not candidate:
        candidate = dmi
        source = "product_serial"
    if not candidate:
        candidate = host
        source = "hostname"

    nid = normalize_node_id(candidate)
    if not nid:
        nid, source = "node-unknown", "fallback"

    return NodeIdentity(node_id=nid, source=source, dmi_serial=dmi, board_serial=board,
                        product_uuid=puuid, boot_id=boot, hostname=host, pod_ip=ip)
