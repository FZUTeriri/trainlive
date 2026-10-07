"""验收项 11：保留策略（`hw_samples` 90 天清理 + 分钟聚合仍在）。

判定（docs/03 §6，Lead 已裁决以 90 天为准）：
  · 造一条 91 天前的 hw_samples + 一条今天的
  · 触发 O6 `POST /api/v1/admin/retention/run`
  · 断言：91 天前的原始行被删；今天的还在；`hw_rollup_1m`（分钟聚合）**不因清理而消失**
跑法：
  TL_ADMIN_TOKEN=... python3 -m unittest tests.e2e.test_11_retention -v
"""
from __future__ import annotations

import os
import sys
import time
import unittest
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "lib"))
from lib import fixtures as F  # noqa: E402
from lib import live, procs, target  # noqa: E402

DAY_MS = 86400_000
RETENTION_DAYS = 90


class TestRetention(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            live.require_live()
            cls.token = live.require_token()
        except live.LiveNotReady as e:
            raise unittest.SkipTest(f"未验证：{e}")
        cls.admin = target.admin_token()
        cls.tag = uuid.uuid4().hex[:8]
        cls.run_id, cls.crid = live.create_run(project="e2e-retention", total_steps=2)
        cls.node = "e2e-retention-node"

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "run_id", None):
            try:
                live.finish_run(cls.run_id, status="finished")
            except Exception:  # noqa: BLE001
                pass

    def _insert_hw(self, sample_seq, ts_ms):
        """直连 DB 造历史数据（只写 trainlive 自己的库）。"""
        cards = '[{"card_id":0,"util_pct":50,"hbm_used_mb":1.0,"hbm_total_mb":2.0}]'
        # 注意：实现给 hw_samples 增加了 docs/02 §2.9 里没有的 NOT NULL 列 `srv_seq`
        # （见报告"发现的问题"），直插时必须补上，否则 not-null 违约。
        sql = ("INSERT INTO hw_samples(run_id,node_id,sample_seq,ts_ms,interval_s,partial,cards,"
               "host,srv_seq) "
               f"VALUES('{self.run_id}','{self.node}',{sample_seq},{ts_ms},15.0,false,"
               f"'{cards}'::jsonb,'{{}}'::jsonb,{sample_seq}) ON CONFLICT DO NOTHING")
        rc, out = live.psql(sql)
        return rc, out

    def test_old_samples_cleaned_rollups_survive(self):
        now = int(time.time() * 1000)
        old_ms = now - (RETENTION_DAYS + 1) * DAY_MS
        rc1, out1 = self._insert_hw(900001, old_ms)
        rc2, out2 = self._insert_hw(900002, now - 60_000)
        if rc1 != 0 or rc2 != 0:
            self.skipTest(f"无法直连 DB 造数据（P1 未部署/psql 不可用）: {out1[:150]} {out2[:150]}")

        before_old = live.count("hw_samples", f"run_id='{self.run_id}' AND sample_seq=900001")
        before_new = live.count("hw_samples", f"run_id='{self.run_id}' AND sample_seq=900002")
        self.assertEqual(1, before_old, "旧样本未插入成功")
        self.assertEqual(1, before_new, "新样本未插入成功")

        rollup_before = live.count("hw_rollup_1m") if self._table_exists("hw_rollup_1m") else None

        if not self.admin:
            self.skipTest("未验证：清理需要 TL_ADMIN_TOKEN（O6）；已确认旧/新样本插入成功，"
                          "但无法触发清理 —— 请提供 admin token 后重跑")
        r = live.post_json("/api/v1/admin/retention/run", {},
                           headers={"Accept": "application/json", "X-TL-Admin-Token": self.admin})
        procs.dump_json("item11-retention-run.json",
                        {"status": r.status, "body": r.text[:500], "old_ms": old_ms, "now": now,
                         "policy_days": RETENTION_DAYS, "rollup_before": rollup_before})
        self.assertIn(r.status, (200, 202), f"O6 未成功: {r.status} {r.text[:300]}")
        time.sleep(2)

        after_old = live.count("hw_samples", f"run_id='{self.run_id}' AND sample_seq=900001")
        after_new = live.count("hw_samples", f"run_id='{self.run_id}' AND sample_seq=900002")
        rollup_after = live.count("hw_rollup_1m") if self._table_exists("hw_rollup_1m") else None
        procs.dump_json("item11-retention-result.json",
                        {"old_before": before_old, "old_after": after_old,
                         "new_before": before_new, "new_after": after_new,
                         "rollup_before": rollup_before, "rollup_after": rollup_after})
        self.assertEqual(0, after_old,
                         f"{RETENTION_DAYS + 1} 天前的 hw_samples 未被清理（90 天策略未生效）")
        self.assertEqual(1, after_new, "今天的样本被误删")
        if rollup_before is not None:
            self.assertGreaterEqual(rollup_after or 0, rollup_before or 0,
                                    "分钟聚合表在清理后变少了（应永久保留）")

    def _table_exists(self, name):
        rc, out = live.psql(f"SELECT to_regclass('public.{name}') IS NOT NULL")
        return rc == 0 and "t" in out.lower()


if __name__ == "__main__":
    unittest.main(verbosity=2)
