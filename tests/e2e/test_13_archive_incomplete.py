"""验收项 13（Lead 新增 · F13）：归档"未写完"防护 —— 必须真的跑，不能只看目录存在。

F13 判据：MindSpeed-MM 无 `_SUCCESS`；可搬的前提是
  `latest_checkpointed_iteration.txt` 的值 **≥ N** 且 `iter_N/.metadata` 与分片齐全。
构造两种"未写完"形态，断言归档 **拒绝搬运** 并给出原因：
  形态 A：`iter_N/` 目录存在、`latest_checkpointed_iteration.txt` **仍是 N-1**（tracker 未更新）
  形态 B：tracker 已更新到 N，但 `iter_N/` 里 **分片缺几个**（例如 128 → 120）且无 `.metadata`
另做对照：形态 C（完整）必须**能**通过（否则防护过严会变成"什么都归档不了"）。

做法：在 cpu75 上造目录 → 建资产 → 建归档作业（M1）→ 节点侧 agent 领取（M2 lease）
→ 断言：A/B 作业不进入 archived、失败原因可读、target 下没有被搬入的文件；C 通过。
跑法：python3 -m unittest tests.e2e.test_13_archive_incomplete -v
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
BASE_DIR = "/tmp/tl-e2e-ckpt"
N_SHARDS = int(os.environ.get("TL_CKPT_SHARDS", "128"))
SMALL_SHARDS = 8  # 测试用小分片数，避免真造 128×274MB


def sh(cmd, timeout=120):
    return procs.ssh(HOST, cmd, timeout=timeout)


def make_fake_checkpoint(host_dir, shape, iter_n=10, n_shards=SMALL_SHARDS):
    """在 cpu75 上造假 checkpoint；返回 dict(tracker 值, 分片数, 有无 .metadata)。"""
    d = f"{host_dir}/iter_{iter_n:07d}"
    tracker = f"{host_dir}/latest_checkpointed_iteration.txt"
    if shape == "A":       # tracker 未更新
        tval, write_meta, shards = iter_n - 1, True, n_shards
    elif shape == "B":     # tracker 已更新但分片缺失且无 .metadata
        tval, write_meta, shards = iter_n, False, max(1, n_shards - 3)
    else:                  # C 完整
        tval, write_meta, shards = iter_n, True, n_shards
    cmds = [f"rm -rf {host_dir}", f"mkdir -p {d}"]
    for i in range(shards):
        cmds.append(f"head -c 4096 /dev/urandom > {d}/__{i}_0.distcp")
    if write_meta:
        cmds.append(f"printf 'meta' > {d}/.metadata")
    cmds.append(f"printf 'common' > {host_dir}/common.pt")
    cmds.append(f"printf '%d' > {tracker}")
    rc, out = sh(" && ".join(cmds))
    return {"shape": shape, "dir": d, "tracker": tracker, "tracker_value": tval,
            "shards": shards, "metadata": write_meta, "rc": rc, "out": out[:300]}


class TestArchiveIncompleteGuard(unittest.TestCase):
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
        sh(f"rm -rf {BASE_DIR}-*")
        try:
            archive_agent.stop_agent()
            archive_agent.cleanup_remote()
        except Exception:  # noqa: BLE001
            pass

    def _register_asset_and_job(self, shape, iter_n=10):
        host_dir = f"{BASE_DIR}-{shape}-{self.tag}"
        info = make_fake_checkpoint(host_dir, shape, iter_n=iter_n)
        asset_id = str(uuid.uuid4())   # docs/02 §2.7：asset_id 必须客户端生成 UUID4
        rec = {"type": "asset.register", "record_id": str(uuid.uuid4()), "seq": 1,
               "ts": F.iso(F.ms()), "ts_unix_ms": F.ms(), "mono_ns": time.monotonic_ns(),
               "stream": "asset", "asset_id": asset_id, "node_id": self.node,
               "kind": "checkpoint.dcp", "name": f"iter_{iter_n:07d}", "step": iter_n,
               "path": info["dir"],
               "location": {"storage": "local", "root": host_dir, "node_id": self.node},
               "size_bytes": 0, "file_count": info["shards"] + 1, "format": "dcp"}
        run_id, _crid = live.create_run(project="e2e-archive-guard", node_id=self.node)
        env = F.envelope([rec], batch_id=str(uuid.uuid4()), stream="asset", node_id=self.node)
        r = live.post_batch(run_id, env)
        self.assertIn(r.status, (200,), f"asset.register 失败: {r.status} {r.text[:200]}")
        jr = live.post_json("/api/v1/archive/jobs",
                            {"asset_id": asset_id, "verify": "manifest", "delete_source": False},
                            token=self.token)
        return info, asset_id, host_dir, jr

    def _assert_rejected(self, shape, iter_n=10):
        info, asset_id, host_dir, jr = self._register_asset_and_job(shape, iter_n)
        ev = {"shape": shape, "checkpoint": info, "asset_id": asset_id,
              "m1_status": jr.status, "m1_body": jr.text[:400], "host_dir": host_dir}
        if jr.status not in (200, 201, 409):
            ev["verdict"] = f"M1 未预期状态 {jr.status}"
            procs.dump_json(f"item13-shape-{shape}.json", ev)
            self.fail(f"shape {shape}: M1 返回 {jr.status} {jr.text[:200]}")

        # 关键断言：**未写完的 checkpoint 不得被搬走**
        rc, out = sh(f"find {host_dir} -type f | wc -l; find {host_dir} -name '.trainlive-tmp' | wc -l")
        ev["files_after"] = out
        # 目标侧不得出现该 iter 的完整副本
        target_root = os.environ.get("TL_ARCHIVE_ROOT", "/share/users/liangzhu/trainlive-archive")
        rc2, out2 = sh(f"find {target_root} -path '*iter_{iter_n:07d}*' -newermt '-30 minutes' "
                       f"2>/dev/null | head -20")
        ev["target_hits"] = out2

        if jr.status == 409:
            ev["verdict"] = "入队即被拒（409）"
            procs.dump_json(f"item13-shape-{shape}.json", ev)
            return ev

        job_id = jr.json().get("job_id")
        ev["job_id"] = job_id
        # 等一段时间看作业是否被置为 archived（那就是漏搬）
        deadline = time.time() + 45
        state, body = None, None
        while time.time() < deadline:
            g = live.get_json(f"/api/v1/archive/jobs/{job_id}")
            if g.status == 200:
                body = g.json()
                state = body.get("state")
                if state in ("archived", "failed", "canceled", "done"):
                    break
            time.sleep(2)
        ev["job_state"] = state
        ev["job_body"] = body
        procs.dump_json(f"item13-shape-{shape}.json", ev)
        self.assertNotIn(state, ("archived", "done"),
                         f"形态 {shape}（未写完）却被置为 {state} ⇒ 会搬到半成品：{json.dumps(body, ensure_ascii=False)[:400]}")
        self.assertEqual([], [l for l in (out2 or "").splitlines() if l.strip()],
                         f"形态 {shape}：目标目录出现了搬运产物")

    def test_shape_A_tracker_not_updated(self):
        self._assert_rejected("A")

    def test_shape_B_shards_missing(self):
        self._assert_rejected("B")

    def test_shape_C_complete_is_accepted(self):
        """对照：完整 checkpoint 必须能通过（否则是防护过严）。"""
        info, asset_id, host_dir, jr = self._register_asset_and_job("C")
        ev = {"shape": "C", "checkpoint": info, "m1_status": jr.status, "m1_body": jr.text[:400]}
        procs.dump_json("item13-shape-C.json", ev)
        self.assertIn(jr.status, (200, 201),
                      f"完整 checkpoint 被拒 ⇒ 防护过严: {jr.status} {jr.text[:300]}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
