"""演练 3：保留策略演练（120 天原始数据 → O6 清理 → 抽样比对聚合保真度）。

跑法：
    python tests/load/drill_retention.py --json /tmp/drill3.json

设计：
- **API 播种的 24 个分钟桶**：走正常 ingest 路径（同时生成 `hw_rollup_1m`），
  用于"抽样比对"——删除前后分别从原始与聚合两侧计算 avg/min/max 并逐桶比对。
- **SQL 批量播种的 120 天历史**：模拟批量导入/历史迁移（**没有** rollup），
  用于测量清理耗时、释放空间，并验证"先补聚合再删原始"的安全性质（deferred 语义）。
- 边界：跨天/跨 90 天边界各造样本，验证"90 天前删、90 天内留"。
"""
from __future__ import annotations

import json
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server"))

from psycopg.types.json import Jsonb  # noqa: E402

from app.db import migrate  # noqa: E402

from harness import (  # noqa: E402
    Api, PgMonitor, ServerProcess, base_argparser, emit, envelope, iso_now, make_node,
    make_run, new_id, now_ms,
)

DAY_MS = 86_400_000
MINUTE_MS = 60_000
BULK_DAYS = 120           # 历史跨度
BULK_PER_DAY = 144        # 每天 144 条 = 每 10 分钟一条
FIDELITY_BUCKETS = 24     # API 播种、参与抽样比对的分钟桶数


def cards_json(node_cards: int, ts: int, value: float) -> list[dict]:
    """造一条**真实形状**的 cards（含 field_ts），供 rollup 计算 avg/min/max。"""
    cards = []
    for card_id in range(node_cards):
        cards.append({
            "card_id": card_id, "npu_id": card_id, "health": "OK",
            "util_pct": round(value + card_id, 2), "aicore_pct": round(value - 2 + card_id, 2),
            "hbm_used_mb": 28000.0 + card_id, "hbm_used_pct": 87.0, "temp_celsius": 60.0 + card_id,
            "power_watts": 380.0 + card_id,
            "field_ts": {field: ts for field in
                         ("util_pct", "aicore_pct", "hbm_used_mb", "hbm_used_pct",
                          "temp_celsius", "power_watts")},
        })
    return cards


