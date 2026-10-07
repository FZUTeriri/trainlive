"""验收项 6（含 Lead 新增 F14 后半）：val loss 缺失/关闭时必须降级，不得造假数据。

两个层面：
  A 客户端侧（用 verifier 自写参照服务端）：`val_interval: 0` 的 run，即使跑完全程，
    **产生 0 个 `val/loss` 点**（不得用 0 或空值冒充）。
  B 服务端/UI 侧（真实部署）：无 val 数据的 run，Q3 的 val 流必须为空/缺席，
    run 详情页必须出现"未启用验证"文案，且页面上不得出现 `val/loss` 的 0 值曲线。
跑法：python3 -m unittest tests.e2e.test_06_val_degradation -v
"""
from __future__ import annotations

import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "lib"))
REPO = os.path.dirname(os.path.dirname(HERE))
from lib import fixtures as F  # noqa: E402
from lib import live, procs, sidecar, target  # noqa: E402

UI_KEYWORDS = ("未启用验证", "未启用", "无验证数据", "val_interval")


class TestValDegradationClient(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        env = dict(os.environ, PYTHONPATH=os.path.join(REPO, "client"))
        rc, out, err = procs.run([sys.executable, "-c",
                                  "import trainlive;print(hasattr(trainlive,'init'))"], env=env)
        if rc != 0 or "True" not in out:
            raise unittest.SkipTest(f"未验证：客户端包未就绪 → {(out+err).strip()[:200]}")

    def test_val_interval_zero_produces_no_val_points(self):
        sc = sidecar.SidecarRun(run_name="e2e-val-off", hw_interval=3600)
        sc.start_server().write_config("train_iters: 30\nval_interval: 0\nlr: 1.0e-5\n")
        sc.write_lines([F.iter_line(i, total=30) for i in range(1, 31)])
        sc.start_sidecar(extra=["--from-start"])
        try:
            sc.wait_points(30 * 3, timeout=60)
            time.sleep(3)
            valpts = sc.points("val/loss")       # 先读再停（stop() 会关掉参照服务端）
            sc.dump("item6-val-off.json", {"val_points": valpts})
            self.assertEqual([], valpts,
                             f"val_interval=0 却产生了 val/loss 点（造假数据）: {valpts[:5]}")
        finally:
            sc.stop()


class TestValDegradationServerUi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            live.require_live()
            cls.token = live.require_token()
        except live.LiveNotReady as e:
            raise unittest.SkipTest(f"未验证：{e}")
        cls.run_id, cls.crid = live.create_run(project="e2e-val-degrade", total_steps=5,
                                               key_params={"train_iters": 5, "val_interval": 0})
        env = F.envelope(
            [F.metrics_record(i, {"train/loss": 1.0 / i}) for i in range(1, 6)],
            batch_id=str(__import__("uuid").uuid4()), stream="train", seq_lo=1, seq_hi=5)
        r = live.post_batch(cls.run_id, env)
        assert r.status == 200, r.text[:300]

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "run_id", None):
            try:
                live.finish_run(cls.run_id, status="finished")
            except Exception:  # noqa: BLE001
                pass

    def test_api_val_stream_absent_or_empty(self):
        r = live.get_json(f"/api/v1/runs/{self.run_id}/metrics?stream=train,val")
        self.assertEqual(200, r.status, r.text[:300])
        j = r.json()
        val = (j.get("streams") or {}).get("val") or []
        points = [p for s in val for p in (s.get("points") or [])]
        procs.dump_json("item6-api-val.json", {"status": r.status, "val_streams": val})
        self.assertEqual([], points, f"无验证数据的 run 不应有 val 点: {points[:5]}")

    def test_run_detail_page_says_validation_disabled(self):
        r = live.get_json(f"/runs/{self.run_id}")
        procs.dump("item6-run-detail.html", r.text[:200000])
        self.assertEqual(200, r.status, f"run 详情页非 200: {r.status}")
        html = r.text
        self.assertTrue(any(k in html for k in UI_KEYWORDS),
                        "run 详情页没有出现'未启用验证'类文案（F7/F14 要求）；"
                        f"关键字={UI_KEYWORDS}")
        self.assertNotIn('"val/loss":0', html.replace(" ", ""),
                         "页面出现 val/loss:0 的假数据")


if __name__ == "__main__":
    unittest.main(verbosity=2)
