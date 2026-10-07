#!/usr/bin/env python3
"""跑全部 e2e 验收项，输出每项状态（通过/未通过/跳过=未验证）与证据位置。

用法：
  python3 tests/e2e/run_all.py                 # 全部
  python3 tests/e2e/run_all.py 01 04 16        # 只跑指定项
  python3 tests/e2e/run_all.py --list          # 列出项号与模块

输出：
  tests/e2e/artifacts/run-all.txt     完整原始输出（报告引用）
  tests/e2e/artifacts/results.json    每项状态机读结果
"""
from __future__ import annotations

import io
import json
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "lib"))
from lib import procs  # noqa: E402

ITEMS = [
    ("01", "test_01_contract", "契约一致性（端点 + store.py 签名）"),
    ("02", "test_02_idempotency", "幂等重放（batch_id / 复合键 / LWW 交叉）"),
    ("03", "test_03_offline_wal", "断网恢复（WAL 5 分钟，不丢不重）"),
    ("04", "test_04_no_blocking", "上报不阻塞训练（5 类故障注入）"),
    ("05", "test_05_varlen", "多节点变长卡数（8 卡 + 4 卡，无硬编码）"),
    ("06", "test_06_val_degradation", "val loss 缺失降级（不造假数据）"),
    ("07", "test_07_clock", "时钟与排序（UTC + 东八区）"),
    ("08", "test_08_09_archive", "归档正确性 + 硬链接去重 + 容量闸门 409"),
    ("09", "test_08_09_archive", "（与 08 同模块：容量闸门）"),
    ("10", "test_10_security", "安全（路径逃逸 / XSS / admin 鉴权 / 凭据）"),
    ("11", "test_11_retention", "保留策略（90 天清理 + 聚合保留）"),
    ("12", "test_12_real_node", "真实节点端到端（≥20 点抽样比对）"),
    ("13", "test_13_archive_incomplete", "F13 归档'未写完'防护"),
    ("14", "test_14_val_parser", "F14 val loss 真实格式解析"),
    ("15", "test_15_npu_zombie", "F3 watch 采集不留僵尸进程"),
    ("16", "test_16_zero_deps", "F15 客户端零依赖（-S 干净环境）"),
    ("17", "test_17_cli", "CLI 入口可执行性（--help / doctor / 真起 sidecar + SIGTERM）"),
    ("18", "test_18_aicore_source", "AICore 字段溯源（T1 恒 0 不得冒充真实利用率）"),
    ("19", "test_19_minimal_run", "最小 run 形状（Q1/Q2/Q10/Q12/Q13 字段类型）"),
    ("20", "test_20_record_reconcile", "记录类型全量对拍（客户端构造 → 服务端校验）"),
]


def main(argv):
    args = [a for a in argv if not a.startswith("--")]
    if "--list" in argv:
        for no, mod, desc in ITEMS:
            print(f"{no}  {mod:<32} {desc}")
        return 0
    wanted = set(args) or {no for no, _m, _d in ITEMS}
    modules = []
    for no, mod, _desc in ITEMS:
        if no in wanted and mod not in modules:
            modules.append(mod)

    buf = io.StringIO()

    class Tee:
        def __init__(self, *streams):
            self.streams = streams

        def write(self, s):
            for st in self.streams:
                st.write(s)
            return len(s)

        def flush(self):
            for st in self.streams:
                st.flush()

    tee = Tee(sys.stdout, buf)
    loader = unittest.TestLoader()
    results = {}
    t0 = time.time()
    for no, mod, desc in ITEMS:
        if no not in wanted:
            continue
        sys.stdout.write(f"\n{'='*78}\n[{no}] {desc}  ({mod})\n{'='*78}\n")
        sys.stdout.flush()
        if not os.path.exists(os.path.join(HERE, mod + ".py")):
            results[no] = {"status": "not_implemented", "desc": desc, "module": mod}
            continue
        suite = loader.loadTestsFromName(mod)
        runner = unittest.TextTestRunner(stream=tee, verbosity=2)
        r = runner.run(suite)
        skipped = [str(t) for _c, t in getattr(r, "skipped", [])]
        # "全跳过"= 未验证：含类级 setUpClass 跳过（此时 testsRun 可能为 0）
        unverified = (len(skipped) > 0 and len(r.failures) == 0 and len(r.errors) == 0
                      and r.testsRun <= len(skipped))
        results[no] = {
            "status": ("pass" if r.wasSuccessful() else "fail"),
            "desc": desc, "module": mod,
            "tests": r.testsRun, "failures": len(r.failures), "errors": len(r.errors),
            "skipped": len(skipped), "skip_reasons": skipped,
            "unverified": unverified,
        }
    total = time.time() - t0
    summary = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "elapsed_s": round(total, 1),
               "items": results}
    procs.dump("run-all.txt", buf.getvalue())
    procs.dump_json("results.json", summary)

    print("\n" + "=" * 78)
    print(f"{'项':<4}{'状态':<10}{'用例':>5}{'失败':>5}{'错误':>5}{'跳过':>5}  说明")
    icon = {"pass": "通过", "fail": "未通过", "not_implemented": "缺模块"}
    npass = nfail = nskip = npart = 0
    for no, _mod, _d in ITEMS:
        it = results.get(no)
        if not it:
            continue
        st = it["status"]
        if st == "pass" and it.get("unverified"):
            st_label = "未验证"
            nskip += 1
        elif st == "pass" and it.get("skipped", 0) > 0:
            st_label = "部分"
            npart += 1
        elif st == "pass":
            st_label = "通过"
            npass += 1
        elif st == "fail":
            st_label = "未通过"
            nfail += 1
        else:
            st_label = icon.get(st, st)
        print(f"{no:<4}{st_label:<10}{it.get('tests',0):>5}{it.get('failures',0):>5}"
              f"{it.get('errors',0):>5}{it.get('skipped',0):>5}  {it['desc']}")
    print(f"\n合计: 通过 {npass} / 部分(有跳过) {npart} / 未通过 {nfail} / "
          f"全跳过(未验证) {nskip} / 共 {len(results)} 项")
    print(f"原始输出: {procs.artifact('run-all.txt')}")
    print(f"机读结果: {procs.artifact('results.json')}")
    return 0 if nfail == 0 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
