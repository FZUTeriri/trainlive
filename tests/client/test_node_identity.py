"""节点身份（F1）：显式优先、product_serial 兜底，**严禁 machine-id / Pod 名 / Pod IP**。"""

from __future__ import annotations

import builtins
import os

import pytest

from trainlive import node_identity as NI


def _mkroot(tmp_path, **files) -> str:
    """造一个假根目录：files 形如 machine_id=..., product_serial=..."""
    root = tmp_path / "root"
    mapping = {
        "machine_id": "etc/machine-id",
        "dbus_machine_id": "var/lib/dbus/machine-id",
        "product_serial": "sys/class/dmi/id/product_serial",
        "board_serial": "sys/class/dmi/id/board_serial",
        "product_uuid": "sys/class/dmi/id/product_uuid",
        "boot_id": "proc/sys/kernel/random/boot_id",
        "hostname": "proc/sys/kernel/hostname",
        "node_id_file": "etc/trainlive/node_id",
        "fib_trie": "proc/net/fib_trie",
    }
    for key, value in files.items():
        rel = mapping.get(key)
        if rel is None:
            continue
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(value)
    (root / "etc").mkdir(parents=True, exist_ok=True)
    return str(root)


# 真机实测值（cp0-recon §2.1/§7.7）：CP0 与 NPU1 的 machine-id **完全相同**
MACHINE_ID_SAME = "1315879fc6504e6a9eae7da4b7bfe7dd"
CP0_SERIAL = "210619JSKUX2RB000004"
POD_NAME = "mindspeed-cp0-d86b8797c-qkqqc"
BOOT_ID = "811d4e24-814a-469f-921b-156c4ec29438"


def test_explicit_node_wins(tmp_path):
    root = _mkroot(tmp_path, product_serial=CP0_SERIAL, hostname=POD_NAME,
                   machine_id=MACHINE_ID_SAME, node_id_file="from-file")
    ident = NI.resolve("cp0", root=root)
    assert ident.node_id == "cp0" and ident.source == "explicit"


def test_env_node_id_used_when_no_explicit(tmp_path):
    root = _mkroot(tmp_path, product_serial=CP0_SERIAL)
    ident = NI.resolve(None, root=root, env={"TRAINLIVE_NODE_ID": "cp0-n2"})
    assert ident.node_id == "cp0-n2" and ident.source == "explicit"


def test_ops_file_then_product_serial_then_hostname(tmp_path):
    root = _mkroot(tmp_path, node_id_file="cp0-file", product_serial=CP0_SERIAL,
                   hostname=POD_NAME)
    assert NI.resolve(None, root=root).node_id == "cp0-file"
    root2 = _mkroot(tmp_path / "b", product_serial=CP0_SERIAL, hostname=POD_NAME)
    ident2 = NI.resolve(None, root=root2)
    assert ident2.node_id == "210619jskux2rb000004" and ident2.source == "product_serial"
    root3 = _mkroot(tmp_path / "c", hostname=POD_NAME)
    ident3 = NI.resolve(None, root=root3)
    assert ident3.source == "hostname" and "mindspeed-cp0" in ident3.node_id


def test_machine_id_is_never_used(tmp_path, monkeypatch):
    """机器上**只有** machine-id（且 CP0/NPU1 相同）→ 绝不能拿它当节点标识。"""
    root = _mkroot(tmp_path, machine_id=MACHINE_ID_SAME)
    ident = NI.resolve(None, root=root)
    assert ident.node_id == "node-unknown"
    assert MACHINE_ID_SAME[:12] not in ident.node_id


def test_machine_id_file_is_never_opened(tmp_path):
    """用 open() 记录证明 resolve() 根本没碰 machine-id 文件。"""
    root = _mkroot(tmp_path, machine_id=MACHINE_ID_SAME, product_serial=CP0_SERIAL,
                   hostname=POD_NAME, boot_id=BOOT_ID)
    opened = []
    real_open = builtins.open

    def spy(file, *a, **kw):
        opened.append(str(file))
        return real_open(file, *a, **kw)

    builtins.open = spy
    try:
        NI.resolve(None, root=root)
    finally:
        builtins.open = real_open
    assert not [p for p in opened if "machine-id" in p], \
        "resolve() 绝不读取 /etc/machine-id"
    assert any("product_serial" in p for p in opened)


def test_pod_name_not_used_when_serial_available(tmp_path):
    """Pod 名含 ReplicaSet 哈希、重建即变；有 product_serial 时不得用它。"""
    root = _mkroot(tmp_path, product_serial=CP0_SERIAL, hostname=POD_NAME)
    ident = NI.resolve(None, root=root)
    assert "d86b8797c" not in ident.node_id
    # Pod 名只作为佐证字段保留（便于排障）
    assert ident.hostname == POD_NAME


def test_evidence_fields_present(tmp_path):
    root = _mkroot(tmp_path, product_serial=CP0_SERIAL, hostname=POD_NAME,
                   boot_id=BOOT_ID, board_serial="10259A879292",
                   product_uuid="9e766523-2ca7-91fa-f011-b1c61c178ba4",
                   fib_trie="   |-- 10.254.83.213\n      /32 host LOCAL\n")
    ident = NI.resolve(None, root=root)
    ev = ident.evidence()
    assert ev["dmi_serial"] == CP0_SERIAL
    assert ev["boot_id"] == BOOT_ID
    assert ev["hostname"] == POD_NAME
    assert ev["board_serial"] == "10259A879292"
    assert ev["product_uuid"].startswith("9e766523")
    assert ev["pod_ip"] == "10.254.83.213"


def test_normalize_rules():
    assert NI.normalize_node_id("CP0") == "cp0"
    assert NI.normalize_node_id("  Node_1 ") == "node-1"
    assert NI.normalize_node_id("a" * 40) == "a" * 32
    assert NI.normalize_node_id("!!!") is None
    assert NI.normalize_node_id(None) is None
    assert NI.normalize_node_id("210619JSKUX2RB000004") == "210619jskux2rb000004"


def test_forbidden_sources_declared():
    """禁止项必须显式写进代码（可被审计），而不是"忘了"。"""
    joined = " ".join(NI.FORBIDDEN_IDENTITY_SOURCES)
    assert "machine-id" in joined
