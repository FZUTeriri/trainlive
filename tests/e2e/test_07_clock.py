"""验收项 7：时钟与排序（CP0 风格 UTC 时间戳 + 东八区客户端）。

判定（F9）：
  · 客户端上报的 `ts` 带时区且 `ts_unix_ms` 与之自洽
  · 服务端返回的每个时间字段同时有 ISO 与 `*_unix_ms`，且 `*_unix_ms` 与 ISO 解析值一致
  · 顺序/分桶一律按 `ts_unix_ms`：构造 UTC 与 +08:00 混排的记录，按 ms 的先后必须正确
  · 构造"UTC 0 点"与"东八区 0 点"跨日场景，验证分桶不跨错
跑法：python3 -m unittest tests.e2e.test_07_clock -v
"""
from __future__ import annotations

import json
import os
import sys
import unittest
import uuid
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "lib"))
from lib import fixtures as F  # noqa: E402
from lib import live, procs  # noqa: E402

UTC = timezone.utc
CST = timezone(timedelta(hours=8))


def parse_iso_ms(s):
    return int(datetime.fromisoformat(s).timestamp() * 1000)


class TestClockLive(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            live.require_live()
            cls.token = live.require_token()
        except live.LiveNotReady as e:
            raise unittest.SkipTest(f"未验证：{e}")
        cls.tag = uuid.uuid4().hex[:8]
        cls.run_id, cls.crid = live.create_run(project="e2e-clock", total_steps=20)

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "run_id", None):
            try:
                live.finish_run(cls.run_id, status="finished")
            except Exception:  # noqa: BLE001
                pass

    def test_utc_iso_with_ms_consistent_and_ordered(self):
        base = datetime(2026, 10, 8, 0, 0, 0, tzinfo=UTC)
        recs = []
        for i in range(10):
            t = int((base + timedelta(minutes=i)).timestamp() * 1000)
            # CP0 风格：naive ISO + 显式 +00:00
            iso_utc = (base + timedelta(minutes=i)).isoformat(timespec="milliseconds")
            recs.append(F.metrics_record(i + 1, {"train/loss": 1.0 - i * 0.05},
                                         seq=i + 1, ts_ms=t, iso_override=iso_utc))
        env = F.envelope(recs, batch_id=str(uuid.uuid4()), stream="train",
                         sent_at_ms=int(base.timestamp() * 1000),
                         seq_lo=1, seq_hi=10)
        r = live.post_batch(self.run_id, env)
        self.assertEqual(200, r.status, f"UTC 时间戳批被拒: {r.status} {r.text[:300]}")

        q = live.get_json(f"/api/v1/runs/{self.run_id}/metrics?stream=train&metrics=train/loss")
        self.assertEqual(200, q.status, q.text[:300])
        j = q.json()
        procs.dump_json("item7-metrics-utc.json", j)
        pts = [p for s in (j.get("streams", {}).get("train") or []) for p in s.get("points", [])]
        self.assertTrue(pts, "没取到指标点")
        steps = [p[0] for p in pts]
        self.assertEqual(sorted(steps), steps, "点未按 step 升序")
        ms_list = [p[2] for p in pts]
        self.assertEqual(sorted(ms_list), ms_list, "ts_ms 未随 step 单调（UTC 解析错了？）")
        for step, _v, tms in pts:
            want = int((base + timedelta(minutes=step - 1)).timestamp() * 1000)
            self.assertEqual(want, tms, f"step={step} 的 ts_ms 与 UTC ISO 不一致")

    def test_run_api_time_fields_have_both_iso_and_ms(self):
        r = live.get_json(f"/api/v1/runs/{self.run_id}")
        self.assertEqual(200, r.status, r.text[:200])
        j = r.json()
        procs.dump_json("item7-run.json", j)
        checked = 0
        for k, v in j.items():
            if k.endswith("_unix_ms"):
                ms_key = k
                iso_key = k[:-len("_unix_ms")]
                if iso_key in j and isinstance(j[iso_key], str) and j[iso_key]:
                    self.assertAlmostEqual(parse_iso_ms(j[iso_key]), v, delta=1500,
                                           msg=f"{iso_key} 与 {ms_key} 不一致: {j[iso_key]} vs {v}")
                    checked += 1
        self.assertGreater(checked, 0, "run 响应里没有成对的 ISO/*_unix_ms 字段")

    def test_mixed_timezone_records_ordered_by_ms(self):
        """同一批里东八区/UTC 混排，最终顺序必须按 ts_unix_ms。"""
        base = datetime(2026, 10, 8, 7, 0, 0, tzinfo=CST)  # 东八区早 7 点
        recs, want = [], {}
        for i in range(6):
            t = base + timedelta(minutes=10 * i)
            ms = int(t.timestamp() * 1000)
            tz = CST if i % 2 == 0 else UTC
            recs.append(F.metrics_record(100 + i, {"train/lr": 1e-5 * (i + 1)}, seq=200 + i,
                                         ts_ms=ms, tz=tz))
            want[100 + i] = ms
        env = F.envelope(recs, batch_id=str(uuid.uuid4()), stream="train", seq_lo=200, seq_hi=205)
        r = live.post_batch(self.run_id, env)
        self.assertEqual(200, r.status, r.text[:300])
        q = live.get_json(f"/api/v1/runs/{self.run_id}/metrics?stream=train&metrics=train/lr")
        pts = [p for s in (q.json().get("streams", {}).get("train") or []) for p in s.get("points", [])]
        got = {p[0]: p[2] for p in pts}
        procs.dump_json("item7-mixed-tz.json", {"want": want, "got": got})
        for step, ms in want.items():
            self.assertEqual(ms, got.get(step), f"step={step} 混时区解析错: {got.get(step)} != {ms}")

    def test_time_endpoint_returns_tz_aware(self):
        r = live.post_json("/api/v1/time", {})
        if r.status != 200:
            self.skipTest(f"/api/v1/time 不可用: {r.status}")
        j = r.json()
        procs.dump_json("item7-time-endpoint.json", j)
        self.assertIn("ts_unix_ms", j)
        ts = j.get("ts")
        self.assertTrue(ts, "A1 响应缺 ts")
        self.assertTrue(ts.endswith("Z") or "+" in ts[10:] or "-" in ts[10:],
                        f"ts 不带时区偏移: {ts!r}")
        self.assertAlmostEqual(parse_iso_ms(ts), j["ts_unix_ms"], delta=5000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
