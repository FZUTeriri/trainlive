"""并发探针：把"哪个端点、哪种并发下会慢"单独量出来（负载演练的根因分析工具）。

跑法：
    python tests/load/probe_concurrency.py --case q9 --threads 10 --seconds 20
    python tests/load/probe_concurrency.py --case q3 --threads 2 --seconds 20
    python tests/load/probe_concurrency.py --case mixed --workers 1 --seconds 20
    python tests/load/probe_concurrency.py --case mixed --workers 4 --seconds 20   # 生产配置对比

案例：
- `q9`    ：N 线程背靠背 Q9 增量轮询（真实 UI 是 2 s 一次；背靠背是压力上界）
- `q3`    ：N 线程背靠背打开 5000 点大曲线
- `mixed` ：10×Q9(1 s) + 2×Q3(2 s)，与 drill1 的并发读部分同构
- `ingest`：1 节点按 100× 加速的 T1/T2 通道上报（写入侧单独量）

同时打印服务端慢请求/连接池等待日志（`/tmp/trainlive-load-uvicorn-<port>.log` 尾部），
用于区分"池被占满"与"SQL/Python 本身慢"。
"""
from __future__ import annotations

import argparse
import sys
import threading
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server"))

from app.db import migrate  # noqa: E402

from harness import (  # noqa: E402
    Api, LatencyRecorder, ServerProcess, base_argparser, emit, envelope, hw_record,
    make_node, make_run, metrics_record, now_ms, running_threads,
)

LONG_STEPS = 5000
LONG_KEYS = ["train/loss", "train/lr", "train/grad_norm", "train/iteration_time_ms",
             "train/consumed_samples", "train/global_batch_size"]


def q9_hammer(server_url: str, run_ids: list[str], stop: threading.Event, deadline: float,
              interval: float, recorder: LatencyRecorder, name: str) -> None:
    api = Api(server_url)
    cursor, run_id = 0, run_ids[0]
    try:
        while not stop.is_set() and time.perf_counter() < deadline:
            _, payload = api.get(f"/api/v1/runs/{run_id}/incremental",
                                 params={"since_seq": cursor}, recorder=recorder, name=name)
            cursor = payload.get("next_seq", cursor)
            if interval:
                stop.wait(interval)
    finally:
        api.close()


def q3_hammer(server_url: str, run_id: str, stop: threading.Event, deadline: float,
              interval: float, recorder: LatencyRecorder, name: str) -> None:
    api = Api(server_url)
    try:
        while not stop.is_set() and time.perf_counter() < deadline:
            api.get(f"/api/v1/runs/{run_id}/metrics",
                    params={"metrics": ",".join(LONG_KEYS), "max_points": 2000,
                            "decimation": "minmax"},
                    recorder=recorder, name=name)
            if interval:
                stop.wait(interval)
    finally:
        api.close()


def ingest_hammer(server_url: str, node: dict, run_id: str, stop: threading.Event,
                  deadline: float, factor: float, recorder: LatencyRecorder) -> None:
    api = Api.for_node(server_url, node)
    session = f"probe-{uuid.uuid4().hex[:8]}"
    seq = sample = 0
    pending: list[dict] = []
    last_flush = time.perf_counter()
    schedule = {c: time.perf_counter() for c in ("T1", "T2")}
    intervals = {"T1": 5.0 / factor, "T2": 12.0 / factor}
    tick = 0
    try:
        while not stop.is_set() and time.perf_counter() < deadline:
            now = time.perf_counter()
            for channel in ("T1", "T2"):
                if now >= schedule[channel]:
                    tick += 1
                    seq += 1
                    sample += 1
                    pending.append(hw_record(node, channel=channel, tick=tick,
                                             sample_seq=sample, seq=seq))
                    schedule[channel] = now + intervals[channel]
            if pending and (len(pending) >= 8 or time.perf_counter() - last_flush >= 0.5):
                batch, pending = pending, []
                last_flush = time.perf_counter()
                api.post(f"/api/v1/runs/{run_id}/batches",
                         envelope("hw", batch, node_id=node["node_id"], session_id=session,
                                  seq_lo=batch[0]["seq"], seq_hi=batch[-1]["seq"]),
                         recorder=recorder, name="POST /batches (hw)")
            time.sleep(0.003)
    finally:
        api.close()


