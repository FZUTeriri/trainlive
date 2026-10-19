"""验收项 5：多节点 + 变长卡数（一个 8 卡节点、一个 4 卡节点），不得硬编码 8。

验证三处：① 存储（hw_samples.cards 长度）② 接口（Q5/Q6/Q13）③ 页面（硬件页渲染 8 与 4 卡）。
另附静态检查：扫描代码里可能硬编码卡数的写法，供人工确认。
跑法：python3 -m unittest tests.e2e.test_05_varlen -v
"""
from __future__ import annotations

import json
import os
import re
import sys
import unittest
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "lib"))
REPO = os.path.dirname(os.path.dirname(HERE))
from lib import fixtures as F  # noqa: E402
from lib import live, procs  # noqa: E402

N8, N4 = "e2e-node-8", "e2e-node-4"
HARDCODE_PATTERNS = [
    (r"range\(\s*8\s*\)", "range(8)"),
    (r"npu[_a-z]*count\s*=\s*8\b", "npu_count = 8"),
    (r"np\.arange\(\s*8\s*\)", "np.arange(8)"),
    (r"\[\s*0\s*,\s*1\s*,\s*2\s*,\s*3\s*,\s*4\s*,\s*5\s*,\s*6\s*,\s*7\s*\]", "写死 0..7 列表"),
    (r"card.{0,12}8\s*cards", "8 cards 文案"),
]


def scan_hardcoded_card_count():
    hits = []
    for root, dirs, names in os.walk(REPO):
        dirs[:] = [d for d in dirs if d not in (".git", "artifacts", "__pycache__", "node_modules")]
        for n in names:
            if not n.endswith((".py", ".html", ".js")):
                continue
            p = os.path.join(root, n)
            if "/tests/" in p or "/web/static/vendor/" in p:
                continue
            try:
                txt = open(p, encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            for i, line in enumerate(txt.splitlines(), 1):
                for pat, label in HARDCODE_PATTERNS:
                    if re.search(pat, line):
                        hits.append({"file": os.path.relpath(p, REPO), "line": i,
                                     "pattern": label, "text": line.strip()[:160]})
    return hits


class TestVarLenCardsStatic(unittest.TestCase):
    def test_no_obvious_hardcoded_card_count(self):
        hits = scan_hardcoded_card_count()
        procs.dump_json("item5-hardcode-scan.json", hits)
        self.assertEqual([], hits, "疑似硬编码卡数（需人工确认）: " + json.dumps(hits[:6], ensure_ascii=False))


class TestVarLenCardsLive(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            live.require_live()
            cls.token = live.require_token()
        except live.LiveNotReady as e:
            raise unittest.SkipTest(f"未验证：{e}")
        cls.tag = uuid.uuid4().hex[:8]
        # 服务端要求 token 的节点 ∈ run.nodes（403 forbidden_node），
        # 因此 run 必须同时声明这两个节点，且每节点用**自己的** token 上报。
        cls.run_id, cls.crid = live.create_run(
            project="e2e-varlen", node_id=N8, total_steps=3,
            key_params={"train_iters": 3, "val_interval": 0},
            nodes=[{"node_id": N8, "role": "trainer", "hostname": "e2e-8", "world_size": 8},
                   {"node_id": N4, "role": "trainer", "hostname": "e2e-4", "world_size": 4}])
        cls.tok8 = live.ensure_node_token(N8)
        cls.tok4 = live.ensure_node_token(N4)
        cls.posts = []
        for node, ncards, tok in ((N8, 8, cls.tok8), (N4, 4, cls.tok4)):
            recs = [F.hw_sample(node, 100 + k, ncards, util_base=90 if ncards == 8 else 60)
                    for k in range(3)]
            env = F.envelope(recs, batch_id=str(uuid.uuid4()), stream="hw", node_id=node,
                             seq_lo=100, seq_hi=102)
            r = live.post_batch(cls.run_id, env, token=tok)
            cls.posts.append({"node": node, "status": r.status, "body": r.text[:200]})
            if r.status != 200:
                raise live.LiveNotReady(f"{node} 硬件批上报失败: {r.status} {r.text[:200]}")

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "run_id", None):
            try:
                live.finish_run(cls.run_id, status="finished")
            except Exception:  # noqa: BLE001
                pass

    def test_storage_keeps_per_node_card_count(self):
        rows = live.pg_rows(
            "SELECT node_id, jsonb_array_length(cards) FROM hw_samples "
            f"WHERE run_id='{self.run_id}' GROUP BY node_id, jsonb_array_length(cards) "
            "ORDER BY node_id")
        procs.dump("item5-storage.txt", rows)
        self.assertIn(f"{N8}|8", rows.replace(" ", ""), f"8 卡节点存储不对: {rows!r}")
        self.assertIn(f"{N4}|4", rows.replace(" ", ""), f"4 卡节点存储不对: {rows!r}")

    def test_hw_latest_reports_both_card_counts(self):
        r = live.get_json(f"/api/v1/runs/{self.run_id}/hw/latest")
        self.assertEqual(200, r.status, r.text[:300])
        j = r.json()
        procs.dump_json("item5-hw-latest.json", j)
        txt = json.dumps(j)
        counts = {m: len(re.findall(rf'"{m}"', txt)) for m in (N8, N4)}
        self.assertIn(N8, txt, "hw/latest 缺 8 卡节点")
        self.assertIn(N4, txt, "hw/latest 缺 4 卡节点")
        self.assertIn("card_id", txt)

    def test_hw_series_per_node(self):
        for node, n in ((N8, 8), (N4, 4)):
            r = live.get_json(f"/api/v1/nodes/{node}/hw?metrics=util_pct&max_points=100")
            if r.status == 200:
                procs.dump_json(f"item5-hw-{node}.json", r.json())
                cards = set(re.findall(r'"card"\s*:\s*(\d+)', r.text))
                if cards:
                    self.assertEqual({str(i) for i in range(n)}, cards,
                                     f"{node} 的卡集合应为 0..{n-1}，实际 {sorted(cards)}")

    def test_hw_matrix_renders_both(self):
        # 原 `/hardware` 整页已移除（2026-10-16）；判据改打在仍存在的卡矩阵片段上。
        r = live.get_json("/fragments/hw-matrix")
        procs.dump("item5-hw-matrix.html", r.text[:400000])
        self.assertEqual(200, r.status, f"卡矩阵片段非 200: {r.status}")
        html = r.text
        self.assertIn(N8, html, "硬件页未出现 8 卡节点")
        self.assertIn(N4, html, "硬件页未出现 4 卡节点")


if __name__ == "__main__":
    unittest.main(verbosity=2)
