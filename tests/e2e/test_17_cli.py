"""验收项 17（Lead 新增）：**CLI 入口可执行性** ——"能 import 不等于能用"。

背景：cp0-recon 真机发现 `python3 -m trainlive sidecar` 与 `doctor` **100% 崩溃**
（`Config.__init__() got an unexpected keyword argument`），而单元测试全绿。
本项用**真实子进程**验证入口可用（不复用实现方测试）。

判定：
  1. `python3 -m trainlive --help` / `sidecar --help` / `doctor --help` 退出码 **0**
  2. **真起一次 sidecar**（临时日志 + verifier 自写参照服务端）：进程存活、解析出指标、
     `SIGTERM` 干净收尾（非 SIGKILL、无 Traceback）
  3. `doctor --json` 输出可解析，且**失败项必须全是环境相关项**（在非节点机器上跑，
     token/ca/npu/root 目录缺失属预期）；在真实节点上则要求退出码 0（用 TL_DOCTOR_EXPECT_RC=0 开启）
跑法：
  python3 -m unittest tests.e2e.test_17_cli -v
  TL_DOCTOR_EXPECT_RC=0 python3 -m unittest tests.e2e.test_17_cli -v   # 在节点上跑
"""
from __future__ import annotations

import json
import os
import signal
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "lib"))
REPO = os.path.dirname(os.path.dirname(HERE))
from lib import fixtures as F  # noqa: E402
from lib import procs, sidecar  # noqa: E402

CLIENT_ENV = {"PYTHONPATH": os.path.join(REPO, "client")}
ENV_RELATED_CHECKS = {"node_id", "node_id_stability", "token_file", "ca_bundle", "buffer_dir",
                      "npu_info", "npu_watch", "npu_usages"}


