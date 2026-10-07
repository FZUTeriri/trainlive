"""验收项 20（Lead 新增）：**记录类型全量对拍** —— 客户端造的每一种记录都要能过服务端校验。

背景：真机上 `run.finish` 漏了 `record_id` → 收尾批被服务端 400 拒（服务端是对的，客户端有 bug）。
契约一致性如果只看"端点/签名存在"，这类 bug 抓不到 —— 必须**可执行化**：
用**客户端自己的 records 构造器**造 9 种记录 → 放进**客户端自己的 envelope** → POST 到真实服务端
→ 断言 `rejected == []`。

跑法：python3 -m unittest tests.e2e.test_20_record_reconcile -v
"""
from __future__ import annotations

import json
import os
import sys
import time
import unittest
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "lib"))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(REPO, "client"))
from lib import live, procs, target  # noqa: E402

REQUIRED_RECORD_KEYS = ("type", "record_id", "seq", "ts", "ts_unix_ms", "mono_ns")


def _cards(n=2):
    import trainlive.records as R
    return [R.card(card_id=i, npu_id=i, chip_id=0, health="OK", bus_id=f"0000:{0x81+i:02x}:00.0",
                   util_pct=90 + i, aicore_pct=88, aivector_pct=11, hbm_bw_pct=60,
                   ctrlcpu_pct=5, hbm_used_mb=28000.0, hbm_total_mb=32768.0,
                   temp_celsius=60.0, power_watts=380.0) for i in range(n)]


def build_all(node_id):
    """用**客户端自己的构造器**造全 9 种记录（返回 {类型: record}）。"""
    import trainlive.records as R
    ident = {"dmi_serial": "E2E-SERIAL", "boot_id": str(uuid.uuid4()), "hostname": "e2e-host",
             "pod_ip": "127.0.0.1"}
    counters = R.empty_counters()
    return {
        "run.register": R.run_register(seq=1, client_run_id=f"e2e-rec-{uuid.uuid4().hex[:8]}",
                                       run_name="e2e-rec-types", project="e2e-reconcile",
                                       node_id=node_id, identity=ident,
                                       launcher={"cwd": "/e2e", "command": "python3 x.py",
                                                 "log_path": "/e2e/train.log"},
                                       framework={"name": "MindSpeed-MM"}, status="running"),
        "metrics": R.metrics(seq=2, stream="train", step=1,
                             values={"train/loss": 1.5, "train/lr": 1e-5,
                                     "train/grad_norm": 1.2}),
        "event": R.event(seq=3, kind="checkpoint.saved", step=1, message="ok",
                         payload={"path": "/e2e/save/iter_1"}),
        "hw.sample": R.hw_sample(seq=4, node_id=node_id, sample_seq=1, interval_s=15.0,
                                 sample_duration_ms=800.0, partial=False, cards=_cards(),
                                 host={"cpu_util_pct": 40.0, "mem_used_mb": 1.0,
                                       "mem_total_mb": 2.0}),
        "sys.snapshot": R.sys_snapshot(seq=5, node_id=node_id,
                                      # 服务端按 docs/02 §2.6 要求 host.hostname/os/arch 三个字符串
                                      host={"hostname": "e2e-host", "os": "openEuler 24.03",
                                            "kernel": "5.10.0", "arch": "aarch64",
                                            "cpu_model": "aarch64", "cpu_cores": 192,
                                            "mem_total_mb": 524288},
                                      accelerator={"vendor": "Ascend", "model": "910B4",
                                                   "count": 2},
                                      software={"driver": "25.5.1", "cann": "8.0"}),
        # kind 必须是 docs/02 §2.7 的枚举值（服务端 ASSET_KINDS 与文档逐字一致）
        "asset.register": R.asset_register(seq=6, asset_id=None, kind="checkpoint.dcp",
                                           name="iter_1", path="/e2e/save/iter_1",
                                           location={"storage": "local", "node_id": node_id},
                                           size_bytes=1024, file_count=3,
                                           largest_file_bytes=512, manifest_sha256=None,
                                           step=1, format="dcp"),
        "dataset.register": R.dataset_register(seq=7, dataset_id=None, name="e2e-ds",
                                               role="train", fmt="jsonl",
                                               path="/e2e/data/x.jsonl",
                                               location={"storage": "local", "node_id": node_id},
                                               file_count=1, size_bytes=10,
                                               sha256="a" * 64),
        "run.heartbeat": R.run_heartbeat(seq=8, status="running", last_step=1, total_steps=10,
                                         consumed_samples=64, counters=counters,
                                         client_state={"hw_interval_s": 15}),
        "run.finish": R.run_finish(seq=9, status="finished", exit_code=0,
                                   started_at_ms=int(time.time() * 1000) - 60000,
                                   last_step=10, total_steps=10, best_metric=None,
                                   summary={}, counters=counters),
    }


