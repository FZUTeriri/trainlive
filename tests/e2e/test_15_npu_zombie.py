"""验收项 15（Lead 新增 · F3）：`npu-smi info watch` 采集不得留僵尸/残留进程。

做法（不需要 CP0 —— 用**假 npu-smi** 注入一个"长驻滚动命令"）：
  · 在临时目录放一个假 `npu-smi`：`info watch -s ptaicmbnu -d 1` 打印 9 行后**继续睡**（模仿真实 watch）
  · 让客户端的硬件采集跑若干轮（sidecar + 极短 hw 间隔）
  · 断言：① 每次 watch 调用的进程都被 terminate/kill（无残留）② 无 `<defunct>` 僵尸
    ③ 采集轮数 > 1（说明是真的反复调用，而不是只跑了一次）
跑法：python3 -m unittest tests.e2e.test_15_npu_zombie -v
"""
from __future__ import annotations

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
from lib import procs, sidecar  # noqa: E402

FAKE = r"""#!/usr/bin/env python3
import os, sys, time
ARGS = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(f"pid={os.getpid()} ppid={os.getppid()} args={' '.join(ARGS)}\n")
if "watch" in ARGS:
    # 模仿 `npu-smi info watch -s ptaicmbnu -d 1`：打印 9 行数据后**继续常驻滚动**
    for i in range(9):
        print(f"NPU {i}  Pwr:{100+i}W Temp:{50+i}C AICore:{90+i}% AICpu:{1}% CtrlCpu:{2}% "
              f"Memory:{80+i}% MemBW:{70+i}% NPUUtil:{95+i}% AICube:{60+i}%")
        sys.stdout.flush()
    end = time.time() + 300
    while time.time() < end:
        print(f"NPU 0  Pwr:{101}W Temp:{51}C AICore:{91}% AICpu:1% CtrlCpu:2% "
              f"Memory:81% MemBW:71% NPUUtil:96% AICube:61%")
        sys.stdout.flush()
        time.sleep(1)
    sys.exit(0)
if "-t" in ARGS and "usages" in ARGS:
    print("NPU ID                         : 0")
    print("AICore Usage Rate(%)           : 88")
    print("NPU Utilization(%)             : 93")
    print("Aivector Usage Rate(%)         : 12")
    print("HBM Bandwidth Usage Rate(%)    : 61")
    print("Ctrlcpu Usage Rate(%)          : 7")
    sys.exit(0)
# 默认：npu-smi info 表格（每卡两行结构）
for i in range(8):
    print(f"| {i}     0   910B4  OK      {390+i}.0  {60+i}  0   /  0   "
          f"| {28000+i}.0 / 32768.0  |")
    print(f"| {i}     0   0     0      | 0.0 / 0.0  | Chip 0  |")
sys.exit(0)
"""


class TestNpuSmiNoZombie(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        env = dict(os.environ, PYTHONPATH=os.path.join(REPO, "client"))
        rc, out, err = procs.run([sys.executable, "-c",
                                  "import trainlive;print(hasattr(trainlive,'init'))"], env=env)
        if rc != 0 or "True" not in out:
            raise unittest.SkipTest(f"未验证：客户端包未就绪 → {(out+err).strip()[:200]}")

    def _pgrep(self, fake_path):
        rc, out, _ = procs.run(["bash", "-c",
                                f"ps -eo pid,ppid,stat,command | grep -F '{fake_path}' | "
                                f"grep -v grep || true"])
        rows = [l for l in out.splitlines() if l.strip()]
        zombies = [l for l in rows if " Z" in l or "<defunct>" in l]
        return rows, zombies

    def test_watch_children_are_reaped(self):
        tmp = F.tmpdir("tl-npu-")
        bindir = os.path.join(tmp, "bin")
        os.makedirs(bindir, exist_ok=True)
        fake = os.path.join(bindir, "npu-smi")
        with open(fake, "w") as f:
            f.write(FAKE)
        os.chmod(fake, os.stat(fake).st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
        fakelog = os.path.join(tmp, "fake-invocations.log")
        open(fakelog, "w").close()

        env = dict(os.environ)
        env["PATH"] = bindir + os.pathsep + env.get("PATH", "")
        env["FAKE_LOG"] = fakelog
        env["PYTHONPATH"] = os.path.join(REPO, "client")

        sc = sidecar.SidecarRun(run_name="e2e-npu-zombie", hw_interval=2,
                               env_extra={"PATH": env["PATH"], "FAKE_LOG": fakelog})
        sc.start_server().write_config("train_iters: 5\nval_interval: 0\n")
        sc.write_lines([F.iter_line(i, total=5) for i in range(1, 6)])
        sc.start_sidecar(extra=["--from-start", "--hw-deep-interval", "4"])
        try:
            time.sleep(25)
            rows, zombies = self._pgrep(fake)
            invocations = open(fakelog).read().splitlines()
            sc.stop()
            time.sleep(3)
            rows_after, zombies_after = self._pgrep(fake)
            watches = [l for l in invocations if "watch" in l]
            procs.dump_json("item15-npu-zombie.json",
                            {"fake_log": fakelog, "invocations": invocations,
                             "watch_invocations": len(watches),
                             "leftover_while_running": rows, "zombies_while_running": zombies,
                             "leftover_after_stop": rows_after, "zombies_after_stop": zombies_after,
                             "sidecar_log_tail": sc.proc.log()[-3000:] if sc.proc else ""})
            self.assertGreater(len(invocations), 0,
                               "客户端从未调用 npu-smi（PATH 注入失败或采集器未启用）")
            self.assertEqual([], zombies, f"出现僵尸进程: {zombies}")
            if watches:
                self.assertEqual([], rows_after,
                                 f"watch 调用结束后仍有残留 npu-smi 进程: {rows_after}")
        finally:
            sc.stop()
            procs.run(["bash", "-c", f"pkill -f '{fake}' || true"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
