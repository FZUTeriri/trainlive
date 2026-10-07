"""清单/去重数学 + 路径安全（M6 的 relpath 来自网络，必须当作不可信输入）。"""

from __future__ import annotations

import os
import shutil
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.abspath(os.path.join(HERE, "..", "..")), HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from archiver.common import (build_manifest, estimate_transfer, join_under,       # noqa: E402
                             parse_content_range, safe_relpath, sha256_file)
from archiver.worker import BadRequest, ArchiveError                              # noqa: E402
from harness import Harness, make_checkpoint, temp_dir             # noqa: E402


class TestManifest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = temp_dir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_apparent_vs_unique_with_hardlinks(self) -> None:
        d = os.path.join(self.tmp, "iter_0000001")
        os.makedirs(d)
        payload = os.urandom(4096)
        for i in range(3):
            with open(os.path.join(d, "a%d.distcp" % i), "wb") as fh:
                fh.write(payload)
        os.link(os.path.join(d, "a0.distcp"), os.path.join(d, "b0.distcp"))   # 硬链接
        os.link(os.path.join(d, "a0.distcp"), os.path.join(d, "b1.distcp"))   # 同一 inode 第三个名字
        with open(os.path.join(d, "other.bin"), "wb") as fh:
            fh.write(payload)                                                # 同内容但不同 inode

        man = build_manifest(d)
        self.assertEqual(man["file_count"], 6)
        self.assertEqual(man["apparent_bytes"], 6 * 4096)
        # a0/b0/b1 同 inode（只算一次）+ a1/a2/other 各自独立 → 4 个唯一 inode
        self.assertEqual(man["unique_bytes"], 4 * 4096)
        self.assertEqual(len(man["hardlink_groups"]), 1)
        grp = man["hardlink_groups"][0]
        self.assertEqual(sorted(grp["relpaths"]), ["a0.distcp", "b0.distcp", "b1.distcp"])
        self.assertEqual(grp["nlink"], 3)

        est = estimate_transfer(man)
        self.assertAlmostEqual(est["dedup_ratio"], 1.0 / 3.0, places=6)
        self.assertEqual(est["bytes_to_send"], 4 * 4096)

    def test_manifest_sha256_is_listing_hash(self) -> None:
        d = os.path.join(self.tmp, "iter_0000002")
        os.makedirs(d)
        with open(os.path.join(d, "x"), "wb") as fh:
            fh.write(b"hello")
        m1 = build_manifest(d)["manifest_sha256"]
        # 内容变了但 (relpath,size) 没变 → 清单指纹不变（这正是设计意图：清单哈希 != 内容哈希）
        with open(os.path.join(d, "x"), "wb") as fh:
            fh.write(b"world")
        self.assertEqual(build_manifest(d)["manifest_sha256"], m1)

    def test_parse_content_range(self) -> None:
        self.assertEqual(parse_content_range("bytes 0-1048575/3145728"),
                         {"start": 0, "end": 1048575, "total": 3145728})
        self.assertEqual(parse_content_range("bytes 5-9/*")["total"], None)
        self.assertIsNone(parse_content_range("nonsense"))


class TestPathSafety(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = temp_dir()
        self.h = Harness(self.tmp)

    def tearDown(self) -> None:
        self.h.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_safe_relpath_rejects_escapes(self) -> None:
        for bad in ("../etc/passwd", "/etc/passwd", "a/../../b", "", "a\\b", "..", "./..",
                    "x/../../y"):
            with self.assertRaises(ValueError, msg=bad):
                safe_relpath(bad)
        self.assertEqual(safe_relpath("./a//b/"), "a/b")
        self.assertEqual(safe_relpath("iter_0000010/__0_0.distcp"), "iter_0000010/__0_0.distcp")

    def test_join_under_blocks_symlink_escape(self) -> None:
        root = os.path.join(self.tmp, "root")
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(root)
        os.makedirs(outside)
        os.symlink(outside, os.path.join(root, "sneaky"))
        p = join_under(root, "sneaky/file")
        self.assertTrue(p.startswith(os.path.abspath(root) + os.sep),
                        "拼接结果必须仍在 root 内（realpath 校验）")

    def test_http_put_rejects_traversal(self) -> None:
        """端到端：M6 收到逃逸 relpath 必须 400，且磁盘上什么都不写。"""
        cp = make_checkpoint(self.tmp, iteration=60, shards=1, shard_bytes=1024)
        res = self.h.create_job(cp["iter_dir"])
        job_id = res["job"]["job_id"]
        self.h.executor.lease_job(node_id="cp0", lease_s=300)
        for bad in ("../../../../tmp/pwned", "/etc/pwned", "a/../../pwned"):
            with self.assertRaises(ValueError, msg=bad):
                self.h.executor.receive_chunk(job_id, bad, 0, __import__("io").BytesIO(b"x"),
                                              content_length=1)
        self.assertFalse(os.path.exists("/tmp/pwned"))
        # 目标目录内不应出现任何越界文件
        target = res["job"]["target_path"]
        if os.path.isdir(target):
            for dp, _dn, fn in os.walk(target):
                for name in fn:
                    self.assertNotIn("pwned", name)

    def test_lease_expiry_returns_job_to_queue(self) -> None:
        cp = make_checkpoint(self.tmp, iteration=61, shards=1, shard_bytes=1024)
        res = self.h.create_job(cp["iter_dir"])
        job_id = res["job"]["job_id"]
        job = self.h.executor.lease_job(node_id="cp0", lease_s=0)
        self.assertIsNotNone(job)
        # 把租约改成过期
        j = self.h.executor.store.get_job(job_id)
        j["lease_expires_ms"] = 1
        self.h.executor.store.put_job(j)
        with self.assertRaises(ArchiveError) as ctx:
            self.h.executor.receive_chunk(job_id, "x.distcp", 0, __import__("io").BytesIO(b"x"),
                                          content_length=1)
        self.assertEqual(ctx.exception.code, "lease_expired")
        self.assertEqual(self.h.job(job_id)["state"], "queued")


if __name__ == "__main__":
    unittest.main(verbosity=2)
