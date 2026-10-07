"""量出"每行到底占多少字节"（含索引），供容量推算使用。

跑法：
    python tests/load/measure_row_sizes.py --json /tmp/load-results/row_sizes.json

方法：清空探测数据 → 记录 `pg_total_relation_size` → 插入 N 行**真实形状**的数据
（hw_samples 8 卡含 field_ts；metric_points 单行；hw_rollup_1m 含 per-card 数组）
→ 再记录大小 → 差值 / N = 每行边际成本（含堆 + 全部索引）→ 删除并 VACUUM 复原。

为什么不用 `pg_column_size` 平均值：那只算元组、不含索引与页开销，会低估真实占用。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

PROBE_RUN = "row-size-probe"
PROBE_NODE = "row-size-node"
PROBE_RUN_METRIC = "row-size-probe-metric"


def connect(dsn: str):
    return psycopg.connect(dsn, autocommit=True, row_factory=dict_row)


def total_size(cur, table: str) -> int:
    return int(cur.execute(f"SELECT pg_total_relation_size('{table}') AS n").fetchone()["n"])


def heap_index(cur, table: str) -> tuple[int, int]:
    row = cur.execute(
        f"SELECT pg_relation_size('{table}') AS heap, pg_indexes_size('{table}') AS idx"
    ).fetchone()
    return int(row["heap"]), int(row["idx"])


def cleanup(cur) -> None:
    cur.execute("DELETE FROM hw_samples WHERE run_id = %s", (PROBE_RUN,))
    cur.execute("DELETE FROM metric_points WHERE run_id = %s", (PROBE_RUN_METRIC,))
    cur.execute("DELETE FROM hw_rollup_1m WHERE run_id = %s", (PROBE_RUN,))
    cur.execute("DELETE FROM runs WHERE run_id = ANY(%s::text[])", ([PROBE_RUN, PROBE_RUN_METRIC],))
    cur.execute("VACUUM hw_samples")
    cur.execute("VACUUM metric_points")
    cur.execute("VACUUM hw_rollup_1m")


def cards_json(card_count: int, ts: int) -> list[dict]:
    return [{
        "card_id": c, "npu_id": c, "chip_id": 0, "health": "OK", "bus_id": "0000:81:00.0",
        "util_pct": 90 + c, "aicore_pct": 88 + c, "aivector_pct": 12, "hbm_bw_pct": 61,
        "ctrlcpu_pct": 7, "hbm_used_mb": 28750 + c, "hbm_total_mb": 32768,
        "hbm_used_pct": 87.7, "temp_celsius": 63 + c, "power_watts": 392 + c, "freq_mhz": None,
        "field_ts": {k: ts for k in ("util_pct", "power_watts", "temp_celsius",
                                     "hbm_used_mb", "hbm_used_pct", "aicore_pct")},
    } for c in range(card_count)]


def measure(dsn: str, *, hw_rows: int, metric_rows: int, rollup_rows: int,
            card_count: int = 8) -> dict:
    out: dict = {}
    with connect(dsn) as conn, conn.cursor() as cur:
        cleanup(cur)
        # 造 run 壳（外键需要）
        for run_id, name in ((PROBE_RUN, "row-size-probe"), (PROBE_RUN_METRIC, "row-size-probe-m")):
            cur.execute(
                """INSERT INTO runs (run_id, client_run_id, project, run_name, status, node_id,
                                     nodes, started_at_ms, created_at_ms)
                   VALUES (%s,%s,'probe',%s,'running',%s,'[]'::jsonb,0,0)""",
                (run_id, name, name, PROBE_NODE))

        # ---- hw_samples ----
        before = total_size(cur, "hw_samples")
        cur.execute(
            """INSERT INTO hw_samples (run_id, node_id, sample_seq, ts_ms, raw_ts_ms, interval_s,
                                       partial, cards, host, srv_seq)
               SELECT %s, %s, g, 1700000000000 + g*5000, 1700000000000 + g*5000, 5, false,
                      %s::jsonb, '{}'::jsonb, nextval('record_seq')
               FROM generate_series(1, %s) AS g""",
            (PROBE_RUN, PROBE_NODE, Jsonb(cards_json(card_count, 1700000000000)), hw_rows),
        )
        after = total_size(cur, "hw_samples")
        heap, index = heap_index(cur, "hw_samples")
        out["hw_sample"] = {"rows": hw_rows, "bytes_total_delta": after - before,
                            "bytes_per_row": round((after - before) / hw_rows, 1),
                            "cards_per_row": card_count,
                            "relation_bytes": heap, "index_bytes": index,
                            "note": "含堆 + 全部索引的边际成本（8 卡 JSONB 含 field_ts）"}
        cur.execute("DELETE FROM hw_samples WHERE run_id = %s", (PROBE_RUN,))
        cur.execute("VACUUM hw_samples")

        # ---- metric_points ----
        before = total_size(cur, "metric_points")
        cur.execute(
            """INSERT INTO metric_points (run_id, stream, step, metric, value, seq, ts_ms, srv_seq)
               SELECT %s, 'train', g, m.metric, g * 0.001, g, 1700000000000 + g*1000,
                      nextval('record_seq')
               FROM generate_series(1, %s) AS g,
                    (VALUES ('train/loss'),('train/lr'),('train/grad_norm'),
                            ('train/iteration_time_ms'),('train/consumed_samples'),
                            ('train/global_batch_size')) AS m(metric)""",
            (PROBE_RUN_METRIC, max(1, metric_rows // 6)),
        )
        rows = cur.execute("SELECT count(*) AS n FROM metric_points WHERE run_id = %s",
                           (PROBE_RUN_METRIC,)).fetchone()["n"]
        after = total_size(cur, "metric_points")
        out["metric_point"] = {"rows": int(rows), "bytes_total_delta": after - before,
                               "bytes_per_row": round((after - before) / int(rows), 1),
                               "note": "窄表一行 = 一个 (step, metric) 点，含全部索引"}
        cur.execute("DELETE FROM metric_points WHERE run_id = %s", (PROBE_RUN_METRIC,))
        cur.execute("VACUUM metric_points")

        # ---- hw_rollup_1m ----
        before = total_size(cur, "hw_rollup_1m")
        agg = {"card_ids": list(range(card_count)), "n": [12] * card_count, "ts": {}}
        for field, modes in (("util_pct", ("avg", "min", "max")),
                             ("aicore_pct", ("avg", "min", "max")),
                             ("aivector_pct", ("avg",)),
                             ("hbm_bw_pct", ("avg", "max")),
                             ("ctrlcpu_pct", ("avg",)),
                             ("hbm_used_mb", ("avg", "min", "max")),
                             ("hbm_used_pct", ("max",)),
                             ("temp_celsius", ("avg", "min", "max")),
                             ("power_watts", ("avg", "min", "max"))):
            for mode in modes:
                agg[f"{field}_{mode}"] = [1234.5] * card_count
        cur.execute(
            """INSERT INTO hw_rollup_1m (run_id, node_id, bucket_start_ms, n_samples, cards, host,
                                         updated_at_ms)
               SELECT %s, %s, 1700000000000 + g*60000, 12, %s::jsonb, '{}'::jsonb, 0
               FROM generate_series(1, %s) AS g""",
            (PROBE_RUN, PROBE_NODE, Jsonb(agg), rollup_rows),
        )
        after = total_size(cur, "hw_rollup_1m")
        out["hw_rollup_1m"] = {"rows": rollup_rows,
                               "bytes_total_delta": after - before,
                               "bytes_per_row": round((after - before) / rollup_rows, 1),
                               "note": "每分钟一行；含 per-card avg/min/max 数组"}
        cleanup(cur)
    return out


def project(sizes: dict, *, nodes: int = 3, cards: int = 8, retention_days: int = 90,
            t1_s: float = 5.0, t2_s: float = 12.0, t3_s: float = 600.0,
            step_s: float = 45.0, metric_keys: int = 7) -> dict:
    """按 F3 三级通道的真实节奏推算存储量（每节点 / 每天 → 3 节点 1 年）。"""
    per_day = 86400.0
    samples_per_day = per_day / t1_s + per_day / t2_s + per_day / t3_s
    steps_per_day = per_day / step_s
    hw_bytes = sizes["hw_sample"]["bytes_per_row"]
    metric_bytes = sizes["metric_point"]["bytes_per_row"]
    rollup_bytes = sizes["hw_rollup_1m"]["bytes_per_row"]

    node_day_raw = samples_per_day * hw_bytes
    node_year_rollup = 365 * 24 * 60 * rollup_bytes          # 每分钟一个桶，永久保留
    node_raw_retained = retention_days * node_day_raw        # 原始只留 90 天

    return {
        "assumptions": {"nodes": nodes, "cards": cards, "retention_days": retention_days,
                        "channels": {"T1_s": t1_s, "T2_s": t2_s, "T3_s": t3_s},
                        "step_s": step_s, "metric_keys": metric_keys},
        "samples_per_day_per_node": round(samples_per_day, 1),
        "steps_per_day_per_run": round(steps_per_day, 1),
        "hw_bytes_per_row": hw_bytes,
        "metric_bytes_per_row": metric_bytes,
        "rollup_bytes_per_row": rollup_bytes,
        "per_node": {
            "raw_per_day": int(node_day_raw),
            "raw_90d_steady": int(node_raw_retained),
            "rollup_per_year": int(node_year_rollup),
        },
        "cluster": {
            "metrics_per_year": int(nodes * steps_per_day * 365 * metric_keys * metric_bytes),
            "raw_90d_steady": int(nodes * node_raw_retained),
            "rollup_per_year": int(nodes * node_year_rollup),
        },
        "cluster_year_total_bytes": int(nodes * (node_raw_retained + node_year_rollup)
                                         + nodes * steps_per_day * 365 * metric_keys * metric_bytes),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="trainlive 单行存储成本测量 + 容量推算")
    parser.add_argument("--dsn", default="postgresql://trainlive:trainlive@pgtest:5432/trainlive")
    parser.add_argument("--hw-rows", type=int, default=10000)
    parser.add_argument("--metric-rows", type=int, default=60000)
    parser.add_argument("--rollup-rows", type=int, default=5000)
    parser.add_argument("--json", default=None)
    args = parser.parse_args()

    sizes = measure(args.dsn, hw_rows=args.hw_rows, metric_rows=args.metric_rows,
                    rollup_rows=args.rollup_rows)
    projection = project(sizes)
    payload = {"sizes": sizes, "projection": projection}

    def human(n: int | float) -> str:
        return f"{n / 1024 / 1024:.1f} MiB" if n >= 1024 * 1024 else f"{n / 1024:.1f} KiB"

    print("== 单行边际成本（含索引） ==")
    for key, item in sizes.items():
        print(f"  {key:14s} {item['bytes_per_row']:>8} B/行  ({item['rows']} 行实测)")
    print("== 容量推算（3 节点 / 8+8+4 卡 / T1=5s T2=12s T3=600s / step=45s） ==")
    proj = projection
    print(f"  每节点每天原始采样 {proj['samples_per_day_per_node']:.0f} 条 → "
          f"{human(proj['per_node']['raw_per_day'])}/天")
    print(f"  原始层 90 天稳态（每节点）{human(proj['per_node']['raw_90d_steady'])}；"
          f"3 节点 {human(proj['cluster']['raw_90d_steady'])}")
    print(f"  分钟聚合永久层（每节点/年）{human(proj['per_node']['rollup_per_year'])}；"
          f"3 节点/年 {human(proj['cluster']['rollup_per_year'])}")
    print(f"  指标点（3 节点/年）{human(proj['cluster']['metrics_per_year'])}")
    print(f"  → 3 节点 1 年合计 {human(proj['cluster_year_total_bytes'])}")

    text = json.dumps(payload, indent=2, ensure_ascii=False)
    if args.json:
        Path(args.json).write_text(text, encoding="utf-8")
        print(f"\n[json] 已写入 {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
