"""演练 1+2+4：持续写入（3 节点真实三级通道节奏）+ 并发读（10×Q9 + 2×大曲线）。

跑法（容器内，见 tests/load/README.md）：
    python tests/load/drill_write_read.py --factor 100 --hours 2 --json /tmp/drill1.json

要点：
- **真实 uvicorn 子进程 + 真实 HTTP**（httpx 连接池），不是 TestClient。
- 写入节奏按 F3 v1.1 三级通道：T1 5 s / T2 12 s / T3 600 s，按 `--factor` 压缩；报告里给出换算。
- 读取与写入**同时进行**（这是本演练的核心）；另做一轮"纯读基线"用于对比"被写入拖慢多少"。
- 长训曲线（5000 step × 7 指标）在并发阶段之前先播种好，供 2 个"打开大曲线"的读线程使用。
"""
from __future__ import annotations

import random
import sys
import threading
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server"))

from app.db import migrate  # noqa: E402

from harness import (  # noqa: E402
    Api, CHANNEL_INTERVAL_S, Counter, LatencyRecorder, PgMonitor, ServerProcess,
    base_argparser, emit, envelope, make_node, make_run, metrics_record, new_id, now_ms,
    hw_record, running_threads,
)

NODE_SPECS = [("cp0", 8), ("npu1", 8), ("qwen6", 4)]
HW_BATCH_RECORDS = 8          # 与客户端一致：8 条或 0.5 s（加速后）flush
HW_BATCH_WAIT_S = 0.5
METRIC_BATCH_RECORDS = 20     # 与客户端一致：20 条或 2 s
METRIC_BATCH_WAIT_S = 2.0
LONG_RUN_STEPS = 5000
LONG_RUN_KEYS = ["train/loss", "train/lr", "train/grad_norm", "train/iteration_time_ms",
                 "train/consumed_samples", "train/global_batch_size"]


def seed_long_run(api: Api, node: dict, *, project: str, steps: int,
                  recorder: LatencyRecorder) -> dict:
    """播种长训：5000 step × 6–7 指标（分批 1000，符合 max_batch_records）。"""
    run = make_run(api, node, project=project, run_name=f"longrun-{steps}", total_steps=steps)
    ingest = Api.for_node(str(api.client.base_url), node)
    session = f"s-long-{uuid.uuid4().hex[:8]}"
    seq = 0
    for start in range(1, steps + 1, 1000):
        records = []
        for step in range(start, min(start + 1000, steps + 1)):
            seq += 1
            records.append(metrics_record(step=step, seq=seq))
        code, payload = ingest.post(
            f"/api/v1/runs/{run['run_id']}/batches",
            envelope("train", records, node_id=node["node_id"], session_id=session,
                     seq_lo=records[0]["seq"], seq_hi=records[-1]["seq"]),
            recorder=recorder, name="POST /batches (seed metrics)")
        if code != 200:
            raise RuntimeError(f"seed metrics failed: {code} {payload}")
    # 长训的硬件侧：1000 条采样（1 批），让 HW 曲线在长 run 下也有数据
    session = f"s-longhw-{uuid.uuid4().hex[:8]}"
    records = [hw_record(node, channel="T1", tick=i, sample_seq=i + 1, seq=i + 1,
                         ts_ms=now_ms() - (1000 - i) * 5000) for i in range(1000)]
    ingest.post(f"/api/v1/runs/{run['run_id']}/batches",
                envelope("hw", records, node_id=node["node_id"], session_id=session,
                         seq_lo=1, seq_hi=1000),
                recorder=recorder, name="POST /batches (seed hw)")
    ingest.close()
    return run


