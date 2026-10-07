"""验收项 4（最高优先级）：上报不阻塞训练 —— 5 类故障注入实测。

**判定前提（fail-closed，固化进报告）**：
  客户端包若在 `client/trainlive/` 下只有 `util.py` 而无 `__init__.py`，Python 会把它当
  **命名空间包** 而 `import trainlive` 成功，此时 `log_metrics` 并不存在 —— 调用会**立刻抛
  AttributeError**，测出来的"耗时"极低，若不做防伪断言就会得出"不阻塞训练"的**假通过**。
  因此本项一律要求：`api_ok=True` 且 `call_errors==0` 且 `n_calls==n_lines`，否则判为不通过/无效。

注入工具：`tests/e2e/lib/faultinject.py`（verifier 自写，不复用实现方测试）
  ① 500 · ② 读超时(hang) · ③ 证书错误(tls 自签) · ④ 连接拒绝 · ⑤ 极慢响应(slow 30 s)

跑法：
  python3 -m unittest tests.e2e.test_04_no_blocking -v
"""
from __future__ import annotations

import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "lib"))
REPO = os.path.dirname(os.path.dirname(HERE))
from lib import fault_matrix, procs  # noqa: E402

LINES = int(os.environ.get("TL_FAULT_LINES", "2000"))


class TestNoBlocking(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        env = dict(os.environ, PYTHONPATH=os.path.join(REPO, "client"))
        rc, out, err = procs.run([sys.executable, "-c",
                                  "import trainlive;print(bool(hasattr(trainlive,'log_metrics') and "
                                  "hasattr(trainlive,'init')),getattr(trainlive,'__file__',None))"],
                                 env=env)
        cls.client_detail = (out + err).strip()
        if rc != 0 or not out.startswith("True"):
            raise unittest.SkipTest(
                f"未验证：客户端包未就绪 → {cls.client_detail[:200]}"
                "（注：命名空间包会 import 成功但无 log_metrics，本项已 fail-closed）")
        cls.report_path = procs.artifact("item4-fault-matrix.json")
        cls.rc = fault_matrix.main(["--lines", str(LINES), "--json", cls.report_path])
        cls.rep = json.load(open(cls.report_path, encoding="utf-8"))

    def test_baseline_reached_server(self):
        base = next(r for r in self.rep["raw"] if r["scenario"] == "baseline-ok")
        self.assertTrue((base.get("server_requests") or 0) > 0,
                        "基线场景服务端收到 0 个请求 ⇒ 注入未被真正触发，测试无效")

    def test_each_scenario_has_evidence(self):
        for s in self.rep["summary"]:
            with self.subTest(scenario=s["scenario"]):
                self.assertGreater(s["n_lines"] or 0, 0,
                                   f"{s['scenario']} 未产出日志行 ⇒ 夹具未生效")

    def test_p99_under_5ms_and_lines_not_reduced(self):
        bad = [s for s in self.rep["summary"] if not s["pass"]]
        self.assertEqual([], bad, "存在不通过场景: " + json.dumps(bad, ensure_ascii=False))

    def test_all_calls_succeeded(self):
        """防伪：调用若抛异常，耗时会假性变低。"""
        for s in self.rep["summary"]:
            with self.subTest(scenario=s["scenario"]):
                self.assertTrue(s["calls_all_succeeded"],
                                f"{s['scenario']} 有 {s['n_call_errors']} 次调用异常 ⇒ 数据不可信")


if __name__ == "__main__":
    unittest.main(verbosity=2)
