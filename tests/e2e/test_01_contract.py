"""验收项 1：契约一致性（docs/03 §5 端点 + §4 页面路由 + §3 store.py 签名 ↔ 真实代码）。

跑法：
  python3 -m unittest tests.e2e.test_01_contract -v      # 仓库根
  python3 tests/e2e/test_01_contract.py
判定：契约中**每一个**端点/页面路由/store 函数都必须存在于代码，且 store 签名逐参数一致。
"多出"不算违约（docs/03 §7 允许追加），但会在报告中列出。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "lib"))
from lib import contract_diff, procs  # noqa: E402


class TestContractConformance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = contract_diff.main(["--json", procs.artifact("item1-contract-diff.json")])
        cls.json_path = procs.artifact("item1-contract-diff.json")
        with open(cls.json_path, encoding="utf-8") as f:
            cls.rep = json.load(f)

    def test_contract_doc_parsed(self):
        # 不写死条数（契约允许追加，v1.1→v1.2 已从 45 增到 53），
        # 只断言"解析器确实读到了合理数量的条目"，防止解析器静默失效导致假通过。
        self.assertGreaterEqual(self.rep["doc"]["api_endpoints"], 45,
                                "契约 §5 端点解析数异常偏少（解析器或文档结构有变）")
        self.assertGreaterEqual(self.rep["doc"]["page_routes"], 7)
        self.assertGreaterEqual(self.rep["doc"]["store_funcs"], 20)

    def test_no_api_endpoint_missing(self):
        miss = self.rep["routes"]["api"]["missing"]
        self.assertEqual([], miss, f"契约端点未实现: {miss}")

    def test_no_page_route_missing(self):
        miss = self.rep["routes"]["pages"]["missing"]
        self.assertEqual([], miss, f"契约页面路由未实现: {miss}")

    def test_store_signatures_exact(self):
        s = self.rep["store"]
        self.assertNotIn("status", s, "store.py 无法比对")
        self.assertEqual([], s["missing"], f"store.py 缺函数: {s['missing']}")
        self.assertEqual([], s["mismatch"],
                         "store.py 签名与契约不符: " + json.dumps(s["mismatch"], ensure_ascii=False))

    def test_no_unresolved_router_refs(self):
        self.assertEqual([], self.rep["route_resolve_errors"],
                         "路由前缀解析失败（可能漏计端点）")

    def test_appended_items_are_listed(self):
        """追加项必须被显式列出（便于 Lead 回写契约），不能静默漂移。"""
        extra = (self.rep["routes"]["api"]["extra"] + self.rep["routes"]["pages"]["extra"]
                 + [{"func": x} for x in self.rep["store"]["extra"]])
        print(f"\n[追加项 {len(extra)} 个] " + json.dumps(extra, ensure_ascii=False))
        self.assertGreaterEqual(len(extra), 0)


class TestClientApiSurface(unittest.TestCase):
    """docs/02 §4.3 冻结的客户端公开 API 必须真的可导入。

    发现背景：`client/trainlive/__init__.py` 的 `__all__` 里写了
    `heartbeat/flush/finish`，但模块顶层并未绑定这三个名字 ⇒ `from trainlive import *`
    会 AttributeError，文档化的 API 面不完整。
    """

    REQUIRED = ("init", "current_run", "log_metrics", "log_loss", "log_grad_norm", "log_event",
                "note", "log_system_snapshot", "register_asset", "register_dataset",
                "heartbeat", "flush", "finish", "RunHandle")

    @classmethod
    def setUpClass(cls):
        cls.client = os.path.join(os.path.dirname(os.path.dirname(HERE)), "client")
        if not os.path.exists(os.path.join(cls.client, "trainlive", "__init__.py")):
            raise unittest.SkipTest("未验证：client/trainlive/__init__.py 尚不存在")

    def test_documented_api_present(self):
        code = (
            "import json, trainlive\n"
            "req = " + repr(list(self.REQUIRED)) + "\n"
            "missing = [n for n in req if not hasattr(trainlive, n)]\n"
            "declared = list(getattr(trainlive, '__all__', []))\n"
            "undef = [n for n in declared if not hasattr(trainlive, n)]\n"
            "print(json.dumps({'missing': missing, 'declared_but_undefined': undef,"
            " 'file': getattr(trainlive,'__file__',None), 'version': getattr(trainlive,'__version__',None)}))\n"
        )
        rc, out, err = procs.run([sys.executable, "-c", code], env={"PYTHONPATH": self.client})
        procs.dump("item1-client-api.txt", f"rc={rc}\nstdout={out}\nstderr={err}")
        self.assertEqual(0, rc, f"import trainlive 失败: {err[:400]}")
        info = json.loads(out.strip().splitlines()[-1])
        self.assertIsNotNone(info["file"], "trainlive 是命名空间包（无 __init__.py）")
        self.assertEqual([], info["missing"],
                         "docs/02 §4.3 文档化的客户端 API 缺失: " + json.dumps(info["missing"]))
        self.assertEqual([], info["declared_but_undefined"],
                         "__all__ 声明了但模块顶层未定义（from trainlive import * 会炸）: "
                         + json.dumps(info["declared_but_undefined"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
