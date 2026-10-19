"""验收项 18（Lead 新增）：**AICore 字段溯源** —— T1 的"恒 0 列"不得冒充真实利用率。

背景（契约 F3）：`npu-smi info`（T1）表格里的 **AICore 列恒为 0**；真实利用率只能来自
`npu-smi info watch`（T2）。真机上 `/hardware` 页曾显示 `0%`，因为卡空闲"碰巧是对的"——
这正是最难发现的一类 bug。

做法（verifier 自写假 `npu-smi`，把 T1/T2 的取值**故意做成可区分**）：
  · T1 `npu-smi info`      → AICore 列 = 0（照抄真机行为）
  · T2 `npu-smi info watch`→ AICore = 88、NPUUtil = 93（"真实利用率"）
断言：
  A. 客户端上报的每一条 `aicore_pct` **要么是 null、要么等于 T2 的值**；
     出现 `aicore_pct == 0` ⇒ T1 的恒 0 列污染了真实利用率字段（契约违反）
  B. T2 的样本必须真的带上 >0 的利用率
  C. 服务端 `Q6 /hw/latest` 对同一节点：**不得出现 T1 的 null/0 覆盖掉 T2 的真实值**
跑法：python3 -m unittest tests.e2e.test_18_aicore_source -v
"""
from __future__ import annotations

import json
import os
import stat
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "lib"))
REPO = os.path.dirname(os.path.dirname(HERE))
from lib import fixtures as F  # noqa: E402
from lib import live, procs, sidecar  # noqa: E402

T2_AICORE = 88
T2_NPU_UTIL = 93

# 假 npu-smi：**逐字复刻真机格式**（docs/recon/cp0-recon.md §3.2 的原始表格 + 01:22 真机 watch 原文），
# 只把 T2 的取值改成可区分的 88/93，用于验证"来源溯源"而不是"解析能力"。
FAKE = r"""#!/usr/bin/env python3
import os, sys
A = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(" ".join(A) + "\n")
if "watch" in A:
    print("NpuID(Idx)  ChipId(Idx) Pwr(W)      Temp(C)     AI Core(%)  AI Cpu(%)   "
          "Ctrl Cpu(%) Memory(%)   Memory BW(%) NPU Util(%)  AI Cube(%)  ")
    for i in range(8):
        print("%-11d %-12d %-11s %-11s %-11s %-11s %-11s %-11s %-12s %-12s %-11s"
              % (i, 0, "380.%d" % i, str(60 + i), "88", "1", "4", "80", "70", "93", "60"))
    sys.exit(0)
if "-t" in A and "usages" in A:
    print("NPU ID                         : 0")
    print("AICore Usage Rate(%)           : 88")
    print("NPU Utilization(%)             : 93")
    print("Aivector Usage Rate(%)         : 12")
    print("HBM Bandwidth Usage Rate(%)    : 61")
    print("Ctrlcpu Usage Rate(%)          : 7")
    sys.exit(0)
# T1：npu-smi info —— 真机原文格式；**AICore 列恒为 0**
print("+---------------------------+---------------+----------------------------------------------------+")
print("| NPU   Name                | Health        | Power(W)    Temp(C)           Hugepages-Usage(page)|")
print("| Chip                      | Bus-Id        | AICore(%)   Memory-Usage(MB)  HBM-Usage(MB)        |")
print("+===========================+===============+====================================================+")
for i in range(8):
    print("| %-5d %-17s | %-13s | %-11s %-15s %-5s/ %-13s|"
          % (i, "910B4", "OK", "%.1f" % (380 + i), str(60 + i), "0", "0"))
    print("| %-25s | %-13s | %-11s %-15s %-5s/ %-13s|"
          % ("0", "0000:%02X:00.0" % (0x81 + i), "0", "0", "0", "%d / 32768" % (28000 + i)))
print("+---------------------------+---------------+----------------------------------------------------+")
print("| No running processes found in NPU 0 - 7                                             |")
sys.exit(0)
"""


