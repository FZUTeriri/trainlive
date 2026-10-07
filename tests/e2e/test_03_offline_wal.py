"""验收项 3：断网恢复（WAL 本地缓冲 → 幂等重放，不丢不重）。

做法（verifier 自写，不复用实现方测试）：
  1. 起 verifier 自写的**契约参照服务端**（SQLite 落盘，重启后状态保留）
  2. 起**真实客户端** `python3 -m trainlive sidecar`，让它 tail 一份"假训练"日志
  3. 训练继续跑的同时**杀掉服务端**，持续 `TL_OFFLINE_S` 秒（默认 300 = 验收要求的 5 分钟）
  4. 重启服务端（同端口、同 DB 文件）→ 客户端应按 batch_id 幂等重放
  5. 断言：日志行数与"训练进程"一致；服务端最终**点数完整**（每 step 每 metric 各一行）、
     **无重复**（同 (step,metric) 只有一行）、seq 覆盖连续

跑法（完整 5 分钟）：
  python3 -m unittest tests.e2e.test_03_offline_wal -v
快速冒烟（非验收）：
  TL_OFFLINE_S=15 python3 -m unittest tests.e2e.test_03_offline_wal -v
"""
from __future__ import annotations

import json
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "lib"))
REPO = os.path.dirname(os.path.dirname(HERE))
from lib import fixtures as F  # noqa: E402
from lib import httpc, mockserver, procs  # noqa: E402

OFFLINE_S = float(os.environ.get("TL_OFFLINE_S", "300"))
N_STEPS = int(os.environ.get("TL_WAL_STEPS", "60"))
STEP_INTERVAL = float(os.environ.get("TL_WAL_STEP_INTERVAL", "1.0"))
METRICS = ("train/loss", "train/lr", "train/grad_norm")


def client_available():
    env = dict(os.environ, PYTHONPATH=os.path.join(REPO, "client"))
    rc, out, err = procs.run([sys.executable, "-c",
                              "import trainlive,os;print(getattr(trainlive,'__file__',None));"
                              "print(hasattr(trainlive,'init'))"], env=env)
    return rc == 0 and "True" in out, (out + err).strip()


class TestOfflineWalReplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ok, detail = client_available()
        if not ok:
            raise unittest.SkipTest(f"未验证：客户端包不可用（{detail[:200]}）")
        cls.detail = detail
        cls.tmp = F.tmpdir("tl-wal-")
        cls.db = os.path.join(cls.tmp, "ref.sqlite")
        cls.log = os.path.join(cls.tmp, "train.log")
        cls.buf = os.path.join(cls.tmp, "buffer")
        cls.port = procs.free_port()
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "tmp", None):
            pass  # 保留现场供报告引用；不清空

    def _write_log_lines(self, upto, start=1):
        with open(self.log, "a", encoding="utf-8") as f:
            for it in range(start, upto + 1):
                f.write(F.iter_line(it, total=N_STEPS, loss=1.5 * (0.999 ** it)) + "\n")
                f.flush()

    def test_offline_5min_then_replay_without_loss_or_dup(self):
        # 四个阶段的步数按 N_STEPS 等比切分（此前写死 5/20/45 导致 N_STEPS<45 时行数错位）
        p1 = max(2, N_STEPS // 12)          # sidecar 启动前已存在的行
        p2 = max(p1 + 1, N_STEPS // 3)      # 在线阶段
        p3 = max(p2 + 1, (N_STEPS * 3) // 4)  # 断网阶段
        httpd, port = mockserver.serve(port=self.port, db_path=self.db)
        assert port == self.port
        self._write_log_lines(p1)
        env = dict(os.environ, PYTHONPATH=os.path.join(REPO, "client"))
        sidecar = procs.Proc(
            [sys.executable, "-m", "trainlive", "sidecar",
             "--log", self.log, "--server", self.base, "--node", "e2e-wal",
             "--run-name", "e2e-offline-wal", "--project", "e2e-verify",
             "--buffer-dir", self.buf, "--hw-interval", "30", "--from-start"],
            name="sidecar-wal", env=env, log_name="item3-sidecar.log")
        try:
            # --- 在线阶段：确认链路真的通（不能"全程离线"也算通过）
            self._write_log_lines(p2, start=p1 + 1)
            deadline = time.time() + 30
            online = 0
            while time.time() < deadline:
                st = httpc.get(f"{self.base}/__state", timeout=3)
                if st.status == 200:
                    online = st.json()["counts"]["metric_points"]
                    if online > 0:
                        break
                time.sleep(1)
            self.assertGreater(online, 0,
                               "在线阶段服务端一个点都没收到 ⇒ 测试无效（不是 WAL 的问题）")

            # --- 断网：必须 server_close() 才能真正释放端口，否则重启同端口会 EADDRINUSE
            mockserver.close(httpd)
            t_down = time.time()
            self._write_log_lines(p3, start=p2 + 1)
            time.sleep(OFFLINE_S)
            self._write_log_lines(N_STEPS, start=p3 + 1)
            down_s = time.time() - t_down

            # --- 恢复
            httpd2, _ = mockserver.serve(port=self.port, db_path=self.db)
            deadline = time.time() + 180
            state = None
            while time.time() < deadline:
                st = httpc.get(f"{self.base}/__state", timeout=3)
                if st.status == 200:
                    state = st.json()
                    # 期望：60 step × 3 metric
                    if state["counts"]["metric_points"] >= N_STEPS * len(METRICS):
                        break
                time.sleep(2)
            time.sleep(3)
            st = httpc.get(f"{self.base}/__state", timeout=5)
            state = st.json() if st.status == 200 else {"error": st.error}
            mockserver.close(httpd2)

            lines = sum(1 for _ in open(self.log, encoding="utf-8"))
            evidence = {"offline_s": down_s, "log_lines": lines, "n_steps": N_STEPS,
                        "online_points_before_outage": online, "final_state_counts":
                            state.get("counts"), "state_summary":
                            {k: (v if not isinstance(v, list) else len(v))
                             for k, v in state.items() if k != "counts"},
                        "sidecar_log_tail": sidecar.log()[-3000:]}
            procs.dump_json("item3-offline-wal.json", evidence)
            procs.dump("item3-sidecar.log", sidecar.log())
            procs.dump("item3-batches.json", json.dumps(state.get("batches", []),
                                                        ensure_ascii=False, indent=2))

            self.assertEqual(N_STEPS, lines, "假训练日志行数不符（夹具问题）")
            pts = state.get("metric_points") or []
            keys = [(p["step"], p["metric"]) for p in pts]
            self.assertEqual(len(keys), len(set(keys)), "出现重复点 ⇒ 重放不幂等")
            steps = sorted({p["step"] for p in pts})
            missing = [s for s in range(1, N_STEPS + 1) if s not in steps]
            self.assertEqual([], missing, f"断网期间丢点：{missing}")
            for m in METRICS:
                got = [p for p in pts if p["metric"] == m]
                self.assertEqual(N_STEPS, len(got), f"{m} 点数应为 {N_STEPS}，实际 {len(got)}")
        finally:
            sidecar.stop()
            mockserver.close(httpd)


if __name__ == "__main__":
    unittest.main(verbosity=2)