def node_writer(server_url: str, node: dict, stop: threading.Event, deadline: float,
                factor: float, recorder: LatencyRecorder, counters: Counter) -> None:
    """一个节点的三级通道写入线程（内部按客户端批策略 flush）。"""
    api = Api(server_url, token=node["token"])
    session = f"s-{node['node_id']}-{uuid.uuid4().hex[:8]}"
    seq = 0
    sample_seq = 0
    pending: list[dict] = []
    last_flush = time.perf_counter()
    schedule = {channel: time.perf_counter() for channel in CHANNEL_INTERVAL_S}
    intervals = {channel: seconds / factor for channel, seconds in CHANNEL_INTERVAL_S.items()}
    tick = 0
    try:
        while not stop.is_set() and time.perf_counter() < deadline:
            now = time.perf_counter()
            for channel in ("T1", "T2", "T3"):
                if now >= schedule[channel]:
                    tick += 1
                    seq += 1
                    sample_seq += 1
                    pending.append(hw_record(node, channel=channel, tick=tick,
                                             sample_seq=sample_seq, seq=seq))
                    schedule[channel] = now + intervals[channel]
            now = time.perf_counter()
            if pending and (len(pending) >= HW_BATCH_RECORDS or now - last_flush >= HW_BATCH_WAIT_S):
                batch = pending
                pending = []
                last_flush = now
                code, payload = api.post(
                    f"/api/v1/runs/{node['run_id']}/batches",
                    envelope("hw", batch, node_id=node["node_id"], session_id=session,
                             seq_lo=batch[0]["seq"], seq_hi=batch[-1]["seq"]),
                    recorder=recorder, name="POST /batches (hw)")
                counters.add("hw_records", len(batch))
                counters.add("hw_batch_ok" if code == 200 else "hw_batch_err")
            time.sleep(0.005)
        if pending:
            api.post(f"/api/v1/runs/{node['run_id']}/batches",
                     envelope("hw", pending, node_id=node["node_id"], session_id=session,
                              seq_lo=pending[0]["seq"], seq_hi=pending[-1]["seq"]),
                     recorder=recorder, name="POST /batches (hw)")
            counters.add("hw_records", len(pending))
    finally:
        api.close()


def run_writer(server_url: str, node: dict, run: dict, stop: threading.Event, deadline: float,
               factor: float, recorder: LatencyRecorder, counters: Counter) -> None:
    """训练指标写入线程（每 step 一条，7 个键；45 s/step ÷ factor）。"""
    api = Api(server_url, token=node["token"])
    session = f"m-{node['node_id']}-{uuid.uuid4().hex[:8]}"
    interval = 45.0 / factor
    seq = 0
    step = 0
    pending: list[dict] = []
    last_flush = time.perf_counter()
    next_step = time.perf_counter()
    try:
        while not stop.is_set() and time.perf_counter() < deadline:
            now = time.perf_counter()
            if now >= next_step and step < run["total_steps"]:
                step += 1
                seq += 1
                pending.append(metrics_record(step=step, seq=seq))
                next_step = now + interval
            now = time.perf_counter()
            if pending and (len(pending) >= METRIC_BATCH_RECORDS
                            or now - last_flush >= METRIC_BATCH_WAIT_S):
                batch = pending
                pending = []
                last_flush = now
                code, _ = api.post(
                    f"/api/v1/runs/{run['run_id']}/batches",
                    envelope("train", batch, node_id=node["node_id"], session_id=session,
                             seq_lo=batch[0]["seq"], seq_hi=batch[-1]["seq"]),
                    recorder=recorder, name="POST /batches (metrics)")
                counters.add("metric_records", len(batch))
                counters.add("metric_batch_ok" if code == 200 else "metric_batch_err")
            time.sleep(0.005)
        if pending:
            api.post(f"/api/v1/runs/{run['run_id']}/batches",
                     envelope("train", pending, node_id=node["node_id"], session_id=session,
                              seq_lo=pending[0]["seq"], seq_hi=pending[-1]["seq"]),
                     recorder=recorder, name="POST /batches (metrics)")
            counters.add("metric_records", len(pending))
    finally:
        api.close()


def q9_reader(server_url: str, run_ids: list[str], stop: threading.Event, deadline: float,
              interval_s: float, recorder: LatencyRecorder, counters: Counter,
              max_requests: int | None = None) -> None:
    """浏览器增量轮询：`since_seq` 用上一次的 `next_seq`（真实 UI 行为）。"""
    api = Api(server_url)
    cursor = 0
    run_id = random.choice(run_ids)
    sent = 0
    try:
        while not stop.is_set() and time.perf_counter() < deadline:
            if max_requests is not None and sent >= max_requests:
                break
            code, payload = api.get(f"/api/v1/runs/{run_id}/incremental",
                                    params={"since_seq": cursor, "max_points": 2000},
                                    recorder=recorder, name="GET Q9 incremental")
            if code == 200:
                cursor = payload.get("next_seq", cursor)
                counters.add("q9_ok")
                counters.add("q9_records", len(payload.get("events") or []))
            else:
                counters.add("q9_err")
            sent += 1
            if interval_s > 0:
                stop.wait(interval_s)
    finally:
        api.close()