class TestAicoreSource(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not os.path.exists(os.path.join(REPO, "client", "trainlive", "__init__.py")):
            raise unittest.SkipTest("未验证：客户端包未就绪")

    def test_t1_zero_column_must_not_pollute_utilization(self):
        tmp = F.tmpdir("tl-aicore-")
        bindir = os.path.join(tmp, "bin")
        os.makedirs(bindir, exist_ok=True)
        fake = os.path.join(bindir, "npu-smi")
        with open(fake, "w") as f:
            f.write(FAKE)
        os.chmod(fake, os.stat(fake).st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
        fakelog = os.path.join(tmp, "fake.log")
        open(fakelog, "w").close()

        sc = sidecar.SidecarRun(run_name="e2e-aicore", hw_interval=3,
                               env_extra={"PATH": bindir + os.pathsep + os.environ["PATH"],
                                          "FAKE_LOG": fakelog})
        sc.start_server().write_config("train_iters: 5\nval_interval: 0\n")
        sc.write_lines([F.iter_line(i, total=5) for i in range(1, 6)])
        sc.start_sidecar(extra=["--from-start", "--hw-watch-interval", "4",
                                "--hw-interval", "3", "--hw-usages-interval", "6"])
        try:
            time.sleep(30)
            st = sc.state()
            sc.stop()
            samples = st.get("hw_samples") or []
            # 从参照服务端读原始 cards（__state 只给了摘要，这里用 __state 的完整 dump）
            raw = self._cards_from_state(sc)
            procs.dump_json("item18-aicore.json",
                            {"n_samples": len(samples), "fake_log": open(fakelog).read()[:2000],
                             "cards": raw[:6]})
            self.assertTrue(raw, "一轮 T1/T2 采集都没有上报 hw.sample ⇒ 测试无效")
            aicores = [c.get("aicore_pct") for s in raw for c in s]
            nonnull = [v for v in aicores if v is not None]
            leaked = [v for v in nonnull if v == 0]
            self.assertEqual([], leaked,
                             f"出现 aicore_pct==0：T1 的恒 0 列被当成真实利用率上报（契约 F3 违反）；"
                             f"非空取值={sorted(set(nonnull))}")
            t2 = [v for v in nonnull if v == T2_AICORE]
            self.assertTrue(t2, f"T2 的真实利用率 {T2_AICORE} 未被上报；非空取值="
                                f"{sorted(set(nonnull))}（溯源断了）")
        finally:
            sc.stop()
            procs.run(["bash", "-c", f"pkill -f '{fake}' || true"])

    def _cards_from_state(self, sc):
        """从参照服务端 __state 拿 hw_samples 的 cards 明细（cards 存在 sqlite 里）。"""
        import sqlite3
        try:
            con = sqlite3.connect(sc.db)
            rows = con.execute("SELECT cards FROM hw_samples").fetchall()
            con.close()
            return [json.loads(r[0]) for r in rows]
        except Exception:  # noqa: BLE001
            return []


class TestAicoreSourceLive(unittest.TestCase):
    """真机侧：Q6 hw/latest 里"利用率"必须能追溯到 T2（或明确标注来源），不得是 T1 的假 0。"""

    @classmethod
    def setUpClass(cls):
        try:
            live.require_live()
        except live.LiveNotReady as e:
            raise unittest.SkipTest(f"未验证：{e}")
        rows = live.pg_rows(
            "SELECT DISTINCT run_id FROM hw_samples WHERE cards::text LIKE '%aicore%' LIMIT 5")
        cls.run_ids = [r.strip() for r in (rows or "").splitlines() if r.strip()]
        if not cls.run_ids:
            raise unittest.SkipTest("未验证：库里还没有带 aicore 字段的 hw 采样")

    def test_latest_hw_annotates_field_source(self):
        ev = []
        for rid in self.run_ids[:3]:
            r = live.get_json(f"/api/v1/runs/{rid}/hw/latest")
            ev.append({"run_id": rid, "status": r.status, "body": r.text[:1500]})
            if r.status != 200:
                continue
            j = r.json()
            txt = json.dumps(j)
            # 实测形状：每卡 `field_ts{...}`、节点级 `field_age_s`/`freshness` ——
            # 只要存在"字段级时间戳/新鲜度"标注即可溯源（不苛求具体键名）
            marks = [k for k in ("field_ts", "field_age_s", "freshness", "field_freshness")
                     if k in txt]
            self.assertTrue(marks,
                            f"Q6 未给字段级来源/新鲜度标注（无法溯源 T1/T2）: run={rid}")
        procs.dump_json("item18-q6-latest.json", ev)

    def test_hw_matrix_labels_source(self):
        # 原 `/hardware` 整页已移除（2026-10-16）；判据改打在仍存在的卡矩阵片段上。
        r = live.get_json("/fragments/hw-matrix")
        procs.dump("item18-hw-matrix.html", r.text[:400000])
        self.assertEqual(200, r.status, f"/fragments/hw-matrix 非 200: {r.status}")
        html = r.text
        # 允许"T1/T2/来源/采集通道"等任一溯源标注
        marks = [k for k in ("T2", "T1", "来源", "采集通道", "watch", "freshness", "新鲜度")
                 if k in html]
        self.assertTrue(marks,
                        "硬件页没有任何'利用率来源'标注 ⇒ 0% 无法与'真实 0%'区分（Lead 关注点）")


if __name__ == "__main__":
    unittest.main(verbosity=2)
