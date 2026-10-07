"""F13：checkpoint 完成判据（**只看目录存在是错的**）+ 清单/存储判定。"""

from __future__ import annotations

import os

import pytest

from trainlive import assets as A


def _make_ckpt(save_root, step, *, shards=128, metadata=True, tracker=None):
    d = os.path.join(save_root, "iter_%07d" % step)
    os.makedirs(d, exist_ok=True)
    if metadata:
        with open(os.path.join(d, ".metadata"), "w") as fh:
            fh.write("meta")
    for i in range(shards):
        with open(os.path.join(d, "__%d_%d.distcp" % (i % 8, i // 8)), "w") as fh:
            fh.write("x" * 32)
    if tracker is not None:
        with open(os.path.join(save_root, "latest_checkpointed_iteration.txt"),
                  "w") as fh:
            fh.write(str(tracker))
    return d


def test_complete_checkpoint_is_ready(tmp_path):
    root = str(tmp_path / "save_path")
    os.makedirs(root)
    _make_ckpt(root, 30, tracker=30)
    st = A.checkpoint_ready(root, 30)
    assert st["ready"] is True, st["reasons"]
    assert st["metadata_exists"] is True
    assert st["shard_count"] == 128
    assert st["tracker_iter"] == 30


def test_tracker_behind_is_not_ready(tmp_path):
    """真实场景：目录建好了但 tracker 还在上一个 iter（写了一半）。"""
    root = str(tmp_path / "save_path")
    os.makedirs(root)
    _make_ckpt(root, 30, tracker=20)
    st = A.checkpoint_ready(root, 30)
    assert st["ready"] is False
    assert any("tracker_not_advanced" in r for r in st["reasons"])


def test_missing_metadata_is_not_ready(tmp_path):
    root = str(tmp_path / "save_path")
    os.makedirs(root)
    _make_ckpt(root, 30, metadata=False, tracker=30)
    st = A.checkpoint_ready(root, 30)
    assert st["ready"] is False and "metadata_missing" in st["reasons"]


def test_incomplete_shards_not_ready(tmp_path):
    root = str(tmp_path / "save_path")
    os.makedirs(root)
    _make_ckpt(root, 30, shards=100, tracker=30)
    st = A.checkpoint_ready(root, 30)
    assert st["ready"] is False
    assert any("shards_incomplete" in r for r in st["reasons"])


def test_missing_dir_not_ready(tmp_path):
    root = str(tmp_path / "save_path")
    os.makedirs(root)
    st = A.checkpoint_ready(root, 42)
    assert st["ready"] is False and "checkpoint_dir_missing" in st["reasons"]


def test_no_success_marker_is_needed(tmp_path):
    """实测：CP0 的 9 个 iter 目录**没有** `_SUCCESS`（F13）。"""
    root = str(tmp_path / "save_path")
    os.makedirs(root)
    d = _make_ckpt(root, 100, tracker=100)
    assert not os.path.exists(os.path.join(d, "_SUCCESS"))
    assert A.checkpoint_ready(root, 100)["ready"] is True


def test_step_dir_naming_and_fallback(tmp_path):
    root = str(tmp_path / "save_path")
    os.makedirs(root)
    _make_ckpt(root, 809, tracker=809)
    assert os.path.basename(A.checkpoint_dir_for(root, 809)) == "iter_0000809"
    # 非标准命名也能兜底匹配
    alt = os.path.join(root, "iter_809")
    os.makedirs(alt, exist_ok=True)
    assert A.checkpoint_dir_for(root, 809) is not None
    assert A.checkpoint_dir_for(root, 999) is None


# ---------------------------------------------------------------------------
# 清单 / 存储判定
# ---------------------------------------------------------------------------

def test_dir_manifest_is_deterministic_and_sensitive(tmp_path):
    d = tmp_path / "ckpt"
    d.mkdir()
    (d / "a.bin").write_bytes(b"a" * 10)
    (d / "b.bin").write_bytes(b"b" * 20)
    m1 = A.dir_manifest(str(d))
    m2 = A.dir_manifest(str(d))
    assert m1["file_count"] == 2 and m1["size_bytes"] == 30
    assert m1["largest_file_bytes"] == 20
    assert m1["manifest_sha256"] == m2["manifest_sha256"]
    assert m1["partial"] is False
    (d / "c.bin").write_bytes(b"c")
    m3 = A.dir_manifest(str(d))
    assert m3["manifest_sha256"] != m1["manifest_sha256"]
    assert m3["file_count"] == 3


def test_dir_manifest_limits_entries(tmp_path):
    d = tmp_path / "many"
    d.mkdir()
    for i in range(50):
        (d / ("f%03d" % i)).write_bytes(b"x")
    m = A.dir_manifest(str(d), max_entries=10)
    assert m["file_count"] == 10 and m["partial"] is True


def test_dir_manifest_missing_path(tmp_path):
    m = A.dir_manifest(str(tmp_path / "nope"))
    assert m["exists"] is False and m["file_count"] is None


def _fake_mounts(tmp_path, lines):
    root = tmp_path / "fakeroot"
    (root / "proc").mkdir(parents=True, exist_ok=True)
    (root / "proc/mounts").write_text("\n".join(lines) + "\n")
    return str(root)


def test_classify_storage_shape_has_node_id_f17(tmp_path):
    """F17：location 必须是结构化 dict，且 node_id/storage 都是字符串。"""
    root = _fake_mounts(tmp_path, [
        "overlay / overlay rw 0 0",
        "172.16.8.100:/AI_space/ai-storage/ai-prod/platform/hzl_train/home-train-cp0 "
        "/home nfs4 rw,hard 0 0",
    ])
    loc = A.classify_storage("/home/finetune_qwen3_6_35B_4x/save_path/chemcot",
                             node_id="cp0", root=root)
    assert loc["node_id"] == "cp0"
    assert loc["storage"] == "nfs"
    assert loc["server"] == "172.16.8.100"
    assert loc["export"] == ("/AI_space/ai-storage/ai-prod/platform/hzl_train/"
                             "home-train-cp0")
    assert loc["mount_point"] == "/home"
    assert loc["fstype"] == "nfs4"
    assert loc["real_path"].endswith("chemcot")


@pytest.mark.parametrize("fstype,source,expected", [
    ("nfs4", "172.16.8.100:/AI_space/x", "nfs"),
    ("ext4", "/dev/sda1", "host-disk"),
    ("xfs", "/dev/nvme0n1p1", "host-disk"),
    ("overlay", "overlay", "container-local-disk"),
    ("tmpfs", "tmpfs", "tmpfs"),
    ("none", "/host/path", "bind"),
])
def test_classify_storage_word_list(tmp_path, fstype, source, expected):
    root = _fake_mounts(tmp_path, ["%s /data %s rw 0 0" % (source, fstype)])
    loc = A.classify_storage("/data/ckpt", node_id="cp0", root=root)
    assert loc["storage"] == expected
    assert loc["node_id"] == "cp0"
    assert isinstance(loc["storage"], str)


def test_classify_storage_root_overlay_is_container_local(tmp_path):
    """根挂载 "/" 的 overlay 必须识别为 container-local-disk（前缀匹配曾写成 "//"）。"""
    root = _fake_mounts(tmp_path, ["overlay / overlay rw 0 0"])
    loc = A.classify_storage("/tmp/tlverify/save_path/iter_0000006", node_id="cp0",
                             root=root)
    assert loc["storage"] == "container-local-disk"
    assert loc["mount_point"] == "/"


def test_classify_storage_unknown_when_no_mounts(tmp_path):
    root = _fake_mounts(tmp_path, [])
    loc = A.classify_storage("/nowhere/x", node_id="cp0", root=root)
    assert loc["node_id"] == "cp0" and loc["storage"] == "unknown"


def test_register_checkpoint_fields_bundle(tmp_path):
    root = str(tmp_path / "save_path")
    os.makedirs(root)
    _make_ckpt(root, 7, tracker=7)
    info = A.register_checkpoint_fields(root, 7, node_id="cp0")
    assert info["ready"] is True
    assert info["name"] == "iter_0000007"
    assert info["file_count"] == 129
    assert info["format"] == "dcp"
    assert info["manifest_sha256"]
    assert info["location"]["storage"]
    assert info["location"]["node_id"] == "cp0"        # F17


def test_tracker_reader_tolerates_junk(tmp_path):
    root = tmp_path / "s"
    root.mkdir()
    (root / A.TRACKER_NAME).write_text("not-a-number")
    assert A.tracker_iteration(str(root)) is None
    (root / A.TRACKER_NAME).write_text("809")
    assert A.tracker_iteration(str(root)) == 809
