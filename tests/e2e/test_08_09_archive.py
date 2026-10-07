"""验收项 8 + 9：归档正确性/硬链接去重（真实文件，cpu75）与容量闸门 409。

项 8 判定：
  · 目标侧文件数与内容 sha256 与原目录**逐文件一致**（verifier 独立复算，不用实现方的校验结果）
  · 独立复算"实际传输字节数 vs 原目录 apparent size"，确认去重声明为真
    （apparent size 按 `st_size` 求和；去重口径按 `(st_dev, st_ino)` 去重后求和）
  · 源目录默认**未被删除**
项 9 判定：目标剩余空间不足时 M1 返回 **409 insufficient_space** 且**不入队**
跑法：python3 -m unittest tests.e2e.test_08_09_archive -v
"""
from __future__ import annotations

import json
import os
import sys
import time
import unittest
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "lib"))
from lib import fixtures as F  # noqa: E402
from lib import archive_agent, live, procs, target  # noqa: E402

HOST = "cpu75"
# 服务端白名单是**容器内路径** /archive/artifacts（compose 把宿主
# /share/users/liangzhu/trainlive-archive 挂到容器 /archive）；
# agent 跑在宿主上，读目标文件时必须把 /archive 映射回宿主根。
# 注：docs/03 §5 写的默认白名单是宿主路径 —— 属文档/部署口径差异，见报告"发现的问题"。
TARGET_ROOT_CONTAINER = os.environ.get("TL_ARCHIVE_ROOT_CONTAINER", "/archive/artifacts")
TARGET_ROOT_HOST = os.environ.get("TL_ARCHIVE_ROOT",
                                  "/share/users/liangzhu/trainlive-archive/artifacts")


def host_path(container_path):
    return container_path.replace("/archive", "/share/users/liangzhu/trainlive-archive", 1)


def sh(cmd, timeout=300):
    return procs.ssh(HOST, cmd, timeout=timeout)


class TestArchiveEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            live.require_live()
            cls.token = live.require_token()
        except live.LiveNotReady as e:
            raise unittest.SkipTest(f"未验证：{e}")
        cls.node = target.node_id()
        cls.tag = uuid.uuid4().hex[:8]
        rc, out = sh("echo ok")
        if rc != 0:
            raise unittest.SkipTest(f"未验证：cpu75 不可达（{out[:120]}）")
        try:
            live.ensure_node_token(cls.node)
            cls.agent = archive_agent.start_agent(cls.node)  # 用内网 IP：cpu75 访问 NAT IP 会 TIMEOUT
        except Exception as e:  # noqa: BLE001
            raise unittest.SkipTest(f"未验证：无法在 cpu75 起归档 agent（{e}）")

    @classmethod
    def tearDownClass(cls):
        try:
            archive_agent.stop_agent()
            archive_agent.cleanup_remote()
        except Exception:  # noqa: BLE001
            pass

    def test_hardlink_dedup_and_integrity(self):
        src = f"/tmp/tl-e2e-hl-{self.tag}"
        # 3 个文件，其中 2 个硬链接到同一 inode ⇒ apparent size 3x，真实字节 2x
        cmd = (f"rm -rf {src} && mkdir -p {src} && "
               f"head -c 1048576 /dev/urandom > {src}/a.bin && "
               f"ln {src}/a.bin {src}/a_link.bin && "
               f"head -c 524288 /dev/urandom > {src}/b.bin && "
               f"ls -li {src} && echo '---' && "
               f"stat -c '%n %s %i' {src}/*")
        rc, out = sh(cmd)
        self.assertEqual(0, rc, out[:300])
        app = int(sh(f"du -sb --apparent-size {src} | cut -f1")[1].strip() or 0)
        uniq = int(sh(f"find {src} -type f -printf '%i\\n' | sort -u | "
                      f"while read i; do find {src} -inum $i -printf '%s\\n' | head -1; done | "
                      f"paste -sd+ | bc")[1].strip() or 0)
        procs.dump("item8-source-stat.txt", f"{out}\napparent={app}\nunique_inode_bytes={uniq}")

        asset_id = str(uuid.uuid4())   # docs/02 §2.7：UUID4
        run_id, _ = live.create_run(project="e2e-archive", node_id=self.node)
        rec = {"type": "asset.register", "record_id": str(uuid.uuid4()), "seq": 1,
               "ts": F.iso(F.ms()), "ts_unix_ms": F.ms(), "mono_ns": time.monotonic_ns(),
               "stream": "asset", "asset_id": asset_id, "node_id": self.node,
               "kind": "checkpoint.dcp", "name": f"hl-{self.tag}", "step": None, "path": src,
               "location": {"storage": "local", "root": src, "node_id": self.node},
               "size_bytes": app, "file_count": 3, "format": "dcp"}
        env = F.envelope([rec], batch_id=str(uuid.uuid4()), stream="asset", node_id=self.node)
        r = live.post_batch(run_id, env)
        self.assertEqual(200, r.status, r.text[:300])

        jr = live.post_json("/api/v1/archive/jobs",
                            {"asset_id": asset_id, "verify": "manifest", "delete_source": False,
                             "target_root": TARGET_ROOT_CONTAINER},
                            token=self.token)
        procs.dump_json("item8-m1.json", {"status": jr.status, "body": jr.text[:600]})
        self.assertIn(jr.status, (200, 201), f"M1 失败: {jr.status} {jr.text[:300]}")
        job_id = jr.json().get("job_id")

        deadline = time.time() + 600
        state, body = None, None
        while time.time() < deadline:
            g = live.get_json(f"/api/v1/archive/jobs/{job_id}")
            if g.status == 200:
                body = g.json()
                state = body.get("state")
                if state in ("archived", "done", "failed", "canceled"):
                    break
            time.sleep(3)
        procs.dump_json("item8-job.json", body)
        self.assertIn(state, ("archived", "done"), f"归档未完成: state={state} {json.dumps(body, ensure_ascii=False)[:400]}")

        target_container = body.get("target_path")
        self.assertTrue(target_container, "作业未返回 target_path")
        self.assertTrue(target_container.startswith("/archive"),
                        f"target_path 应为容器内路径，实际 {target_container}")
        target_path = host_path(target_container)
        procs.dump("item8-paths.txt",
                   f"target_path(容器)={target_container}\ntarget_path(宿主)={target_path}")
        # 源目录必须仍在（delete_source 默认 false）
        rc, out = sh(f"test -e {src} && echo SOURCE_PRESENT || echo SOURCE_GONE")
        self.assertIn("SOURCE_PRESENT", out, "delete_source=false 却删了源目录")

        # 独立复算：目标侧文件数与 sha256 与原目录**逐文件一致**
        rc, out = sh(
            f"cd {src} && find . -type f | sort | while read f; do printf '%s  ' \"$f\"; sha256sum \"$f\" | cut -d' ' -f1; done")
        src_manifest = out.strip().splitlines()
        rc, out2 = sh(
            f"cd {target_path} && find . -type f -not -path './.trainlive-tmp/*' | sort | "
            f"while read f; do printf '%s  ' \"$f\"; sha256sum \"$f\" | cut -d' ' -f1; done")
        dst_manifest = out2.strip().splitlines()
        dst_bytes = int(sh(f"du -sb {target_path} | cut -f1")[1].strip() or 0)
        procs.dump("item8-manifests.txt",
                   f"=== src ({len(src_manifest)}) ===\n" + "\n".join(src_manifest) +
                   f"\n=== dst ({len(dst_manifest)}) ===\n" + "\n".join(dst_manifest) +
                   f"\napparent={app}\nunique_inode_bytes={uniq}\ndst_bytes={dst_bytes}")
        self.assertEqual(len(src_manifest), len(dst_manifest),
                         f"目标文件数 {len(dst_manifest)} != 源 {len(src_manifest)}")
        self.assertEqual(sorted(src_manifest), sorted(dst_manifest),
                         "目标内容 sha256 与源不一致（逐文件）")

        # 去重声明复核：目标实际占用应显著小于 apparent size
        transferred = body.get("bytes_done") or body.get("bytes_total")
        procs.dump_json("item8-dedup.json",
                        {"apparent_size": app, "unique_inode_bytes": uniq,
                         "target_bytes": dst_bytes, "job_bytes": transferred,
                         "expected_dedup_ratio": round(app / max(uniq, 1), 3)})
        self.assertLess(dst_bytes, app,
                        f"目标占用 {dst_bytes} 未小于 apparent {app} ⇒ 硬链接被按文件逐个拷贝")
        sh(f"rm -rf {src}")

    def test_insufficient_space_returns_409_and_no_job(self):
        """容量闸门：构造 needed_bytes 巨大的归档请求 → 409 且作业数不增加。"""
        run_id, _ = live.create_run(project="e2e-space-gate", node_id=self.node)
        asset_id = str(uuid.uuid4())   # docs/02 §2.7：UUID4
        rec = {"type": "asset.register", "record_id": str(uuid.uuid4()), "seq": 1,
               "ts": F.iso(F.ms()), "ts_unix_ms": F.ms(), "mono_ns": time.monotonic_ns(),
               "stream": "asset", "asset_id": asset_id, "node_id": self.node,
               "kind": "checkpoint.dcp", "name": "huge", "step": 1,
               "path": f"/tmp/tl-e2e-nonexistent-{self.tag}",
               "location": {"storage": "local", "node_id": self.node},
               "size_bytes": 900 * 1024 ** 4,  # 900 TiB，必然超出配额
               "file_count": 10 ** 9, "format": "dcp"}
        env = F.envelope([rec], batch_id=str(uuid.uuid4()), stream="asset", node_id=self.node)
        live.post_batch(run_id, env)
        before = live.get_json("/api/v1/archive/jobs?limit=1").json().get("total_estimate")
        r = live.post_json("/api/v1/archive/jobs",
                           {"asset_id": asset_id, "verify": "manifest", "delete_source": False},
                           token=self.token)
        after = live.get_json("/api/v1/archive/jobs?limit=1").json().get("total_estimate")
        procs.dump_json("item9-space-gate.json",
                        {"status": r.status, "body": r.text[:500],
                         "jobs_before": before, "jobs_after": after})
        self.assertEqual(409, r.status, f"空间不足未返回 409: {r.status} {r.text[:300]}")
        self.assertIn("insufficient_space", r.text)
        if before is not None and after is not None:
            self.assertEqual(before, after, "空间不足却仍然入队了")


if __name__ == "__main__":
    unittest.main(verbosity=2)
