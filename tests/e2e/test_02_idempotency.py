"""验收项 2：幂等重放（在同一 batch_id 上重复提交）。

判定（docs/02 §2.9 + Lead 追加的 LWW 交叉要求）：
  1. 第二次提交同一 batch_id ⇒ `duplicate=true`
  2. `metric_points` / `hw_samples` / `ingest_batches` 行数**完全不变**
  3. `hw_samples` 用 `(run_id,node_id,sample_seq)` 复合唯一键验证：重复提交不产生第二行
  4. **LWW 交叉**：重放批里 seq 更旧的同 step 指标**不得覆盖**已入库的新值
  5. `is_replay=true` 的重放批同样不产生重复

目标：默认真实部署；`TL_MOCK=1` 走 verifier 自写的契约参照服务端（控制组）。
跑法：
  TL_NODE_TOKEN=... python3 -m unittest tests.e2e.test_02_idempotency -v
"""
from __future__ import annotations

import os
import sys
import unittest
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from lib import fixtures as F  # noqa: E402
from lib import live, procs, target  # noqa: E402


class TestIdempotentReplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            live.require_live()
            cls.token = live.require_token()
        except live.LiveNotReady as e:
            raise unittest.SkipTest(f"未验证：{e}")
        cls.evidence = []
        cls.run_id, cls.crid = live.create_run(project="e2e-idempotency")
        cls.node = target.node_id()
        cls.tag = uuid.uuid4().hex[:8]

    def _snapshot(self):
        return {"metric_points": live.count("metric_points", f"run_id='{self.run_id}'"),
                "hw_samples": live.count("hw_samples", f"run_id='{self.run_id}'"),
                "ingest_batches": live.count("ingest_batches", f"run_id='{self.run_id}'"),
                "events": live.count("events", f"run_id='{self.run_id}'")}

    def test_01_replay_same_batch_id_is_duplicate_and_no_new_rows(self):
        bid = str(uuid.uuid4())
        step = int(self.tag[:4], 16) % 9000 + 1000
        values = {"train/loss": 1.234567, "train/lr": 9.5e-6}
        recs = [F.metrics_record(step, values, seq=step),
                F.hw_sample(self.node, step, 8)]
        env = F.envelope(recs, batch_id=bid, stream="hw", node_id=self.node,
                         seq_lo=step, seq_hi=step)

        before = self._snapshot()
        r1 = live.post_batch(self.run_id, env)
        self.assertEqual(200, r1.status, f"首次提交失败: {r1.status} {r1.text[:300]}")
        j1 = r1.json()
        self.assertFalse(j1.get("duplicate"), f"首次提交不应是 duplicate: {j1}")
        mid = self._snapshot()

        r2 = live.post_batch(self.run_id, env)
        self.assertEqual(200, r2.status, f"重放请求本身应 200: {r2.status} {r2.text[:300]}")
        j2 = r2.json()
        self.assertTrue(j2.get("duplicate"), f"同 batch_id 第二次提交必须 duplicate=true: {j2}")
        after = self._snapshot()

        self.evidence.append({"batch_id": bid, "step": step, "before": before, "after_first": mid,
                              "after_replay": after, "resp1": j1, "resp2": j2})
        procs.dump_json(f"item2-replay-{self.tag}.json", self.evidence)
        self.assertEqual(mid, after, f"重放后行数必须不变：{mid} → {after}")
        # 一条 metrics 记录含 len(values) 个指标 → 这么多行；一条 hw.sample → 1 行
        self.assertEqual(before["metric_points"] + len(values), mid["metric_points"])
        self.assertEqual(before["hw_samples"] + 1, mid["hw_samples"])

    def test_02_hw_composite_key_blocks_duplicate_sample(self):
        """同 (run,node,sample_seq) 用**不同 batch_id** 再发一次，也不得新增行。"""
        seq = int(self.tag[4:8], 16) % 9000 + 2000
        hw = F.hw_sample(self.node, seq, 8, util_base=70)
        env1 = F.envelope([hw], batch_id=str(uuid.uuid4()), stream="hw",
                          node_id=self.node, seq_lo=seq, seq_hi=seq)
        before = self._snapshot()
        r0 = live.post_batch(self.run_id, env1)
        mid = self._snapshot()
        self.assertEqual(200, r0.status,
                         f"首次 hw 批未成功: {r0.status} {r0.text[:300]} (before={before})")
        self.assertEqual(before["hw_samples"] + 1, mid["hw_samples"],
                         f"首次应落一行: before={before} mid={mid} resp={r0.text[:200]}")

        hw2 = dict(hw)
        hw2["util_pct"] = 1  # 内容不同，但主键相同
        env2 = F.envelope([hw2], batch_id=str(uuid.uuid4()), stream="hw",
                          node_id=self.node, seq_lo=seq, seq_hi=seq)
        r = live.post_batch(self.run_id, env2)
        self.assertEqual(200, r.status)
        after = self._snapshot()
        procs.dump_json(f"item2-hwkey-{self.tag}.json",
                        {"before": before, "after_first": mid, "after_second": after,
                         "resp": r.json()})
        self.assertEqual(mid["hw_samples"], after["hw_samples"],
                         "同 (run,node,sample_seq) 第二次不得新增行")
        rows = live.pg_rows(
            f"SELECT cards->0->>'util_pct' FROM hw_samples WHERE run_id='{self.run_id}' "
            f"AND node_id='{self.node}' AND sample_seq={seq}")
        self.assertIn(str(70), rows, f"复合唯一键冲突应 DO NOTHING，原值不应被改写；实际={rows!r}")

    def test_03_replay_must_not_overwrite_with_older_seq(self):
        """Lead 追加要求：LWW × 幂等交叉 —— 重放批 seq 更旧时不得覆盖新值。"""
        step = int(self.tag[:4], 16) % 9000 + 3000
        new_env = F.envelope([F.metrics_record(step, {"train/loss": 0.111}, seq=900000 + step)],
                             batch_id=str(uuid.uuid4()), stream="train",
                             seq_lo=900000 + step, seq_hi=900000 + step)
        r1 = live.post_batch(self.run_id, new_env)
        self.assertEqual(200, r1.status)
        v_new = live.pg_rows(f"SELECT value FROM metric_points WHERE run_id='{self.run_id}' "
                             f"AND stream='train' AND step={step} AND metric='train/loss'")
        self.assertIn("0.111", v_new, f"新值未写入：{v_new!r}")

        # 用一个更旧 seq 的批（模拟"旧 WAL 延迟回放"）改同一点
        old_env = F.envelope([F.metrics_record(step, {"train/loss": 9.999}, seq=1)],
                             batch_id=str(uuid.uuid4()), stream="train", seq_lo=1, seq_hi=1,
                             is_replay=True)
        r2 = live.post_batch(self.run_id, old_env)
        self.assertEqual(200, r2.status)
        v_after = live.pg_rows(f"SELECT value, seq FROM metric_points WHERE run_id='{self.run_id}' "
                               f"AND stream='train' AND step={step} AND metric='train/loss'")
        procs.dump_json(f"item2-lww-{self.tag}.json",
                        {"step": step, "after_new": v_new, "after_old_replay": v_after,
                         "resp_old": r2.json()})
        self.assertIn("0.111", v_after,
                      f"LWW 被破坏：旧 seq 的重放覆盖了新值 → {v_after!r}")

    def test_04_replay_flag_batch_idempotent(self):
        bid = str(uuid.uuid4())
        step = int(self.tag[:4], 16) % 9000 + 4000
        env = F.envelope([F.metrics_record(step, {"train/loss": 0.5}, seq=step)],
                         batch_id=bid, stream="train", seq_lo=step, seq_hi=step, is_replay=True)
        before = self._snapshot()
        live.post_batch(self.run_id, env)
        mid = self._snapshot()
        r = live.post_batch(self.run_id, env)
        after = self._snapshot()
        self.assertTrue(r.json().get("duplicate"))
        self.assertEqual(mid, after, f"is_replay 批重放也不得产生重复行：{mid} → {after}")
        self.assertEqual(before["metric_points"] + 1, mid["metric_points"])

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "run_id", None):
            try:
                live.finish_run(cls.run_id, status="finished")
            except Exception:  # noqa: BLE001
                pass


if __name__ == "__main__":
    unittest.main(verbosity=2)
