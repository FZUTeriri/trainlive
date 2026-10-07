"""验收项 12：多机真实端到端（CP0 真实训练日志 ↔ 服务端曲线，逐点抽样 ≥20 点）。

**独立口径**：本测试用自己的正则解析 CP0 上的真实日志（不调用客户端/实现方的解析器），
再与服务端 `Q3` 返回的点逐点比对 —— 这才是"曲线与日志一致"的有效证明。

前置条件（缺一即记"未验证 + 原因"，不得含糊）：
  · CP0 可达
  · 服务端有 node_id=cp0 的真实 run（可用 TL_REAL_RUN_ID 指定；否则自动挑最新一个）
  · 该 run 的日志文件路径可从 run 详情取得（或 TL_REAL_LOG 指定 CP0 上的绝对路径）
跑法：
  TL_REAL_RUN_ID=01J... TL_REAL_LOG=/home/finetune_qwen3_6_35B/MindSpeed-MM/logs/xxx.log \
    python3 -m unittest tests.e2e.test_12_real_node -v
"""
from __future__ import annotations

import json
import os
import re
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "lib"))
from lib import live, procs  # noqa: E402

# verifier 自己写的解析正则（对照 docs/recon/cp0-recon.md 的真实样例）
RE_ITER = re.compile(
    r"iteration\s+(?P<it>\d+)\s*/\s*(?P<tot>\d+)\s*\|\s*consumed_samples\s+(?P<cs>\d+)\s*\|\s*"
    r"loss\s+(?P<loss>[-+0-9.eE]+)\s*\|\s*lr\s+(?P<lr>[-+0-9.eE]+)\s*\|\s*"
    r"grad_norm\s+(?P<gn>[-+0-9.eE]+)")
RE_ITER_ALT = re.compile(
    r"iteration\s+(?P<it>\d+)\s*\|\s*consumed_samples:\s*(?P<cs>\d+)\s*\|\s*"
    r"loss:\s*(?P<loss>[-+0-9.eE]+)")
SAMPLE_N = int(os.environ.get("TL_REAL_SAMPLES", "20"))
RTOL = float(os.environ.get("TL_REAL_RTOL", "0.02"))


def parse_log(text):
    pts = []
    for line in text.splitlines():
        m = RE_ITER.search(line) or RE_ITER_ALT.search(line)
        if not m:
            continue
        d = m.groupdict()
        pts.append({"step": int(d["it"]), "loss": float(d["loss"]),
                    "lr": float(d["lr"]) if d.get("lr") else None,
                    "grad_norm": float(d["gn"]) if d.get("gn") else None,
                    "line": line.strip()[:200]})
    return pts


class TestRealNodeEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        rc, out = procs.ssh("CP0", "python3 -V 2>&1 || true", timeout=20)
        if rc != 0:
            raise unittest.SkipTest(f"未验证：CP0 不可达（{out[:160]}）—— 见报告'未验证项与原因'")
        try:
            live.require_live()
        except live.LiveNotReady as e:
            raise unittest.SkipTest(f"未验证：{e}")
        cls.run_id = os.environ.get("TL_REAL_RUN_ID")
        if not cls.run_id:
            r = live.get_json("/api/v1/runs?node_id=cp0&limit=1&sort=started_at&order=desc")
            if r.status != 200:
                raise unittest.SkipTest(f"未验证：Q1 不可用 {r.status}")
            runs = (r.json().get("runs") or [])
            if not runs:
                raise unittest.SkipTest("未验证：服务端尚无 node_id=cp0 的真实 run"
                                        "（P4 真实训练接入未完成）")
            cls.run_id = runs[0]["run_id"]
        cls.log_path = os.environ.get("TL_REAL_LOG")
        if not cls.log_path:
            g = live.get_json(f"/api/v1/runs/{cls.run_id}")
            j = g.json() if g.status == 200 else {}
            cls.log_path = ((j.get("launcher") or {}).get("log_path")
                            or (j.get("config") or {}).get("log_path"))
            if not cls.log_path:
                raise unittest.SkipTest(
                    "未验证：无法从 run 详情取得 CP0 上的日志路径，请用 TL_REAL_LOG 指定")

    def test_log_and_server_curves_agree_on_at_least_20_points(self):
        # 1) 从 CP0 取真实日志（只读）
        rc, out = procs.ssh("CP0", f"wc -l {self.log_path}; grep -c iteration {self.log_path} || true")
        procs.dump("item12-cp0-log-meta.txt", out)
        self.assertEqual(0, rc, f"读不到 CP0 日志 {self.log_path}: {out[:200]}")
        rc, logtext = procs.ssh("CP0", f"cat {self.log_path}", timeout=180)
        self.assertEqual(0, rc, f"cat 日志失败: {logtext[:200]}")
        procs.dump("item12-cp0-log-excerpt.txt", "\n".join(logtext.splitlines()[:40]))

        mine = parse_log(logtext)
        if len(mine) < SAMPLE_N:
            procs.dump_json("item12-insufficient.json",
                            {"log_path": self.log_path, "n_points": len(mine),
                             "need": SAMPLE_N, "first_lines": logtext.splitlines()[:5]})
            # 注意：点太少有两种原因 —— ① 日志是合成的短日志（非真实训练）
            # ② 解析正则不对。这里把原文前几行落盘以便人工区分；一律记"未验证"，不美化。
            self.skipTest(
                f"未验证：日志 {self.log_path} 只解析出 {len(mine)} 个 iteration 点，"
                f"达不到 ≥{SAMPLE_N} 点抽样要求（不足以证明'曲线与日志逐点一致'）。"
                f"需要一次真实（≥{SAMPLE_N} 步）的 MindSpeed-MM 训练。"
                f"原文样例见 artifacts/item12-insufficient.json")

        # 2) 取服务端曲线
        q = live.get_json(f"/api/v1/runs/{self.run_id}/metrics"
                          f"?stream=train&decimation=none&max_points=100000")
        self.assertEqual(200, q.status, q.text[:300])
        streams = (q.json().get("streams") or {}).get("train") or []
        server = {}
        for s in streams:
            if s.get("metric") == "train/loss":
                server = {int(p[0]): float(p[1]) for p in s.get("points", [])}
        procs.dump_json("item12-server-loss.json", {"n": len(server), "sample": sorted(server.items())[:25]})
        self.assertTrue(server, "服务端没有 train/loss 点 ⇒ 真实训练数据没上报")

        # 3) 抽样比对
        step = max(1, len(mine) // SAMPLE_N)
        sampled = mine[::step][:SAMPLE_N]
        diffs, ok = [], 0
        for p in sampled:
            s = server.get(p["step"])
            if s is None:
                diffs.append({"step": p["step"], "issue": "服务端缺该 step"})
                continue
            if abs(s - p["loss"]) <= RTOL * max(abs(p["loss"]), 1e-9):
                ok += 1
            else:
                diffs.append({"step": p["step"], "log": p["loss"], "server": s})
        procs.dump_json("item12-compare.json",
                        {"run_id": self.run_id, "log_path": self.log_path,
                         "n_log_points": len(mine), "n_server_points": len(server),
                         "sampled": len(sampled), "matched": ok, "diffs": diffs,
                         "rtol": RTOL,
                         "sample_pairs": [{"step": p["step"], "log": p["loss"],
                                           "server": server.get(p["step"])} for p in sampled]})
        self.assertEqual(len(sampled), ok,
                         f"逐点比对不一致 {len(diffs)}/{len(sampled)}: "
                         + json.dumps(diffs[:10], ensure_ascii=False))

    def test_node_and_cards_visible(self):
        r = live.get_json("/api/v1/nodes")
        self.assertEqual(200, r.status)
        j = r.json()
        procs.dump_json("item12-nodes.json", j)
        txt = json.dumps(j)
        self.assertIn("cp0", txt, "节点列表里没有 cp0")

    def test_training_not_disturbed(self):
        """训练不受影响：日志里不得出现 sidecar 抛错的痕迹，且 step 单调递增。"""
        rc, logtext = procs.ssh("CP0", f"cat {self.log_path}", timeout=180)
        if rc != 0:
            self.skipTest("日志不可读")
        mine = parse_log(logtext)
        steps = [p["step"] for p in mine]
        self.assertEqual(sorted(steps), steps, "日志 step 非单调递增（训练被打断？）")
        bad = [l for l in logtext.splitlines()
               if re.search(r"Traceback|trainlive.*(Error|Exception)", l)]
        procs.dump("item12-disturb-check.txt", "\n".join(bad[:20]) or "(无)")
        self.assertEqual([], bad, "训练日志里出现 trainlive 相关异常痕迹")


if __name__ == "__main__":
    unittest.main(verbosity=2)
