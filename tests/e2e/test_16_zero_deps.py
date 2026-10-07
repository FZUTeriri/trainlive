"""验收项 16（Lead 新增 · F15）：客户端"绝对零依赖"必须独立核实。

F15：CP0 上 4 个 pip 源全部不可达 → 零第三方依赖是硬要求。
本项在**本机**用三种互相独立的口径核实（不需要 CP0）：
  ① `python3 -S`（禁用 site-packages）下 `import trainlive` 成功
  ② import 后枚举 `sys.modules` 的顶层模块，必须**全部**属于标准库
  ③ AST 扫客户端源码，出现 requests/urllib3/protobuf/msgpack/yaml/numpy/... 即失败
跑法：python3 -m unittest tests.e2e.test_16_zero_deps -v
"""
from __future__ import annotations

import ast
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "lib"))
REPO = os.path.dirname(os.path.dirname(HERE))
CLIENT = os.path.join(REPO, "client")
from lib import procs  # noqa: E402

FORBIDDEN = {"requests", "urllib3", "protobuf", "google.protobuf", "msgpack", "yaml", "numpy",
             "psutil", "pydantic", "fastapi", "httpx", "aiohttp", "pandas", "torch"}


class TestZeroDependency(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 包还没落地 ⇒ 记"未验证"，不要记成"未通过"（那不是零依赖的问题）
        if not os.path.exists(os.path.join(CLIENT, "trainlive", "__init__.py")):
            raise unittest.SkipTest(
                "未验证：client/trainlive/__init__.py 尚不存在（客户端包未就绪）"
                "—— 一旦落地本项会自动严格判定")

    def test_client_dir_exists(self):
        self.assertTrue(os.path.isdir(CLIENT), f"客户端目录不存在: {CLIENT}")
        self.assertTrue(glob_any(CLIENT, "trainlive/__init__.py"),
                        "client/trainlive/__init__.py 不存在 ⇒ 客户端包不完整（命名空间包陷阱）")

    def test_import_without_site_packages(self):
        rc, out, err = procs.run([sys.executable, "-S", "-c",
                                  "import sys, trainlive;"
                                  "print('OK', getattr(trainlive,'__file__',None))"],
                                 env={"PYTHONPATH": CLIENT}, timeout=60)
        procs.dump("item16-import-S.txt", f"rc={rc}\nstdout={out}\nstderr={err}")
        self.assertEqual(0, rc, f"`python3 -S` 下 import trainlive 失败（存在第三方依赖）:\n{err[:800]}")
        self.assertIn("OK", out)

    def test_all_imported_modules_are_stdlib(self):
        code = (
            "import sys, json, trainlive\n"
            "mods = sorted({m.split('.')[0] for m in sys.modules if not m.startswith('_')})\n"
            "std = set(sys.stdlib_module_names)\n"
            "extra = [m for m in mods if m not in std and m != 'trainlive']\n"
            "print(json.dumps({'n': len(mods), 'extra': extra, 'trainlive_file': "
            "getattr(trainlive,'__file__',None)}))\n"
        )
        rc, out, err = procs.run([sys.executable, "-S", "-c", code],
                                 env={"PYTHONPATH": CLIENT}, timeout=60)
        procs.dump("item16-stdlib-check.txt", f"rc={rc}\nstdout={out}\nstderr={err}")
        self.assertEqual(0, rc, err[:600])
        info = json.loads(out.strip().splitlines()[-1])
        self.assertEqual([], info["extra"],
                         f"导入后出现非标准库顶层模块: {info['extra']}")

    def test_no_forbidden_imports_in_source(self):
        hits = []
        for root, dirs, names in os.walk(CLIENT):
            dirs[:] = [d for d in dirs if d not in ("__pycache__", ".venv", "build", "dist")]
            for n in names:
                if not n.endswith(".py"):
                    continue
                p = os.path.join(root, n)
                try:
                    tree = ast.parse(open(p, encoding="utf-8").read())
                except SyntaxError as e:
                    hits.append({"file": os.path.relpath(p, REPO), "why": f"syntax: {e}"})
                    continue
                for node in ast.walk(tree):
                    mods = []
                    if isinstance(node, ast.Import):
                        mods = [a.name for a in node.names]
                    elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                        mods = [node.module]
                    for m in mods:
                        top = m.split(".")[0]
                        if top in FORBIDDEN or m in FORBIDDEN:
                            hits.append({"file": os.path.relpath(p, REPO), "line": node.lineno,
                                         "import": m})
        procs.dump_json("item16-forbidden-imports.json", hits)
        self.assertEqual([], hits, "客户端源码出现被禁的第三方 import: "
                                   + json.dumps(hits[:8], ensure_ascii=False))

    def test_pyproject_declares_no_runtime_deps(self):
        p = os.path.join(CLIENT, "pyproject.toml")
        if not os.path.exists(p):
            self.skipTest("client/pyproject.toml 不存在（分发形态缺失）")
        txt = open(p, encoding="utf-8").read()
        procs.dump("item16-pyproject.toml", txt)
        try:
            import tomllib
            data = tomllib.loads(txt)
        except Exception as e:  # noqa: BLE001
            self.fail(f"pyproject.toml 无法解析: {e}")
        deps = (data.get("project") or {}).get("dependencies") or []
        self.assertEqual([], deps, f"声明了运行时依赖（F15 要求零依赖）: {deps}")


def glob_any(root, rel):
    return os.path.exists(os.path.join(root, rel))


if __name__ == "__main__":
    unittest.main(verbosity=2)