def big_curve_reader(server_url: str, run_id: str, stop: threading.Event, deadline: float,
                     interval_s: float, recorder: LatencyRecorder, counters: Counter,
                     max_requests: int | None = None) -> None:
    """打开长训大曲线：7 条序列 × max_points=2000（minmax 降采样）。"""
    api = Api(server_url)
    sent = 0
    try:
        while not stop.is_set() and time.perf_counter() < deadline:
            if max_requests is not None and sent >= max_requests:
                break
            code, payload = api.get(
                f"/api/v1/runs/{run_id}/metrics",
                params={"metrics": ",".join(LONG_RUN_KEYS), "max_points": 2000,
                        "decimation": "minmax"},
                recorder=recorder, name="GET Q3 big curve")
            if code == 200:
                counters.add("q3_ok")
                counters.add("q3_points",
                             sum(len(s["points"]) for s in payload["streams"].get("train", [])))
            else:
                counters.add("q3_err")
            sent += 1
            if interval_s > 0:
                stop.wait(interval_s)
    finally:
        api.close()


def main() -> int:
    parser = base_argparser("trainlive 负载演练 1+2+4：持续写入 + 并发读 + 长训曲线")
    parser.add_argument("--reader-interval", type=float, default=1.0,
                        help="Q9 轮询间隔（真实 UI 是 2 s；默认 1 s 更密 → 更保守）")
    parser.add_argument("--curve-interval", type=float, default=2.0,
                        help="大曲线重开间隔（真实用户不会 2 s 重开一次 → 保守上界）")
    parser.add_argument("--baseline-q9", type=int, default=200, help="纯读基线的 Q9 请求数")
    parser.add_argument("--baseline-curve", type=int, default=20, help="纯读基线的曲线请求数")
    parser.add_argument("--workers", type=int, default=4,
                        help="uvicorn worker 数（生产 docs/01 用 4）")
    args = parser.parse_args()

    suffix = uuid.uuid4().hex[:6]
    migrate.run_migrations(args.dsn)
    monitor = PgMonitor(args.dsn)
    result: dict = {"drill": "write_read", "args": vars(args), "generated_at_unix_ms": now_ms()}

    with ServerProcess(port=args.port, dsn_value=args.dsn, workers=args.workers) as server:
        admin = Api(server.base_url)
        nodes = []
        for name, cards in NODE_SPECS:
            node = make_node(admin, args.admin_token, f"load-{name}-{suffix}", cards=cards)
            nodes.append(node)
        project = f"loadtest-{suffix}"
        runs = []
        for node in nodes:
            run = make_run(admin, node, project=project,
                           run_name=f"{node['node_id']}-train", total_steps=10_000)
            node["run_id"] = run["run_id"]
            runs.append(run)
        result["nodes"] = [{"node_id": n["node_id"], "cards": n["cards"]} for n in nodes]
        result["active_run_ids"] = [r["run_id"] for r in runs]

        seed_recorder = LatencyRecorder()
        long_run = seed_long_run(admin, nodes[0], project=project, steps=LONG_RUN_STEPS,
                                 recorder=seed_recorder)
        result["long_run"] = {"run_id": long_run["run_id"], "steps": LONG_RUN_STEPS,
                              "metrics": len(LONG_RUN_KEYS)}
        result["seed_latency"] = seed_recorder.summary_all()
        print(f"[setup] 3 节点 {sum(n['cards'] for n in nodes)} 卡；"
              f"长训 run {LONG_RUN_STEPS} step × {len(LONG_RUN_KEYS)} 指标已播种")

        # ---------------- 阶段 A：纯读基线（无写入） ----------------
        baseline = LatencyRecorder()
        baseline_counters = Counter()
        duration_baseline = max(3.0, args.baseline_q9 / 10 * 0.05 + 2.0)
        deadline_a = time.perf_counter() + duration_baseline
        with running_threads(
            [lambda stop, i=i: q9_reader(server.base_url, [r["run_id"] for r in runs], stop,
                                         deadline_a, 0.0, baseline, baseline_counters,
                                         max_requests=args.baseline_q9 // 10)
             for i in range(10)]
            + [lambda stop: big_curve_reader(server.base_url, long_run["run_id"], stop,
                                             deadline_a, 0.0, baseline, baseline_counters,
                                             max_requests=args.baseline_curve // 2)
               for _ in range(2)],
            name="baseline",
        ) as stop_a:
            # 让读线程把预算内的请求跑完（running_threads 只负责并发与收尾，不负责计时）
            stop_a.wait(duration_baseline + 3.0)
        result["baseline_reads"] = baseline.summary_all()
        print(f"[baseline] 纯读: {result['baseline_reads']}")

        # ---------------- 阶段 B：写入 + 读取同时进行 ----------------
        concurrent = LatencyRecorder()
        counters = Counter()
        duration_b = args.hours * 3600.0 / args.factor
        deadline_b = time.perf_counter() + duration_b
        monitor.start(interval_s=0.25)
        with running_threads(
            [lambda stop, node=node, run=run: node_writer(
                server.base_url, node, stop, deadline_b, args.factor, concurrent, counters)
             for node, run in zip(nodes, runs)]
            + [lambda stop, node=node, run=run: run_writer(
                server.base_url, node, run, stop, deadline_b, args.factor, concurrent, counters)
               for node, run in zip(nodes, runs)]
            + [lambda stop, i=i: q9_reader(server.base_url, [r["run_id"] for r in runs], stop,
                                           deadline_b, args.reader_interval, concurrent, counters)
               for i in range(10)]
            + [lambda stop: big_curve_reader(server.base_url, long_run["run_id"], stop,
                                             deadline_b, args.curve_interval, concurrent, counters)
               for _ in range(2)],
            name="concurrent",
        ) as stop_b:
            # 写入与读取**同时**跑满 duration_b
            stop_b.wait(duration_b + 3.0)
        pg = monitor.stop()

    counts = counters.snapshot()
    hw_records = int(counts.get("hw_records", 0))
    metric_records = int(counts.get("metric_records", 0))
    result.update({
        "compression": {
            "factor": args.factor,
            "equivalent_hours": args.hours,
            "wall_seconds": round(duration_b, 2),
            "note": "压缩后每秒的写入率 = 真实速率 × factor；用于证明余量，不代表真实负载率",
        },
        "write": {
            "hw_records": hw_records,
            "metric_records": metric_records,
            "hw_batches": int(counts.get("hw_batch_ok", 0)) + int(counts.get("hw_batch_err", 0)),
            "metric_batches": int(counts.get("metric_batch_ok", 0)) + int(counts.get("metric_batch_err", 0)),
            "hw_batch_errors": int(counts.get("hw_batch_err", 0)),
            "metric_batch_errors": int(counts.get("metric_batch_err", 0)),
            "records_per_second_wall": round((hw_records + metric_records) / max(0.001, duration_b), 2),
            "records_per_second_real_equivalent": round(
                (hw_records + metric_records) / max(0.001, duration_b) / args.factor, 4),
        },
        "reads_during_write": {
            "q9_ok": int(counts.get("q9_ok", 0)), "q9_err": int(counts.get("q9_err", 0)),
            "q3_ok": int(counts.get("q3_ok", 0)), "q3_err": int(counts.get("q3_err", 0)),
            "q3_points_total": int(counts.get("q3_points", 0)),
        },
        "pg": pg,
        "latency_concurrent": concurrent.summary_all(),
    })
    print(f"[concurrent] 写入 {hw_records} hw + {metric_records} metrics；"
          f"读取 Q9 {int(counts.get('q9_ok', 0))} 次 / Q3 {int(counts.get('q3_ok', 0))} 次")
    print(f"[concurrent] {result['latency_concurrent']}")
    print(f"[pg] {pg}")
    emit(result, args.json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