class TestCliEntrypoints(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not os.path.exists(os.path.join(REPO, "client", "trainlive", "__main__.py")):
            raise unittest.SkipTest("未验证：client/trainlive/__main__.py 不存在（CLI 入口未落地）")

    def _run(self, args, timeout=60):
        return procs.run([sys.executable, "-m", "trainlive", *args],
                         timeout=timeout, env=CLIENT_ENV)

    def test_help_exit_zero(self):
        ev = []
        for args in (["--help"], ["sidecar", "--help"], ["doctor", "--help"]):
            rc, out, err = self._run(args)
            ev.append({"args": args, "rc": rc, "stdout_head": out[:400], "stderr_head": err[:400]})
            with self.subTest(args=" ".join(args)):
                self.assertEqual(0, rc,
                                 f"`python3 -m trainlive {' '.join(args)}` 退出码 {rc}\n"
                                 f"stderr={err[:600]}")
                self.assertNotIn("Traceback", err + out,
                                 f"`{' '.join(args)}` 出现 Traceback（入口崩了）")
        procs.dump_json("item17-cli-help.json", ev)

    def test_doctor_json_runs_and_failures_are_environmental(self):
        rc, out, err = self._run(["doctor", "--skip-network", "--json"], timeout=90)
        procs.dump("item17-doctor.json.raw", f"rc={rc}\n--- stdout ---\n{out}\n--- stderr ---\n{err}")
        self.assertNotIn("Traceback", err + out, "doctor 出现 Traceback")
        # 解析 JSON（容忍前面混有日志行）
        payload = None
        for i in range(len(out)):
            if out[i] == "{":
                try:
                    payload = json.loads(out[i:])
                    break
                except Exception:  # noqa: BLE001
                    continue
        self.assertIsNotNone(payload, f"doctor --json 未输出可解析 JSON:\n{out[:800]}")
        procs.dump_json("item17-doctor.json", payload)

        checks = payload.get("checks") or payload.get("results") or []
        self.assertTrue(checks, f"doctor JSON 缺少 checks: {list(payload)[:10]}")
        failed = [c for c in checks if str(c.get("status", "")).lower() in ("fail", "failed", "error")]
        non_env = [c for c in failed if c.get("name") not in ENV_RELATED_CHECKS]
        procs.dump_json("item17-doctor-failures.json",
                        {"failed": [c.get("name") for c in failed],
                         "non_environmental": [c.get("name") for c in non_env]})
        self.assertEqual([], non_env,
                         f"doctor 失败项里出现了**非环境相关**检查（真 bug）: "
                         f"{[c.get('name') for c in non_env]}")
        if os.environ.get("TL_DOCTOR_EXPECT_RC") == "0":
            self.assertEqual(0, rc, f"节点上 doctor 应退出 0，实测 {rc}")

    def test_real_sidecar_start_parse_and_sigterm(self):
        """真起 sidecar：存活 → 解析出指标 → SIGTERM 干净收尾。"""
        sc = sidecar.SidecarRun(run_name="e2e-cli-smoke", hw_interval=3600)
        sc.start_server().write_config("train_iters: 20\nval_interval: 0\n")
        sc.write_lines([F.iter_line(0, total=20)])          # 占位，等价于日志已存在
        p = sc.start_sidecar(extra=["--max-seconds", "14", "--finish-idle-gap", "3",
                                    "--no-hw"])
        try:
            # 真实用法：sidecar 起来之后训练才继续写日志（tail 增量）
            time.sleep(1.5)
            sc.write_lines([F.iter_line(i, total=20) for i in range(1, 21)])
            time.sleep(4)
            alive_after_4s = p.alive()
            state = sc.state()
            pts = len(state.get("metric_points") or [])
            log_early = p.log()
            # SIGTERM 干净收尾
            t0 = time.time()
            rc = p.stop(sig=signal.SIGTERM, timeout=20)
            term_s = time.time() - t0
            log = p.log()
            sc.dump("item17-sidecar-smoke.json",
                    {"alive_after_4s": alive_after_4s, "points_while_running": pts,
                     "sigterm_rc": rc, "sigterm_seconds": round(term_s, 2),
                     "traceback": "Traceback" in log,
                     "log_tail": log[-3000:]})
            sc.stop()
            self.assertTrue(alive_after_4s,
                            f"sidecar 启动 4 s 后已退出（CLI 起不来）\n日志:\n{log_early[-1500:]}")
            self.assertNotIn("Traceback", log,
                             f"sidecar 运行中出现 Traceback:\n{log[-1500:]}")
            self.assertGreater(pts, 0,
                               "sidecar 运行 4 s 后服务端 0 个指标点 ⇒ 解析/上报链路没通")
            self.assertIsNotNone(rc, "SIGTERM 后 20 s 仍未退出（收尾卡死）")
            self.assertNotEqual(-9, rc, "SIGTERM 20 s 未收尾，被 SIGKILL 强杀")
        finally:
            sc.stop()

    def test_sidecar_crash_regression_config_kwarg(self):
        """回归：曾因 `Config.__init__() got an unexpected keyword argument` 100% 崩溃。"""
        sc = sidecar.SidecarRun(run_name="e2e-cli-kwarg", hw_interval=3600)
        sc.start_server().write_config("train_iters: 5\nval_interval: 0\n")
        sc.write_lines([F.iter_line(i, total=5) for i in range(1, 6)])
        p = sc.start_sidecar(extra=["--max-seconds", "8", "--finish-idle-gap", "2", "--no-hw"])
        try:
            time.sleep(3)
            log = p.log()
            alive = p.alive()
            p.stop()
            sc.stop()
            bad = [l for l in log.splitlines()
                   if "unexpected keyword argument" in l or "TypeError" in l]
            procs.dump("item17-sidecar-kwarg.log", log)
            self.assertEqual([], bad, "sidecar 仍因参数错误崩溃: " + "\n".join(bad[:5]))
            self.assertTrue(alive, f"sidecar 3 s 内退出:\n{log[-1500:]}")
        finally:
            sc.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