class TestRecordTypeReconcile(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            live.require_live()
            cls.token = live.ensure_node_token(target.node_id())
        except live.LiveNotReady as e:
            raise unittest.SkipTest(f"未验证：{e}")
        cls.node = target.node_id()
        cls.run_id, _ = live.create_run(project="e2e-reconcile", total_steps=10)

    def test_every_record_type_accepted_by_server(self):
        import trainlive.records as R
        recs = build_all(self.node)
        # 1) 客户端构造的每条记录必须含必备键（record_id 缺失正是真机踩过的坑）
        missing = {k: [f for f in REQUIRED_RECORD_KEYS if f not in v] for k, v in recs.items()}
        missing = {k: v for k, v in missing.items() if v}
        procs.dump_json("item20-built-records.json",
                        {k: {kk: vv for kk, vv in v.items()} for k, v in recs.items()})
        self.assertEqual({}, missing,
                         f"客户端构造的记录缺必备键（服务端会拒）: {missing}")

        # 2) 逐个单独成批提交 → 断言 0 rejected
        results = []
        for rtype, rec in recs.items():
            if rtype == "run.register":
                continue  # run 已建，见下一用例
            env = R.envelope(session_id=f"s-e2e-{uuid.uuid4().hex[:6]}", node_id=self.node,
                             stream={"metrics": "train", "event": "events", "hw.sample": "hw",
                                     "sys.snapshot": "sys", "asset.register": "asset",
                                     "dataset.register": "dataset",
                                     "run.heartbeat": "run", "run.finish": "run"}[rtype],
                             records=[rec], seq_lo=rec["seq"], seq_hi=rec["seq"])
            r = live.post_batch(self.run_id, env, token=self.token)
            body = r.json() if r.status == 200 else {"raw": r.text[:300]}
            results.append({"type": rtype, "status": r.status, "body": body})
            with self.subTest(record=rtype):
                self.assertEqual(200, r.status, f"{rtype} 被拒: {r.status} {r.text[:300]}")
                self.assertEqual([], body.get("rejected", []),
                                 f"{rtype} 被 rejected: {body.get('rejected')}")
                self.assertGreaterEqual(sum((body.get("applied") or {}).values()), 1,
                                        f"{rtype} 未被 applied: {body}")
        procs.dump_json("item20-reconcile.json", results)

    def test_poison_record_is_blocked_by_preflight(self):
        """必死记录不得被发出：**builder 允许漏 sha256，但 preflight 必须拦下**。

        发现（🟡 低，已缓解）：客户端 `dataset_register()` 的 `sha256` 默认 None，
        而服务端（docs/02 §2.8 标 ✔）必拒 → builder 层仍能造出必死记录。
        但 client-pkg 新增的 `trainlive.preflight` 在写 WAL 前会拦下它：
        实测 `preflight.check(rec)` → `(False, 'missing_field: sha256')`。
        因此本用例断言的是**不变量**：要么 builder 补全，要么 preflight 拦住。
        """
        import trainlive.records as R
        import trainlive.preflight as P
        rec = R.dataset_register(seq=1, dataset_id=None, name="x", role="train", fmt="jsonl",
                                 path="/e2e/x.jsonl",
                                 location={"storage": "local", "node_id": self.node})
        v = rec.get("sha256")
        try:
            ok, reason = P.check(rec)
        except Exception as e:  # noqa: BLE001
            ok, reason = None, f"{type(e).__name__}: {e}"
        procs.dump_json("item20-dataset-builder.json",
                        {"sha256": v, "preflight_ok": ok, "preflight_reason": reason})
        if isinstance(v, str) and len(v) == 64:
            self.assertRegex(v, r"^[0-9a-f]{64}$")
            return
        self.assertFalse(ok, "builder 未补 sha256 且 preflight 放行 → 必死记录会进入 WAL（会 400 入 dead/）")
        self.assertIn("sha256", str(reason),
                      f"preflight 拒绝原因应指明 sha256，实际: {reason!r}")

    def test_run_register_accepted(self):
        import trainlive.records as R
        rec = build_all(self.node)["run.register"]
        r = live.post_json("/api/v1/runs", rec, token=self.token)
        procs.dump_json("item20-run-register.json", {"status": r.status, "body": r.text[:400]})
        self.assertIn(r.status, (200, 201), f"run.register 被拒: {r.status} {r.text[:300]}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
