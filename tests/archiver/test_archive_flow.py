"""① 归档端到端 + 硬链接去重（F5）② 断点续传 ③ 容量闸门（F6）④ 源目录不被删除。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.abspath(os.path.join(HERE, "..", "..")), HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from archiver import capacity as cap                                    # noqa: E402
from archiver.common import build_manifest, sha256_file                 # noqa: E402
from archiver.worker import (ArchiveExecutor, MemoryJobStore, S_ARCHIVED,  # noqa: E402
                             S_FAILED, S_QUEUED, S_VERIFYING)
from harness import (Harness, REPO_ROOT, TOKEN, make_checkpoint,  # noqa: E402
                                    temp_dir, tree_sha256)


class TestEndToEndHardlink(unittest.TestCase):
    """① 端到端：入队 → 领取 → 分块上传 → 复核 → archived，且硬链接去重生效。"""

    def setUp(self) -> None:
        self.tmp = temp_dir()
        self.h = Harness(self.tmp)
        self.cp = make_checkpoint(self.tmp, iteration=10, shards=6, shard_bytes=1024 * 1024,
                                  hardlink_pairs=1)

    def tearDown(self) -> None:
        self.h.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_e2e_archived_with_hardlink_dedup(self) -> None:
        res = self.h.create_job(self.cp["iter_dir"])
        job_id = res["job"]["job_id"]
        src_manifest = res["manifest"]
        target = res["job"]["target_path"]

        rc, _ag = self.h.run_agent()
        self.assertEqual(rc, 0)

        job = self.h.job(job_id)
        self.assertEqual(job["state"], S_ARCHIVED, msg=json.dumps(job.get("verification"),
                                                                 ensure_ascii=False))
        v = job["verification"]
        self.assertTrue(v["ok"], v)
        self.assertGreater(v["hashes_checked"], 0, "必须做了内容级抽样复核")
        self.assertEqual(v["expected_file_count"], v["file_count"])

        # 逐文件内容一致
        self.assertEqual(tree_sha256(self.cp["iter_dir"]), tree_sha256(target))

        # 硬链接组在目标侧被还原（同一 inode）
        rels = ["__0_0.distcp", "__1_0.distcp"]
        inos = {os.stat(os.path.join(target, r)).st_ino for r in rels}
        self.assertEqual(len(inos), 1, "目标侧硬链接组必须共享同一 inode")
        self.assertTrue(v["hardlink_groups"][0]["ok"])

        # **字节数对比证据**：实际传输 < apparent（去重生效）
        sent = self.h.received_bytes(job_id)
        apparent = src_manifest["apparent_bytes"]
        unique = src_manifest["unique_bytes"]
        self.assertEqual(sent, unique, "传输字节应恰好等于去重后（unique）字节")
        self.assertLess(sent, apparent, "去重后传输字节必须小于 apparent")
        print("\n[证据] apparent=%d unique=%d 实际传输=%d 节省=%d (%.1f%%) 硬链接组=%d"
              % (apparent, unique, sent, apparent - sent,
                 100.0 * (apparent - sent) / apparent, len(src_manifest["hardlink_groups"])))

        # 目标目录不应残留 .part
        tmpdir = os.path.join(target, ".trainlive-tmp")
        self.assertFalse(os.path.isdir(tmpdir), "归档成功后不应残留 .trainlive-tmp")

    def test_verification_detects_corruption(self) -> None:
        """独立复核必须能发现被篡改的目标文件（不能只信客户端）。"""
        res = self.h.create_job(self.cp["iter_dir"])
        job_id = res["job"]["job_id"]
        target = res["job"]["target_path"]
        self.h.run_agent()
        self.assertEqual(self.h.job(job_id)["state"], S_ARCHIVED)

        # 篡改一个目标文件后重新复核（模拟"传完了但内容不对"）
        victim = os.path.join(target, "__0_0.distcp")
        with open(victim, "r+b") as fh:
            fh.write(b"CORRUPTED")
        ex = self.h.executor
        job = ex.store.get_job(job_id)
        result = ex.verify_target(job, mode="sha256")
        self.assertFalse(result["ok"])
        self.assertTrue(any(p.startswith("sha256_mismatch") for p in result["problems"]),
                        result["problems"])


class TestResume(unittest.TestCase):
    """② 断点续传：上传中途 SIGKILL 掉 agent 进程，重启后从断点继续，最终文件完整。

    这是**真杀进程**的测试（不是模拟）：mock 服务端在测试进程内，agent 是独立子进程。
    """

    def setUp(self) -> None:
        self.tmp = temp_dir()
        self.h = Harness(self.tmp)
        # 4 个分片 × 3 MiB，chunk=1 MiB → 每个文件 3 块
        self.cp = make_checkpoint(self.tmp, iteration=20, shards=4, shard_bytes=3 * 1024 * 1024,
                                  hardlink_pairs=0)
        # 服务端在第 3 块之后掐断（保证已落盘 ≥2 块，且子进程还在跑）
        self.h.state.fault_after_chunks = 3

    def tearDown(self) -> None:
        self.h.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _spawn_agent(self, job_id: str):
        env = dict(os.environ)
        env["PYTHONPATH"] = REPO_ROOT + os.pathsep + env.get("PYTHONPATH", "")
        cmd = [sys.executable, "-m", "archiver.agent",
               "--server", self.h.url, "--node", "cp0", "--token", TOKEN,
               "--chunk-mib", "1", "--once", "--state-dir", os.path.join(self.tmp, "state"),
               "--retries", "1", "--timeout", "10"]
        return subprocess.Popen(cmd, cwd=REPO_ROOT, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def test_kill_mid_upload_then_resume(self) -> None:
        res = self.h.create_job(self.cp["iter_dir"])
        job_id = res["job"]["job_id"]
        target = res["job"]["target_path"]
        unique = res["manifest"]["unique_bytes"]

        # --- 第一轮：传够 2 块就 SIGKILL ---
        proc = self._spawn_agent(job_id)
        deadline = time.time() + 60
        while time.time() < deadline:
            if self.h.received_bytes(job_id) >= 2 * 1024 * 1024:
                break
            if proc.poll() is not None:
                break
            time.sleep(0.05)
        proc.kill()
        out1 = proc.stdout.read() if proc.stdout else ""
        proc.wait(timeout=10)
        received_1 = self.h.received_bytes(job_id)
        self.assertGreaterEqual(received_1, 2 * 1024 * 1024,
                                "第一轮应至少落盘 2MiB；输出：\n" + out1)
        self.assertLess(received_1, unique, "杀进程时必须还没传完")

        # 作业仍处于在途状态（不是 failed）：agent 被 kill，服务端只看到租约
        self.assertIn(self.h.job(job_id)["state"], ("leased", "running"))

        # --- 第二轮：服务端恢复正常，重启 agent 继续 ---
        self.h.state.fault_after_chunks = None
        proc2 = self._spawn_agent(job_id)
        out2, _ = proc2.communicate(timeout=180)
        self.assertEqual(proc2.returncode, 0, out2)

        job = self.h.job(job_id)
        self.assertEqual(job["state"], S_ARCHIVED, job.get("error"))
        self.assertTrue(job["verification"]["ok"], job.get("verification"))

        # 内容完整（逐文件 sha256 一致）→ 续传没传坏
        self.assertEqual(tree_sha256(self.cp["iter_dir"]), tree_sha256(target))

        total = self.h.received_bytes(job_id)
        second = total - received_1
        print("\n[证据] 第一轮=%d B 第二轮=%d B 总计=%d B unique=%d B → 第二轮 < unique 即证明续传"
              % (received_1, second, total, unique))
        self.assertLess(second, unique, "第二轮不得从头重传")
        self.assertGreaterEqual(total, unique, "总量不应少于去重后字节")

    def test_lease_reclaim_by_same_node(self) -> None:
        """同一节点重领自己的在途作业应立即成功（不必等 300s 租约过期）。"""
        res = self.h.create_job(self.cp["iter_dir"])
        job_id = res["job"]["job_id"]
        first = self.h.executor.lease_job(node_id="cp0", lease_s=300)
        self.assertIsNotNone(first)
        self.assertEqual(first["state"], "leased")
        again = self.h.executor.lease_job(node_id="cp0", lease_s=300)
        self.assertIsNotNone(again, "同一节点必须能立即重领自己的在途作业")
        self.assertEqual(again["job_id"], job_id)
        self.assertNotEqual(again["lease_token"], first["lease_token"], "重领应换发新租约 token")

    def test_probe_reports_offset_and_is_nondestructive(self) -> None:
        """v1.3：``probe=1`` 只读探针给出续传位置，且**绝不截断** .part。"""
        import io
        res = self.h.create_job(self.cp["iter_dir"])
        job_id = res["job"]["job_id"]
        self.assertIsNotNone(self.h.executor.lease_job(node_id="cp0", lease_s=300))
        self.h.executor.receive_chunk(job_id, "__0_0.distcp", 0,
                                      io.BytesIO(b"A" * (1024 * 1024)),
                                      content_length=1024 * 1024,
                                      content_range="bytes 0-1048575/3145728")
        part = os.path.join(res["job"]["target_path"], ".trainlive-tmp", "__0_0.distcp.part")
        size_before = os.path.getsize(part)

        probe = self.h.executor.receive_chunk(job_id, "__0_0.distcp", 0, None,
                                              content_length=0, probe=True)
        self.assertFalse(probe["done"])
        self.assertEqual(probe["next_offset"], 1024 * 1024)
        self.assertEqual(os.path.getsize(part), size_before,
                         "探针绝不能改动 .part（v1.3 明确禁止破坏性探针）")

    def test_offset_mismatch_returns_409_not_silent_truncate(self) -> None:
        """v1.3：偏移不匹配必须 409 offset_mismatch（静默截断会造出"只有尾巴"的坏文件）。"""
        import io
        from archiver.worker import Conflict
        res = self.h.create_job(self.cp["iter_dir"])
        job_id = res["job"]["job_id"]
        self.h.executor.lease_job(node_id="cp0", lease_s=300)
        self.h.executor.receive_chunk(job_id, "__0_0.distcp", 0, io.BytesIO(b"A" * 4096),
                                      content_length=4096,
                                      content_range="bytes 0-4095/3145728")
        part = os.path.join(res["job"]["target_path"], ".trainlive-tmp", "__0_0.distcp.part")
        with self.assertRaises(Conflict) as ctx:
            # offset=0 但服务端已收 4096 → 必须报错，而不是"从 0 覆盖写"
            self.h.executor.receive_chunk(job_id, "__0_0.distcp", 0, io.BytesIO(b"B" * 4096),
                                          content_length=4096,
                                          content_range="bytes 0-4095/3145728")
        self.assertEqual(ctx.exception.code, "offset_mismatch")
        self.assertEqual(ctx.exception.detail["expected_offset"], 4096)
        self.assertEqual(os.path.getsize(part), 4096, "报错后 .part 不得被改动")


class TestCapacityGate(unittest.TestCase):
    """③ 容量闸门（F6）：不足 ⇒ 409 且不入队。"""

    def setUp(self) -> None:
        self.tmp = temp_dir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_precheck_raises_and_does_not_enqueue(self) -> None:
        # guard_ratio=0.2 即生产默认（F6：free - needed > 20% × total）
        h = Harness(self.tmp, guard_ratio=0.2)
        self.addCleanup(h.close)
        cp = make_checkpoint(self.tmp, iteration=30, shards=2, shard_bytes=4096)
        needed = 100 * 1024 ** 3          # 100 GiB
        # 伪造：总 1 TiB 只剩 50 GiB（扣掉 100 GiB 后为负，远低于 20% 保留线 200 GiB）
        orig = cap._statvfs
        cap._statvfs = lambda path: {"total_bytes": 1024 ** 4, "free_bytes": 50 * 1024 ** 3,
                                     "used_bytes": 1024 ** 4 - 50 * 1024 ** 3, "probe_path": path}
        try:
            with self.assertRaises(cap.InsufficientSpace) as ctx:
                h.executor.create_job(asset_id="a-space", source_path=cp["iter_dir"],
                                      target_root=h.target_root, run_name="chemcot",
                                      project="qwen", asset_name=cp["iter_name"],
                                      needed_bytes=needed)
            detail = ctx.exception.detail
            self.assertEqual(ctx.exception.http_status, 409)
            self.assertEqual(ctx.exception.code, "insufficient_space")
            self.assertFalse(detail["ok"])
            self.assertIn("suggestion", detail)
            print("\n[证据] 409 insufficient_space: free=%.1fGiB needed=%.1fGiB reserve=%.1fGiB"
                  % (detail["target_free_bytes"] / 2 ** 30, detail["needed_bytes"] / 2 ** 30,
                     detail["reserve_bytes"] / 2 ** 30))
            # 未入队
            self.assertEqual(h.store.list_jobs()["total_estimate"], 0)
        finally:
            cap._statvfs = orig

    def test_quota_exceeded(self) -> None:
        h = Harness(self.tmp, quota_bytes=1024 ** 3)
        self.addCleanup(h.close)
        cp = make_checkpoint(self.tmp, iteration=31, shards=2, shard_bytes=4096)
        orig = cap._statvfs
        cap._statvfs = lambda path: {"total_bytes": 10 * 1024 ** 4, "free_bytes": 9 * 1024 ** 4,
                                     "used_bytes": 1024 ** 4, "probe_path": path}
        try:
            with self.assertRaises(cap.InsufficientSpace) as ctx:
                h.executor.create_job(asset_id="a-quota", source_path=cp["iter_dir"],
                                      target_root=h.target_root, run_name="chemcot",
                                      project="qwen", asset_name=cp["iter_name"],
                                      needed_bytes=200 * 1024 ** 3)
            self.assertEqual(ctx.exception.detail["reason"], "quota_exceeded")
        finally:
            cap._statvfs = orig

    def test_watermark_shape(self) -> None:
        h = Harness(self.tmp)
        self.addCleanup(h.close)
        wm = h.executor.watermark()
        for key in ("target_root", "fs_free_bytes", "quota_bytes", "used_bytes", "used_pct",
                    "guard_ratio", "reserve_bytes"):
            self.assertIn(key, wm)
        self.assertEqual(wm["quota_bytes"], 1099511627776)


class TestDeleteSourceGuard(unittest.TestCase):
    """④ 源目录默认不被删除；即使显式请求也要 confirm_run_name 二次确认。"""

    def setUp(self) -> None:
        self.tmp = temp_dir()
        self.h = Harness(self.tmp)

    def tearDown(self) -> None:
        self.h.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_default_never_deletes_and_no_authorization(self) -> None:
        cp = make_checkpoint(self.tmp, iteration=40, shards=2, shard_bytes=8192)
        res = self.h.create_job(cp["iter_dir"])          # delete_source 默认 False
        job_id = res["job"]["job_id"]
        self.h.run_agent()
        job = self.h.job(job_id)
        self.assertEqual(job["state"], S_ARCHIVED)
        self.assertFalse(job["delete_source"])
        self.assertFalse(job.get("delete_source_authorized", False),
                         "默认不得授权删除源目录")
        self.assertTrue(os.path.isdir(cp["iter_dir"]), "源目录必须原样保留")
        self.assertFalse(os.path.exists(cp["iter_dir"] + ".deleted"))

    def test_delete_source_requires_confirm_run_name(self) -> None:
        """F6 二次确认：M1 建作业时 confirm_run_name 必须等于 run 名，否则 400 且不入队。"""
        from archiver.worker import BadRequest
        cp = make_checkpoint(self.tmp, iteration=41, shards=2, shard_bytes=8192)

        # 未确认 / 确认错名字 → 直接 400，且不入队
        for wrong in (None, "", "chemcot-typo"):
            with self.assertRaises(BadRequest, msg="confirm_run_name=%r" % wrong):
                self.h.create_job(cp["iter_dir"], delete_source=True, run_name="chemcot",
                                  confirm_run_name=wrong, asset_id="asset-%s" % wrong)
        self.assertEqual(self.h.store.list_jobs()["total_estimate"], 0, "确认失败不得入队")

        # 正确 run 名 → 允许创建且标记已确认
        res = self.h.create_job(cp["iter_dir"], delete_source=True, run_name="chemcot",
                                confirm_run_name="chemcot", asset_id="asset-ok")
        job = res["job"]
        self.assertTrue(job["delete_source"])
        self.assertTrue(job["delete_source_confirmed"])
        self.assertTrue(os.path.isdir(cp["iter_dir"]))

        # 跑完整流程：agent 未开 --allow-delete-source 时不删
        self.h.run_agent()
        self.assertTrue(os.path.isdir(cp["iter_dir"]), "agent 未开开关时不得删除源目录")

    def test_agent_deletes_only_when_opted_in(self) -> None:
        cp = make_checkpoint(self.tmp, iteration=42, shards=2, shard_bytes=8192)
        res = self.h.create_job(cp["iter_dir"], delete_source=True, run_name="chemcot",
                                confirm_run_name="chemcot")
        job_id = res["job"]["job_id"]
        rc, _ = self.h.run_agent(allow_delete_source=True)
        self.assertEqual(rc, 0)
        job = self.h.job(job_id)
        self.assertTrue(job.get("delete_source_authorized"))
        self.assertTrue(job.get("delete_source_done"), "开启开关后应改名源目录")
        self.assertFalse(os.path.isdir(cp["iter_dir"]), "源目录应已被改名")
        deleted = [p for p in os.listdir(cp["save_root"]) if ".deleted." in p]
        self.assertEqual(len(deleted), 1, "应保留一个 *.deleted.<ts> 目录供 24h 内回滚")
        self.assertTrue(job["verification"]["ok"], "改名不影响已归档副本的完整性")


class TestStateMachine(unittest.TestCase):
    """状态机与非法迁移（docs/02 §7.3）。"""

    def setUp(self) -> None:
        self.tmp = temp_dir()
        self.h = Harness(self.tmp)

    def tearDown(self) -> None:
        self.h.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_transitions_and_retry(self) -> None:
        cp = make_checkpoint(self.tmp, iteration=50, shards=2, shard_bytes=4096)
        res = self.h.create_job(cp["iter_dir"])
        job_id = res["job"]["job_id"]
        self.assertEqual(self.h.job(job_id)["state"], S_QUEUED)

        leased = self.h.executor.lease_job(node_id="cp0", lease_s=300)
        self.assertEqual(leased["state"], "leased")
        self.assertEqual(leased["attempts"], 1)

        # 复核失败 → failed → retry → queued
        self.h.executor.record_progress(job_id, {"bytes_done": 1})
        out = self.h.executor.complete_job(job_id, {"ok": False, "error": "boom"})
        self.assertEqual(out["state"], S_FAILED)
        self.assertEqual(self.h.executor.retry_job(job_id)["state"], S_QUEUED)

        # 非法迁移：archived 后不能再 cancel
        self.h.state.fault_after_chunks = None
        self.h.run_agent()
        self.assertEqual(self.h.job(job_id)["state"], S_ARCHIVED)
        from archiver.worker import Conflict
        with self.assertRaises(Conflict):
            self.h.executor.cancel_job(job_id)

    def test_attempts_exceeded_marks_failed(self) -> None:
        cp = make_checkpoint(self.tmp, iteration=51, shards=2, shard_bytes=4096)
        res = self.h.create_job(cp["iter_dir"])
        job_id = res["job"]["job_id"]
        job = self.h.executor.store.get_job(job_id)
        job["attempts"] = 5            # MAX_ATTEMPTS
        self.h.executor.store.put_job(job)
        self.assertIsNone(self.h.executor.lease_job(node_id="cp0", lease_s=300))
        self.assertEqual(self.h.job(job_id)["state"], S_FAILED)
        self.assertEqual(self.h.job(job_id)["error"], "attempts_exceeded")

    def test_idempotent_create_returns_existing(self) -> None:
        cp = make_checkpoint(self.tmp, iteration=52, shards=1, shard_bytes=1024)
        first = self.h.create_job(cp["iter_dir"])
        second = self.h.create_job(cp["iter_dir"])
        self.assertTrue(first["created"])
        self.assertFalse(second["created"])
        self.assertEqual(first["job"]["job_id"], second["job"]["job_id"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
