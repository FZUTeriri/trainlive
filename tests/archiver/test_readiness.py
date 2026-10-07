"""F13 可搬性判据测试：**写了一半的 checkpoint 绝不能被搬走**。

构造三种"目录存在但没写完"的假 checkpoint，断言：
1. ``check_readiness`` 判定 not ready 且原因可读；
2. agent **拒绝上传**（服务端收到 0 字节）；
3. 作业以 ``checkpoint_not_ready`` 失败，原因可在作业字段里被 UI 读到；
4. 修好后（tracker 更新）重试即可正常归档。
"""

from __future__ import annotations

import os
import shutil
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.abspath(os.path.join(HERE, "..", "..")), HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from archiver.readiness import check_readiness, parse_iteration, read_tracker   # noqa: E402
from archiver.worker import S_ARCHIVED, S_FAILED                               # noqa: E402
from harness import Harness, make_checkpoint, temp_dir          # noqa: E402


class TestReadinessUnit(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = temp_dir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_parse_iteration(self) -> None:
        self.assertEqual(parse_iteration("iter_0000010"), 10)
        self.assertEqual(parse_iteration("/a/b/iter_809"), 809)
        self.assertIsNone(parse_iteration("checkpoint-1"))

    def test_ready_case(self) -> None:
        cp = make_checkpoint(self.tmp, iteration=10, shards=4, shard_bytes=2048,
                             hardlink_pairs=0)
        res = check_readiness(cp["iter_dir"])
        self.assertTrue(res["ready"], res["reasons"])
        self.assertEqual(res["checks"]["tracker_value"], 10)
        self.assertTrue(res["checks"]["metadata_exists"])
        self.assertEqual(res["checks"]["shard_count"], 4)
        self.assertEqual(read_tracker(cp["save_root"]), 10)

    def test_tracker_lagging_is_not_ready(self) -> None:
        """核心 F13 场景：目录和分片都在，但 tracker 还停在上一个 iter。"""
        cp = make_checkpoint(self.tmp, iteration=10, shards=4, shard_bytes=2048,
                             tracker_value=9)          # tracker 落后
        res = check_readiness(cp["iter_dir"])
        self.assertFalse(res["ready"])
        self.assertTrue(any("疑似未写完" in r for r in res["reasons"]), res["reasons"])

    def test_missing_tracker_is_not_ready(self) -> None:
        cp = make_checkpoint(self.tmp, iteration=10, shards=4, shard_bytes=2048,
                             write_tracker=False)
        res = check_readiness(cp["iter_dir"])
        self.assertFalse(res["ready"])
        self.assertTrue(any("latest_checkpointed_iteration.txt" in r for r in res["reasons"]))

    def test_missing_metadata_is_not_ready(self) -> None:
        cp = make_checkpoint(self.tmp, iteration=10, shards=4, shard_bytes=2048,
                             write_metadata=False)
        res = check_readiness(cp["iter_dir"])
        self.assertFalse(res["ready"])
        self.assertTrue(any(".metadata" in r for r in res["reasons"]))

    def test_expected_shards_inferred_from_siblings(self) -> None:
        """预期分片数必须从兄弟 iter 推断，而不是写死 128。"""
        # 先造一个"写完的" iter_0000009（8 分片）
        make_checkpoint(self.tmp, iteration=9, shards=8, shard_bytes=1024, tracker_value=9,
                        hardlink_pairs=0)
        # 再造一个只写了 3 个分片的 iter_0000010，tracker 已更新到 10（模拟"tracker 写了但分片没写完"）
        cp = make_checkpoint(self.tmp, iteration=10, shards=3, shard_bytes=1024,
                             tracker_value=10, save_root_name="chemcot", hardlink_pairs=0)
        res = check_readiness(cp["iter_dir"])
        self.assertFalse(res["ready"], res["reasons"])
        self.assertEqual(res["checks"]["expected_shards"], 8)
        self.assertEqual(res["checks"]["shard_count"], 3)
        self.assertTrue(any("分片数" in r for r in res["reasons"]), res["reasons"])

    def test_mtime_tolerance_for_coarse_timestamps(self) -> None:
        """NFS 1 s 时间戳粒度/属性缓存会让 tracker mtime 看起来早于分片 → 不能误判为未写完。"""
        cp = make_checkpoint(self.tmp, iteration=13, shards=2, shard_bytes=1024,
                             hardlink_pairs=0, tracker_value=13)
        tracker = os.path.join(cp["save_root"], "latest_checkpointed_iteration.txt")
        # 人为把 tracker 的 mtime 设成比最新分片早 1.5 s（NFS 粒度内的典型乱序）
        newest = max(os.stat(os.path.join(cp["iter_dir"], f)).st_mtime_ns
                     for f in os.listdir(cp["iter_dir"]))
        os.utime(tracker, ns=(newest - 1_500_000_000, newest - 1_500_000_000))
        res = check_readiness(cp["iter_dir"])
        self.assertTrue(res["ready"], res["reasons"])
        # 明显更早（例如早 60 s）仍应被判未写完（分片数无法推断时兜底生效）
        os.utime(tracker, ns=(newest - 60_000_000_000, newest - 60_000_000_000))
        res2 = check_readiness(cp["iter_dir"])
        self.assertFalse(res2["ready"])
        self.assertTrue(any("修改时间比最新分片早" in r for r in res2["reasons"]), res2["reasons"])

    def test_shard_count_follows_sibling_scale(self) -> None:
        """兄弟是 16 分片时，10 分片同样应被判为未写完（不写死 128）。"""
        make_checkpoint(self.tmp, iteration=1, shards=16, shard_bytes=512, tracker_value=1,
                        hardlink_pairs=0)
        cp = make_checkpoint(self.tmp, iteration=2, shards=10, shard_bytes=512, tracker_value=2,
                             hardlink_pairs=0)
        res = check_readiness(cp["iter_dir"])
        self.assertEqual(res["checks"]["expected_shards"], 16)
        self.assertFalse(res["ready"])


class TestAgentRefusesIncompleteCheckpoint(unittest.TestCase):
    """agent 层的拒绝行为 + 0 字节证据 + UI 可读原因。"""

    def setUp(self) -> None:
        self.tmp = temp_dir()
        self.h = Harness(self.tmp)

    def tearDown(self) -> None:
        self.h.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_agent_refuses_and_uploads_zero_bytes(self) -> None:
        cp = make_checkpoint(self.tmp, iteration=10, shards=6, shard_bytes=256 * 1024,
                             tracker_value=9)          # tracker 落后 → 未写完
        res = self.h.create_job(cp["iter_dir"])
        job_id = res["job"]["job_id"]

        rc, ag = self.h.run_agent()
        job = self.h.job(job_id)

        self.assertEqual(job["state"], S_FAILED)
        self.assertIn("checkpoint_not_ready", job["error"])
        self.assertEqual(self.h.received_bytes(job_id), 0, "拒绝时绝不能上传任何字节")
        self.assertFalse(os.path.exists(job["target_path"]), "拒绝时不应在目标侧留下目录")

        # UI 能读到的原因（"疑似未写完"）
        readiness = job.get("readiness") or {}
        self.assertFalse(readiness.get("ready"))
        self.assertTrue(any("疑似未写完" in r for r in readiness.get("reasons", [])))
        print("\n[证据] 拒绝原因：%s" % job["error"])

        # 源目录未被改动
        self.assertTrue(os.path.isdir(cp["iter_dir"]))

    def test_retry_after_checkpoint_finishes(self) -> None:
        """tracker 后续更新 ⇒ 重试成功归档（判据不是永久拒绝）。"""
        cp = make_checkpoint(self.tmp, iteration=10, shards=4, shard_bytes=64 * 1024,
                             tracker_value=9)
        res = self.h.create_job(cp["iter_dir"])
        job_id = res["job"]["job_id"]
        self.h.run_agent()
        self.assertEqual(self.h.job(job_id)["state"], S_FAILED)

        # 训练继续，tracker 被 rank0 覆盖写为 10
        time.sleep(0.01)
        with open(os.path.join(cp["save_root"], "latest_checkpointed_iteration.txt"), "w") as fh:
            fh.write("10\n")

        self.h.executor.retry_job(job_id)
        rc, _ = self.h.run_agent()
        self.assertEqual(rc, 0)
        job = self.h.job(job_id)
        self.assertEqual(job["state"], S_ARCHIVED, job.get("error"))
        self.assertTrue(job["verification"]["ok"])

    def test_skip_flag_bypasses_check(self) -> None:
        """排障开关：显式 --skip-readiness-check 时才允许强搬（默认关闭）。"""
        cp = make_checkpoint(self.tmp, iteration=10, shards=2, shard_bytes=4096, tracker_value=9)
        res = self.h.create_job(cp["iter_dir"])
        job_id = res["job"]["job_id"]
        rc, _ = self.h.run_agent(skip_readiness_check=True)
        self.assertEqual(rc, 0)
        self.assertEqual(self.h.job(job_id)["state"], S_ARCHIVED)
        self.assertGreater(self.h.received_bytes(job_id), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
