"""验收项 14（Lead 新增 · F14 前半）：val loss 真实格式必须被解析出来。

F14 真实格式（实测，仅 Rank0，独立一行，%.6E 大写 E）：
  `** validation after iteration N ** | validation steps: S | validation loss: 1.234567E-01 |`

做法：sidecar 端到端（verifier 自写参照服务端），断言服务端确实收到 `val/loss`
且**数值与日志逐点一致**（≥5 点）。
跑法：python3 -m unittest tests.e2e.test_14_val_parser -v
"""
from __future__ import annotations

import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "lib"))
REPO = os.path.dirname(os.path.dirname(HERE))
from lib import fixtures as F  # noqa: E402
from lib import procs, sidecar  # noqa: E402

VAL_POINTS = {10: 1.234567e-01, 20: 8.765432e-02, 30: 5.432100e-02,
              40: 3.210000e-02, 50: 2.100000e-02, 60: 1.500000e-02}


class TestValLossRealFormat(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        env = dict(os.environ, PYTHONPATH=os.path.join(REPO, "client"))
        rc, out, err = procs.run([sys.executable, "-c",
                                  "import trainlive;print(hasattr(trainlive,'init'))"], env=env)
        if rc != 0 or "True" not in out:
            raise unittest.SkipTest(f"未验证：客户端包未就绪 → {(out+err).strip()[:200]}")

    def test_real_val_loss_format_is_parsed(self):
        sc = sidecar.SidecarRun(run_name="e2e-val-format", hw_interval=3600)
        sc.start_server().write_config("train_iters: 60\nval_interval: 10\nlr: 1.0e-5\n")
        lines = []
        for it in range(1, 61):
            lines.append(F.iter_line(it, total=60, loss=1.5 * (0.99 ** it)))
            if it in VAL_POINTS:
                lines.append(F.val_line(it, steps=12, loss=VAL_POINTS[it]))
        sc.write_lines(lines)
        # 日志在 sidecar 启动**之前**就写好了，必须 --from-start 否则 tail 从末尾开始（0 点）
        sc.start_sidecar(extra=["--from-start", "--register-assets",
                                "--checkpoint-root", os.path.join(sc.tmp, "save")])
        try:
            sc.wait_points(60 * 3, timeout=90)
            import time
            time.sleep(4)
            pts = sc.points("val/loss")          # 必须先读再停：stop() 会关掉参照服务端
            sc.dump("item14-val-parser.json", {"val_points_expected": VAL_POINTS,
                                               "val_points_got": pts})
            self.assertTrue(pts, "日志里有真实 val 行但服务端一个 val/loss 都没有 ⇒ 解析器漏了 F14 格式")
            got = {p["step"]: p["value"] for p in pts}
            for step, want in VAL_POINTS.items():
                with self.subTest(step=step):
                    self.assertIn(step, got, f"val/loss 缺 step={step}（共收到 {sorted(got)}）")
                    self.assertAlmostEqual(want, got[step], places=6,
                                           msg=f"step={step} val/loss 数值不对: {got[step]} != {want}")
            self.assertEqual(len(got), len(pts), "同一 step 出现重复 val/loss 点")
        finally:
            sc.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