def bulk_seed(monitor: PgMonitor, run_id: str, node_id: str, *, days: int, per_day: int,
              start_seq: int) -> int:
    """SQL 批量插入历史样本（**不生成 rollup**，模拟批量导入）。"""
    rows = []
    base = now_ms() - days * DAY_MS
    seq = start_seq
    for day in range(days):
        for slot in range(per_day):
            seq += 1
            ts = base + day * DAY_MS + slot * (DAY_MS // per_day)
            rows.append((run_id, node_id, seq, ts, ts, 600.0, False,
                         Jsonb(cards_json(8, ts, 60.0 + (slot % 30)))))
    with monitor._conn() as conn, conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO hw_samples (run_id, node_id, sample_seq, ts_ms, raw_ts_ms, interval_s,
                                       partial, cards, host, srv_seq)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'{}'::jsonb, nextval('record_seq'))""",
            rows,
        )
    return len(rows)


def main() -> int:
    parser = base_argparser("trainlive 保留策略演练（120 天 → O6 → 抽样比对）")
    parser.add_argument("--bulk-days", type=int, default=BULK_DAYS)
    parser.add_argument("--bulk-per-day", type=int, default=BULK_PER_DAY)
    parser.add_argument("--fidelity-buckets", type=int, default=FIDELITY_BUCKETS)
    parser.add_argument("--workers", type=int, default=4,
                        help="uvicorn worker 数（生产 docs/01 用 4）")
    args = parser.parse_args()

    suffix = uuid.uuid4().hex[:6]
    migrate.run_migrations(args.dsn)
    monitor = PgMonitor(args.dsn)
    result: dict = {"drill": "retention", "args": vars(args), "generated_at_unix_ms": now_ms()}

    with ServerProcess(port=args.port, dsn_value=args.dsn, workers=args.workers) as server:
        api = Api(server.base_url)
        admin_headers = {"X-TL-Admin-Token": args.admin_token}
        node = make_node(api, args.admin_token, f"load-ret-{suffix}", cards=8)
        project = f"loadtest-ret-{suffix}"
        run = make_run(api, node, project=project, run_name=f"{node['node_id']}-ret",
                       total_steps=10)
        run_id = run["run_id"]
        ingest = Api.for_node(server.base_url, node)

        # ---------- ① API 播种：参与"聚合保真度"比对的分钟桶 ----------
        # 放在第 100 天前（必然被清理），每桶 1 条采样，桶间相隔 3 分钟
        fidelity_base = ((now_ms() - 100 * DAY_MS) // MINUTE_MS) * MINUTE_MS
        raw_expect: dict[int, dict] = {}
        records = []
        seq = 0
        for i in range(args.fidelity_buckets):
            bucket_ts = fidelity_base + i * 3 * MINUTE_MS
            seq += 1
            card_values = [60.0 + (i % 17) + c for c in range(8)]
            cards = []
            for card_id in range(8):
                cards.append({
                    "card_id": card_id, "npu_id": card_id, "health": "OK",
                    "util_pct": round(card_values[card_id], 2),
                    "aicore_pct": round(card_values[card_id] - 2, 2),
                    "hbm_used_mb": 28000.0 + card_id, "hbm_used_pct": 87.0,
                    "temp_celsius": 60.0 + card_id, "power_watts": 380.0 + card_id,
                    "field_ts": {f: bucket_ts for f in
                                 ("util_pct", "aicore_pct", "hbm_used_mb", "hbm_used_pct",
                                  "temp_celsius", "power_watts")},
                })
            records.append({
                "type": "hw.sample", "record_id": new_id(), "seq": seq,
                "ts": "", "ts_unix_ms": bucket_ts, "mono_ns": seq * 1000,
                "stream": "hw", "node_id": node["node_id"], "sample_seq": seq,
                "interval_s": 180.0, "partial": False, "cards": cards, "host": {},
            })
            raw_expect[bucket_ts] = {"util_avg": sum(card_values) / 8,
                                     "util_min": min(card_values), "util_max": max(card_values)}
        # ts 字段补成合法 ISO（服务端校验要求字符串）
        for record in records:
            record["ts"] = iso_now()
        code, payload = ingest.post(
            f"/api/v1/runs/{run_id}/batches",
            envelope("hw", records, node_id=node["node_id"],
                     session_id=f"s-ret-{suffix}", seq_lo=1, seq_hi=seq))
        if code != 200:
            raise RuntimeError(f"fidelity seed failed: {code} {payload}")
        result["fidelity_buckets_seeded"] = len(records)
        print(f"[setup] API 播种 {len(records)} 个分钟桶（含 rollup）")

        # ---------- ② SQL 批量播种 120 天历史（无 rollup） ----------
        started = time.perf_counter()
        seeded = bulk_seed(monitor, run_id, node["node_id"], days=args.bulk_days,
                           per_day=args.bulk_per_day, start_seq=10_000)
        result["bulk_seed"] = {"rows": seeded, "seconds": round(time.perf_counter() - started, 2)}
        print(f"[setup] SQL 播种 {seeded} 条历史样本（{args.bulk_days} 天）")

        # ---------- ③ 播种"保留区内"的近 30 天样本（必须留下） ----------
        recent_rows = bulk_seed(monitor, run_id, node["node_id"], days=30, per_day=6,
                                start_seq=1_000_000)
        result["recent_seed"] = {"rows": recent_rows, "window_days": 30}
        print(f"[setup] 播种 {recent_rows} 条保留区内样本（近 30 天）")

        before_size = monitor.db_size()
        before_tables = monitor.table_sizes(["hw_samples", "hw_rollup_1m"])
        before_old = monitor.query(
            "SELECT count(*) AS n FROM hw_samples WHERE ts_ms < %s",
            (now_ms() - 90 * DAY_MS,))[0]["n"]
        result["before"] = {"db_size_bytes": before_size, "old_samples": int(before_old),
                            "tables": before_tables}
        print(f"[before] db={before_size/1024/1024:.1f} MiB, 90 天前样本={before_old}")

        # ---------- ④ 跑 O6（分轮，观察 deferred 语义） ----------
        rounds = []
        started = time.perf_counter()
        for index in range(20):
            response = api.client.post("/api/v1/admin/retention/run",
                                       json={"days": 90}, headers=admin_headers)
            if response.status_code != 200:
                raise RuntimeError(f"retention failed: {response.status_code} {response.text}")
            body = response.json()
            rounds.append(body)
            print(f"[O6 round {index + 1}] deleted={body['deleted_hw_samples']} "
                  f"backfilled={body['backfilled_buckets']} deferred={body['deferred_buckets']}")
            if body["deferred_buckets"] == 0:
                break
        elapsed = time.perf_counter() - started
        result["retention"] = {"rounds": rounds, "round_count": len(rounds),
                               "total_seconds": round(elapsed, 2),
                               "deleted_total": sum(r["deleted_hw_samples"] for r in rounds),
                               "backfilled_total": sum(r["backfilled_buckets"] for r in rounds)}

        after_size = monitor.db_size()
        after_tables = monitor.table_sizes(["hw_samples", "hw_rollup_1m"])
        # DELETE 只产生死元组，空间要 VACUUM 才会还给操作系统
        monitor.execute("VACUUM (ANALYZE) hw_samples")
        monitor.execute("VACUUM (ANALYZE) hw_rollup_1m")
        vacuumed_size = monitor.db_size()
        vacuumed_tables = monitor.table_sizes(["hw_samples", "hw_rollup_1m"])
        # 生产不建议 VACUUM FULL（会锁表）；这里只为量出"若必须还空间给 OS 能省多少"
        heap_before_full = monitor.query(
            "SELECT pg_relation_size('hw_samples') AS n")[0]["n"]
        monitor.execute("VACUUM FULL hw_samples")
        heap_after_full = monitor.query(
            "SELECT pg_relation_size('hw_samples') AS n")[0]["n"]
        result["after"] = {
            "db_size_bytes": after_size,
            "freed_bytes_no_vacuum": before_size - after_size,
            "db_size_after_vacuum_bytes": vacuumed_size,
            "freed_bytes_after_vacuum": before_size - vacuumed_size,
            "tables": after_tables,
            "tables_after_vacuum": vacuumed_tables,
            "vacuum_full": {"heap_before_bytes": int(heap_before_full),
                            "heap_after_bytes": int(heap_after_full),
                            "reclaimable_bytes": int(heap_before_full) - int(heap_after_full)},
        }
        print(f"[after] db={after_size/1024/1024:.1f} MiB"
              f"（DELETE 后）→ VACUUM 后 {vacuumed_size/1024/1024:.1f} MiB"
              f"，净释放 {(before_size - vacuumed_size)/1024/1024:.1f} MiB")

        # ---------- ⑤ 边界断言 ----------
        # 边界计数必须**按本次演练的 run/node 过滤**（库里还有其它演练的数据）
        old_left = monitor.query(
            "SELECT count(*) AS n FROM hw_samples WHERE run_id = %s AND ts_ms < %s",
            (run_id, now_ms() - 90 * DAY_MS))[0]["n"]
        recent_left = monitor.query(
            "SELECT count(*) AS n FROM hw_samples WHERE run_id = %s AND ts_ms >= %s",
            (run_id, now_ms() - 90 * DAY_MS))[0]["n"]
        # 120 天的批量种子横跨保留边界：只有最老的 (bulk_days - 90) 天会被删，
        # 其余 min(bulk_days, 90) 天留在保留区内 —— 期望值必须按此算，不能只数 recent 那批。
        in_window_days = min(args.bulk_days, 90)
        recent_expected = in_window_days * args.bulk_per_day + recent_rows
        result["boundary"] = {"old_left": int(old_left), "recent_left": int(recent_left),
                              "recent_expected": int(recent_expected),
                              "in_window_days": in_window_days,
                              "bulk_days": args.bulk_days,
                              "old_expected": (args.bulk_days - in_window_days) * args.bulk_per_day
                                              + args.fidelity_buckets}
        print(f"[boundary] 本 run：90 天前剩余={old_left}（应 0）；"
              f"保留区内剩余={recent_left}（应 {recent_expected}）")

        # ---------- ⑥ 抽样比对：聚合层 vs 删除前的原始值 ----------
        rows = monitor.query(
            """SELECT bucket_start_ms, n_samples, cards FROM hw_rollup_1m
               WHERE run_id = %s AND bucket_start_ms = ANY(%s::bigint[])
               ORDER BY bucket_start_ms""",
            (run_id, sorted(raw_expect)))
        comparisons = []
        for row in rows:
            cards = row["cards"]
            ids = cards.get("card_ids") or []
            counts = cards.get("n") or []
            util_avg = cards.get("util_pct_avg") or []
            util_min = cards.get("util_pct_min") or []
            util_max = cards.get("util_pct_max") or []
            per_card_avg = [round(util_avg[i] / counts[i], 6) if counts[i] else None
                            for i in range(len(ids))]
            expect = raw_expect[int(row["bucket_start_ms"])]
            got_avg = round(sum(per_card_avg) / len(per_card_avg), 6)
            comparisons.append({
                "bucket_start_ms": int(row["bucket_start_ms"]),
                "n_samples": row["n_samples"],
                "avg_expected": round(expect["util_avg"], 6), "avg_got": got_avg,
                "min_expected": round(expect["util_min"], 6), "min_got": round(min(util_min), 6),
                "max_expected": round(expect["util_max"], 6), "max_got": round(max(util_max), 6),
            })
        mismatches = [c for c in comparisons
                      if abs(c["avg_expected"] - c["avg_got"]) > 0.01
                      or abs(c["min_expected"] - c["min_got"]) > 0.01
                      or abs(c["max_expected"] - c["max_got"]) > 0.01]
        result["fidelity"] = {"buckets_compared": len(comparisons),
                              "mismatches": len(mismatches),
                              "samples": comparisons[:5],
                              "all_match": not mismatches}
        print(f"[fidelity] 比对 {len(comparisons)} 个分钟桶，"
              f"不一致 {len(mismatches)} 个")

        # ---------- ⑦ 聚合层仍可查（永久层可用性） ----------
        response = api.client.get(f"/api/v1/runs/{run_id}/hw",
                                  params={"bucket_s": 60, "metrics": "util_pct"})
        series = response.json()["nodes"].get(node["node_id"], {}).get("series", [])
        result["rollup_query"] = {
            "status": response.status_code,
            "series_count": len(series),
            "points": sum(len(item["points"]) for item in series),
        }
        result["compression_ratio"] = {
            "raw_old_bytes": before_tables.get("hw_samples", {}).get("total_bytes"),
            "rollup_bytes": after_tables.get("hw_rollup_1m", {}).get("total_bytes"),
        }
        print(f"[rollup] bucket_s=60 查询 {result['rollup_query']}")

    emit(result, args.json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