def main() -> int:
    parser = base_argparser("trainlive 并发探针（根因分析）")
    parser.add_argument("--case", choices=["q9", "q3", "mixed", "ingest"], default="mixed")
    parser.add_argument("--threads", type=int, default=10)
    parser.add_argument("--seconds", type=float, default=20.0)
    parser.add_argument("--interval", type=float, default=0.0,
                        help="每个线程的请求间隔（0=背靠背，压力上界）")
    parser.add_argument("--workers", type=int, default=1,
                        help="uvicorn worker 数（生产 docs/01 用 4；默认 1 以便对比）")
    args = parser.parse_args()

    suffix = uuid.uuid4().hex[:6]
    migrate.run_migrations(args.dsn)
    recorder = LatencyRecorder()
    result: dict = {"probe": args.case, "args": vars(args), "at_unix_ms": now_ms()}

    server = ServerProcess(port=args.port, dsn_value=args.dsn, workers=args.workers)
    with server:
        api = Api(server.base_url)
        node = make_node(api, args.admin_token, f"probe-{suffix}", cards=8)
        run = make_run(api, node, project=f"probe-{suffix}", run_name=f"{node['node_id']}-p",
                       total_steps=10_000)
        ingest = Api.for_node(server.base_url, node)
        session = f"seed-{suffix}"
        seq = 0
        for start in range(1, LONG_STEPS + 1, 1000):
            records = []
            for step in range(start, min(start + 1000, LONG_STEPS + 1)):
                seq += 1
                records.append(metrics_record(step=step, seq=seq))
            ingest.post(f"/api/v1/runs/{run['run_id']}/batches",
                        envelope("train", records, node_id=node["node_id"],
                                 session_id=session, seq_lo=records[0]["seq"],
                                 seq_hi=records[-1]["seq"]))
        # 活动 run 也放一点数据（Q9 走它）
        small = make_run(api, node, project=f"probe-{suffix}", run_name=f"{node['node_id']}-s",
                         total_steps=100)
        ingest.post(f"/api/v1/runs/{small['run_id']}/batches",
                    envelope("train", [metrics_record(step=s, seq=s) for s in range(1, 50)],
                             node_id=node["node_id"], session_id=f"s2-{suffix}",
                             seq_lo=1, seq_hi=49))
        deadline = time.perf_counter() + args.seconds

        if args.case == "q9":
            targets = [lambda stop: q9_hammer(server.base_url, [small["run_id"]], stop,
                                              deadline, args.interval, recorder, "GET Q9")
                       for _ in range(args.threads)]
        elif args.case == "q3":
            targets = [lambda stop: q3_hammer(server.base_url, run["run_id"], stop,
                                              deadline, args.interval, recorder, "GET Q3")
                       for _ in range(args.threads)]
        elif args.case == "mixed":
            targets = ([lambda stop: q9_hammer(server.base_url, [small["run_id"]], stop,
                                               deadline, 1.0, recorder, "GET Q9")
                        for _ in range(10)]
                       + [lambda stop: q3_hammer(server.base_url, run["run_id"], stop,
                                                 deadline, 2.0, recorder, "GET Q3")
                          for _ in range(2)])
        else:
            targets = [lambda stop: ingest_hammer(server.base_url, node, small["run_id"], stop,
                                                  deadline, 100.0, recorder)]

        with running_threads(targets, name="probe") as stop:
            stop.wait(args.seconds + 3.0)
        result["latency"] = recorder.summary_all()
        result["server_slow_log"] = server.tail_log(40)

    emit(result, args.json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
