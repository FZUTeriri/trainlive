"""验收项 19（Lead 新增）：**最小 run 形状** —— 只上报 1 批、无 hw、无 finish 时，
逐一验证 Q1/Q2/Q10/Q12/Q13 **每个响应字段的类型与存在性**。

理由（Lead 真机观察）：平台首次冒烟就是这种"半成品 run"状态，最容易 500/形状不稳。
本项把"每个端点在该状态下都可能被访问"变成可执行断言。

跑法：python3 -m unittest tests.e2e.test_19_minimal_run -v
"""
from __future__ import annotations

import json
import os
import sys
import unittest
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "lib"))
from lib import fixtures as F  # noqa: E402
from lib import live, procs, target  # noqa: E402

# 端点的**最小**形状要求：键 → 允许的类型（NoneType 表示允许 null）
SHAPES = {
    "Q1 /runs": ("/api/v1/runs", {
        "runs": (list,), "next_cursor": (str, type(None)), "total_estimate": (int, type(None)),
    }),
    "Q2 /runs/{id}": ("/api/v1/runs/{rid}", {
        "run_id": (str,), "status": (str,), "run_name": (str,), "project": (str,),
    }),
    "Q10 /runs/{id}/assets": ("/api/v1/runs/{rid}/assets", {}),
    "Q12 /nodes": ("/api/v1/nodes", {}),
    "Q13 /nodes/hw/latest": ("/api/v1/nodes/hw/latest", {}),
    "Q11 /projects": ("/api/v1/projects", {}),
    "Q15 /stats": ("/api/v1/stats", {}),
    "Q6 /runs/{id}/hw/latest": ("/api/v1/runs/{rid}/hw/latest", {}),
    "Q9 /runs/{id}/incremental": ("/api/v1/runs/{rid}/incremental?since_seq=0", {}),
    "Q3 /runs/{id}/metrics": ("/api/v1/runs/{rid}/metrics", {}),
    "Q4 /runs/{id}/events": ("/api/v1/runs/{rid}/events", {}),
    "Q7 /runs/{id}/system": ("/api/v1/runs/{rid}/system", {}),
}


class TestMinimalRunShape(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            live.require_live()
            cls.token = live.ensure_node_token(target.node_id())
        except live.LiveNotReady as e:
            raise unittest.SkipTest(f"未验证：{e}")
        cls.node = target.node_id()
        # 最小 run：注册 + 仅 1 批 metrics；**不报 hw、不发 finish、不报 sys.snapshot**
        cls.run_id, cls.crid = live.create_run(project="e2e-minimal", total_steps=None)
        env = F.envelope([F.metrics_record(1, {"train/loss": 3.14}, seq=1)], batch_id=str(uuid.uuid4()),
                         stream="train", node_id=cls.node, seq_lo=1, seq_hi=1)
        r = live.post_batch(cls.run_id, env, token=cls.token)
        cls.post_status = r.status
        cls.post_body = r.text[:300]

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "run_id", None):
            try:
                live.finish_run(cls.run_id, status="finished", token=cls.token)
            except Exception:  # noqa: BLE001
                pass

    def test_batch_accepted(self):
        self.assertEqual(200, self.post_status, f"最小批被拒: {self.post_status} {self.post_body}")

    def test_endpoints_return_200_with_expected_types(self):
        ev = []
        for label, (path, keys) in SHAPES.items():
            url = path.format(rid=self.run_id)
            r = live.get_json(url)
            body = None
            try:
                body = r.json()
            except Exception:  # noqa: BLE001
                pass
            ev.append({"endpoint": label, "status": r.status,
                       "body_head": r.text[:300]})
            with self.subTest(endpoint=label):
                self.assertEqual(200, r.status,
                                 f"{label} 在最小 run 状态下返回 {r.status}: {r.text[:200]}")
                self.assertIsInstance(body, (dict, list),
                                      f"{label} 响应不是 JSON 对象/数组: {r.text[:120]}")
                if isinstance(body, dict):
                    for k, types in keys.items():
                        self.assertIn(k, body, f"{label} 缺键 {k}（现有键: {sorted(body)[:12]}）")
                        self.assertIsInstance(body[k], types,
                                              f"{label}.{k} 类型应为 {types}，实际 "
                                              f"{type(body[k]).__name__} = {body[k]!r}")
        procs.dump_json("item19-minimal-run.json", ev)

    def test_run_list_page_not_500(self):
        """Q1 形状不稳曾导致 /runs 页面 500（Lead 报的已知问题）——独立复核。"""
        r = live.get_json("/api/v1/runs?limit=50")
        procs.dump("item19-runs-api.json", r.text[:4000])
        self.assertEqual(200, r.status, f"Q1 非 200: {r.status} {r.text[:200]}")
        j = r.json()
        self.assertIn("runs", j)
        self.assertIsInstance(j["runs"], list)
        if j["runs"]:
            item = j["runs"][0]
            self.assertIsInstance(item, dict)
            # 列表页渲染所需的关键列必须存在（缺了模板就会炸）
            for k in ("run_id", "run_name", "status"):
                self.assertIn(k, item, f"Q1 run 项缺 {k}: {sorted(item)[:15]}")
        page = live.get_json("/runs")
        procs.dump("item19-runs-page.html", page.text[:200000])
        self.assertEqual(200, page.status, f"/runs 页面非 200（曾因 Q1 形状 500）: {page.status}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
