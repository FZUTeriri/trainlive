"""演练 4：长训规模验证（5000 step × 7 指标 × 8 卡）。

跑法：
    python tests/load/drill_longrun.py --json /tmp/drill4.json

验证点：
1. `Q3 metrics`：`decimation=none` 返回全部点；`max_points=2000` 的 minmax 降采样
   **不丢极值**（返回序列的 min/max 必须等于全量序列的 min/max）且点数在预算内；
2. `Q9 incremental`：`since_seq=0` 拿到首批；用返回的 `next_seq` 续订只拿到新增点（不重复）；
3. 长训规模下 `Q5 hw`（1000+ 采样 × 8 卡）与 `Q2` 详情的响应时间。
"""
from __future__ import annotations

import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server"))

from app.db import migrate  # noqa: E402

from harness import (  # noqa: E402
    Api, LatencyRecorder, ServerProcess, base_argparser, emit, envelope,
    hw_record, make_node, make_run, metrics_record, now_ms,
)

STEPS = 5000
HW_SAMPLES = 1200
KEYS = ["train/loss", "train/lr", "train/grad_norm", "train/iteration_time_ms",
        "train/consumed_samples", "train/global_batch_size"]


def main() -> int:
    parser = base_argparser("trainlive 长训规模验证（5000 step × 7 指标 × 8 卡）")
    parser.add_argument("--steps", type=int, default=STEPS)
    parser.add_argument("--hw-samples", type=int, default=HW_SAMPLES)
    parser.add_argument("--workers", type=int, default=4,
                        help="uvicorn worker 数（生产 docs/01 用 4）")
    args = parser.parse_args()

    suffix = uuid.uuid4().hex[:6]
    migrate.run_migrations(args.dsn)
    recorder = LatencyRecorder()
    result: dict = {"drill": "longrun", "args": vars(args), "generated_at_unix_ms": now_ms()}

    with ServerProcess(port=args.port, dsn_value=args.dsn, workers=args.workers) as server:
        api = Api(server.base_url)
        node = make_node(api, args.admin_token, f"load-long-{suffix}", cards=8)
        run = make_run(api, node, project=f"loadtest-long-{suffix}",
                       run_name=f"{node['node_id']}-long", total_steps=args.steps)
        run_id = run["run_id"]
        ingest = Api.for_node(server.base_url, node)

        # ---------- 播种 5000 step × 6–7 指标（含 val，每 50 step） ----------
        started = time.perf_counter()
        session = f"s-long-{suffix}"
        seq = 0
        seeded_points = 0
        for start in range(1, args.steps + 1, 1000):
            records = []
            for step in range(start, min(start + 1000, args.steps + 1)):
                seq += 1
                records.append(metrics_record(step=step, seq=seq))
            code, payload = ingest.post(
                f"/api/v1/runs/{run_id}/batches",
                envelope("train", records, node_id=node["node_id"], session_id=session,
                         seq_lo=records[0]["seq"], seq_hi=records[-1]["seq"]),
                recorder=recorder, name="POST /batches (seed 1000 metrics)")
            if code != 200:
                raise RuntimeError(f"seed failed: {code} {payload}")
            seeded_points += sum(len(r["values"]) for r in records)
        seed_seconds = time.perf_counter() - started

        # ---------- 播种硬件侧（8 卡 × N 采样） ----------
        hw_started = time.perf_counter()
        session = f"h-{suffix}"
        hseq = 0
        for start in range(0, args.hw_samples, 200):
            batch = []
            for index in range(start, min(start + 200, args.hw_samples)):
                hseq += 1
                batch.append(hw_record(node, channel="T1" if index % 3 else "T2", tick=index,
                                       sample_seq=hseq, seq=hseq,
                                       ts_ms=now_ms() - (args.hw_samples - index) * 5000))
            code, _ = ingest.post(
                f"/api/v1/runs/{run_id}/batches",
                envelope("hw", batch, node_id=node["node_id"], session_id=session,
                         seq_lo=batch[0]["seq"], seq_hi=batch[-1]["seq"]),
                recorder=recorder, name="POST /batches (seed hw)")
            if code != 200:
                raise RuntimeError("seed hw failed")
        hw_seed_seconds = time.perf_counter() - hw_started

        # ---------- ① Q3 全量 vs 降采样 ----------
        started = time.perf_counter()
        full = api.get(f"/api/v1/runs/{run_id}/metrics",
                       params={"metrics": ",".join(KEYS), "decimation": "none"},
                       recorder=recorder, name="GET Q3 full (none)")[1]
        full_seconds = time.perf_counter() - started
        full_by_key = {item["metric"]: item["points"] for item in full["streams"]["train"]}

        started = time.perf_counter()
        decimated = api.get(f"/api/v1/runs/{run_id}/metrics",
                            params={"metrics": ",".join(KEYS), "max_points": 2000,
                                    "decimation": "minmax"},
                            recorder=recorder, name="GET Q3 minmax 2000")[1]
        decimated_seconds = time.perf_counter() - started
        dec_by_key = {item["metric"]: item["points"] for item in decimated["streams"]["train"]}

        extremes = []
        for key in KEYS:
            full_points = full_by_key[key]
            dec_points = dec_by_key[key]
            full_values = [p[1] for p in full_points]
            dec_values = [p[1] for p in dec_points]
            extremes.append({
                "metric": key, "full_points": len(full_points), "decimated_points": len(dec_points),
                "full_min": min(full_values), "dec_min": min(dec_values),
                "full_max": max(full_values), "dec_max": max(dec_values),
                "min_preserved": abs(min(full_values) - min(dec_values)) < 1e-9,
                "max_preserved": abs(max(full_values) - max(dec_values)) < 1e-9,
            })
        result["q3"] = {
            "full_seconds": round(full_seconds, 4),
            "minmax_seconds": round(decimated_seconds, 4),
            "decimation_meta": decimated["decimation"],
            "series": extremes,
            "all_extremes_preserved": all(e["min_preserved"] and e["max_preserved"]
                                          for e in extremes),
            "points_within_budget": all(e["decimated_points"] <= 4000 for e in extremes),
        }

        # ---------- ② Q9 增量：首批 + 续订 ----------
        first = api.get(f"/api/v1/runs/{run_id}/incremental",
                        params={"since_seq": 0}, recorder=recorder,
                        name="GET Q9 first")[1]
        cursor = first["next_seq"]
        first_points = sum(len(s["points"]) for stream in first["metrics"]
                           for s in stream["series"])
        empty = api.get(f"/api/v1/runs/{run_id}/incremental",
                        params={"since_seq": cursor}, recorder=recorder,
                        name="GET Q9 no-change")[1]
        empty_points = sum(len(s["points"]) for stream in empty["metrics"] for s in stream["series"])

        # 追加 5 个新 step → 只应回这 5 个点
        session = f"s-long2-{suffix}"
        extra = [metrics_record(step=args.steps + i, seq=i + 1) for i in range(1, 6)]
        ingest.post(f"/api/v1/runs/{run_id}/batches",
                    envelope("train", extra, node_id=node["node_id"], session_id=session,
                             seq_lo=1, seq_hi=5))
        delta = api.get(f"/api/v1/runs/{run_id}/incremental",
                        params={"since_seq": cursor}, recorder=recorder,
                        name="GET Q9 delta")[1]
        delta_points = [p for stream in delta["metrics"] for s in stream["series"]
                        for p in s["points"]]
        result["q9"] = {
            "first_points": first_points,
            "first_next_seq": cursor,
            "no_change_points": empty_points,
            "delta_points": len(delta_points),
            "delta_steps": sorted(p[0] for p in delta_points),
            "delta_after_seq": delta["next_seq"],
            "cursor_monotonic": delta["next_seq"] >= cursor,
        }

        # ---------- ③ 长训规模下 Q5 / Q2 ----------
        hw = api.get(f"/api/v1/runs/{run_id}/hw",
                     params={"metrics": "util_pct,temp_celsius,power_watts", "cards": "all"},
                     recorder=recorder, name="GET Q5 long hw")[1]
        detail = api.get(f"/api/v1/runs/{run_id}", recorder=recorder, name="GET Q2 detail")[1]
        result["q5_q2"] = {
            "hw_cards": hw.get("cards"),
            "hw_series": len(hw["nodes"][node["node_id"]]["series"]),
            "hw_points": sum(len(s["points"]) for s in hw["nodes"][node["node_id"]]["series"]),
            "q2_last_step": detail.get("last_step"),
        }
        result["seed"] = {"metrics_points": seeded_points, "steps": args.steps,
                          "hw_samples": args.hw_samples,
                          "seed_seconds": round(seed_seconds, 2),
                          "hw_seed_seconds": round(hw_seed_seconds, 2)}
    result["latency"] = recorder.summary_all()
    emit(result, args.json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
