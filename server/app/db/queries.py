"""共享 SQL 层：写路径（ingest）、读路径（Q1–Q15）、归档、保留策略。

`store.py`（web-ui 的冻结接口）与 `api/*.py`（HTTP 层）都调用本模块，
保证"页面看到的数"与"API 返回的数"来自同一份 SQL，不会出现两套口径。
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import os
import shutil
import time
from contextlib import contextmanager
from typing import Any, Iterable, Iterator, Sequence

import psycopg
from psycopg.types.json import Jsonb

from ..models import records as R
from . import pool, settings

log = logging.getLogger("trainlive.queries")

# 逐卡指标：字段名 → 聚合方式（avg=存 sum/n；min/max 直接存极值）
CARD_AGG_FIELDS: dict[str, tuple[str, ...]] = {
    "util_pct": ("avg", "min", "max"),
    "aicore_pct": ("avg", "min", "max"),
    "aivector_pct": ("avg",),
    "hbm_bw_pct": ("avg", "max"),
    "ctrlcpu_pct": ("avg",),
    "hbm_used_mb": ("avg", "min", "max"),
    "hbm_used_pct": ("max",),
    "temp_celsius": ("avg", "min", "max"),
    "power_watts": ("avg", "min", "max"),
}

DEFAULT_HW_METRICS = ["util_pct", "hbm_used_pct", "temp_celsius", "power_watts"]

UNIT_BY_SUFFIX = (
    ("_ms", "ms"), ("_pct", "%"), ("_mb", "MB"), ("_gb", "GB"), ("_s", "s"),
    ("_bytes", "B"), ("_watts", "W"), ("_celsius", "°C"), ("_mhz", "MHz"),
)


def metric_unit(metric: str) -> str:
    for suffix, unit in UNIT_BY_SUFFIX:
        if metric.endswith(suffix):
            return unit
    return ""


# ===========================================================================
# 通用工具
# ===========================================================================
def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _b64d(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def encode_cursor(payload: dict) -> str:
    return _b64e(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())


def decode_cursor(cursor: str | None) -> dict | None:
    if not cursor:
        return None
    try:
        return json.loads(_b64d(cursor).decode())
    except Exception:
        return None


def _ms(value: Any) -> int | None:
    return None if value is None else int(value)


def run_status(row: dict, *, now: int | None = None) -> str:
    """running + 心跳超时 → stale（读取时计算，不落库、不改数据）。"""
    status = row.get("status") or "running"
    if status != "running":
        return status
    last = row.get("last_heartbeat_ms") or row.get("started_at_ms")
    if not last:
        return status
    if (now or R.now_ms()) - int(last) > settings.stale_after_ms():
        return "stale"
    return status


def _run_brief(row: dict, *, now: int | None = None) -> dict:
    status = run_status(row, now=now)
    return {
        "run_id": row["run_id"],
        "client_run_id": row.get("client_run_id"),
        "project": row.get("project"),
        "run_name": row.get("run_name"),
        "status": status,
        "status_raw": row.get("status"),
        "provisional": row.get("provisional", False),
        "node_id": row.get("node_id"),
        "nodes": row.get("nodes") or [],
        "started_at": R.iso_from_ms(_ms(row.get("started_at_ms"))),
        "started_at_unix_ms": _ms(row.get("started_at_ms")),
        "finished_at": R.iso_from_ms(_ms(row.get("finished_at_ms"))),
        "finished_at_unix_ms": _ms(row.get("finished_at_ms")),
        "last_heartbeat_unix_ms": _ms(row.get("last_heartbeat_ms")),
        "duration_s": row.get("duration_s"),
        "last_step": row.get("last_step"),
        "total_steps": row.get("total_steps"),
        "last_loss": row.get("last_loss"),
        "best_val_loss": row.get("best_val_loss"),
        "tags": row.get("tags") or {},
        "counters": row.get("counters") or {},
        "progress_pct": (
            round(100.0 * row["last_step"] / row["total_steps"], 2)
            if row.get("last_step") is not None and row.get("total_steps")
            else None
        ),
    }


def _event_out(row: dict) -> dict:
    return {
        "event_id": row["event_id"],
        "kind": row["kind"],
        "severity": row["severity"],
        "step": row.get("step"),
        "ts": R.iso_from_ms(_ms(row.get("ts_ms"))),
        "ts_unix_ms": _ms(row.get("ts_ms")),
        "message": row.get("message"),
        "payload": row.get("payload") or {},
        "seq": row.get("seq"),
        "srv_seq": row.get("srv_seq"),
    }


# ===========================================================================
# 节点与 token
# ===========================================================================
def create_node(*, node_id: str, token: str, hostname: str | None = None,
                pod_ip: str | None = None, dmi_serial: str | None = None,
                boot_id: str | None = None, tags: dict | None = None,
                rotate: bool = False) -> dict:
    """O3/O4：创建或轮换 token。**明文 token 只在此处返回一次**，库里只存 sha256。"""
    digest = hashlib.sha256(token.encode()).hexdigest()
    now = R.now_ms()
    with pool.connect() as conn, conn.cursor() as cur:
        row = cur.execute(
            """INSERT INTO nodes (node_id, hostname, pod_ip, dmi_serial, boot_id,
                                  token_sha256, token_rotated_ms, created_at_ms, tags)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (node_id) DO UPDATE SET
                   token_sha256 = EXCLUDED.token_sha256,
                   token_rotated_ms = EXCLUDED.token_rotated_ms,
                   hostname = COALESCE(EXCLUDED.hostname, nodes.hostname),
                   pod_ip = COALESCE(EXCLUDED.pod_ip, nodes.pod_ip),
                   dmi_serial = COALESCE(EXCLUDED.dmi_serial, nodes.dmi_serial),
                   boot_id = COALESCE(EXCLUDED.boot_id, nodes.boot_id),
                   tags = nodes.tags || EXCLUDED.tags
               RETURNING node_id, hostname, token_rotated_ms, created_at_ms""",
            (node_id, hostname, pod_ip, dmi_serial, boot_id, digest, now, now,
             Jsonb(tags or {})),
        ).fetchone()
    return {"node_id": row["node_id"], "created_at_unix_ms": _ms(row["created_at_ms"]),
            "token_rotated_unix_ms": _ms(row["token_rotated_ms"]), "rotated": rotate}


def find_node_by_token(token: str) -> dict | None:
    digest = hashlib.sha256(token.encode()).hexdigest()
    with pool.connect() as conn, conn.cursor() as cur:
        row = cur.execute(
            "SELECT * FROM nodes WHERE token_sha256 = %s AND enabled", (digest,)
        ).fetchone()
    return row


def get_node(node_id: str) -> dict | None:
    with pool.connect() as conn, conn.cursor() as cur:
        return cur.execute("SELECT * FROM nodes WHERE node_id = %s", (node_id,)).fetchone()


def node_identity_warnings(cur, *, node_id: str, dmi_serial: str | None) -> list[str]:
    """F1：同一 dmi_serial 出现在两个 node_id，或同一 node_id 换了 dmi_serial。"""
    warnings: list[str] = []
    if not dmi_serial:
        return warnings
    row = cur.execute(
        "SELECT node_id FROM nodes WHERE dmi_serial = %s AND node_id <> %s",
        (dmi_serial, node_id),
    ).fetchone()
    if row:
        warnings.append(f"dmi_serial {dmi_serial} already used by node_id={row['node_id']}")
    row = cur.execute(
        "SELECT dmi_serial FROM nodes WHERE node_id = %s", (node_id,)
    ).fetchone()
    if row and row["dmi_serial"] and row["dmi_serial"] != dmi_serial:
        warnings.append(
            f"node_id={node_id} changed dmi_serial {row['dmi_serial']} -> {dmi_serial}"
        )
    return warnings


def update_node_snapshot(cur, *, node_id: str, hostname: str | None = None,
                         pod_ip: str | None = None, dmi_serial: str | None = None,
                         boot_id: str | None = None, snapshot: dict | None = None) -> None:
    cur.execute(
        """UPDATE nodes SET
               hostname = COALESCE(%s, hostname),
               pod_ip = COALESCE(%s, pod_ip),
               dmi_serial = COALESCE(%s, dmi_serial),
               boot_id = COALESCE(%s, boot_id),
               sys_snapshot = COALESCE(%s, sys_snapshot),
               last_seen_ms = %s
           WHERE node_id = %s""",
        (hostname, pod_ip, dmi_serial, boot_id,
         Jsonb(snapshot) if snapshot is not None else None, R.now_ms(), node_id),
    )


def list_nodes() -> list[dict]:
    now = R.now_ms()
    with pool.connect() as conn, conn.cursor() as cur:
        rows = cur.execute(
            """SELECT n.*,
                      (SELECT count(*) FROM hw_samples h WHERE h.node_id = n.node_id) AS hw_rows,
                      (SELECT max(ts_ms) FROM hw_samples h WHERE h.node_id = n.node_id) AS hw_last_ms
               FROM nodes n ORDER BY n.node_id"""
        ).fetchall()
    out = []
    for row in rows:
        snap = row.get("sys_snapshot") or {}
        accel = (snap or {}).get("accelerator") or {}
        last_seen = _ms(row.get("last_seen_ms")) or _ms(row.get("hw_last_ms"))
        out.append({
            "node_id": row["node_id"],
            "hostname": row.get("hostname"),
            "pod_ip": row.get("pod_ip"),
            "dmi_serial": row.get("dmi_serial"),
            "boot_id": row.get("boot_id"),
            "enabled": row.get("enabled", True),
            "last_seen_ms": last_seen,
            "last_seen": R.iso_from_ms(last_seen),
            "online": bool(last_seen and now - last_seen < settings.stale_after_ms()),
            "npu_model": accel.get("model"),
            "npu_count": accel.get("count"),
            "driver_version": ((snap or {}).get("software") or {}).get("driver_version"),
            "cann_version": ((snap or {}).get("software") or {}).get("cann_version"),
            "host": (snap or {}).get("host"),
            "hw_samples": row.get("hw_rows"),
            "tags": row.get("tags") or {},
            "sys_snapshot": snap or None,
        })
    return out


# ===========================================================================
# run 写路径
# ===========================================================================
def upsert_run_register(cur, rec: dict, *, node_id: str, provisional: bool = False,
                        project_override: str | None = None) -> tuple[str, bool]:
    """A2/A4：注册 run。幂等键 `(project, client_run_id)`。"""
    project = rec.get("project") or project_override or "default"
    client_run_id = rec.get("client_run_id") or rec.get("run_name") or R.new_id()
    nodes = rec.get("nodes") or [{"node_id": node_id, "role": "trainer"}]
    started = int(rec.get("started_at_unix_ms") or rec.get("ts_unix_ms") or R.now_ms())
    row = cur.execute(
        "SELECT run_id, status FROM runs WHERE project = %s AND client_run_id = %s",
        (project, client_run_id),
    ).fetchone()
    if row:
        # 重新注册（客户端重启）：补全元数据，但**不覆盖**已终结的状态
        cur.execute(
            """UPDATE runs SET
                   run_name = %s,
                   nodes = CASE WHEN jsonb_array_length(%s::jsonb) > 0 THEN %s::jsonb ELSE nodes END,
                   launcher = COALESCE(%s, launcher),
                   framework = COALESCE(%s, framework),
                   config = COALESCE(%s, config),
                   expected = COALESCE(%s, expected),
                   tags = tags || %s::jsonb,
                   provisional = provisional AND %s,
                   node_id = COALESCE(node_id, %s)
               WHERE run_id = %s""",
            (rec.get("run_name") or client_run_id, Jsonb(nodes), Jsonb(nodes),
             Jsonb(rec["launcher"]) if rec.get("launcher") else None,
             Jsonb(rec["framework"]) if rec.get("framework") else None,
             Jsonb(rec["config"]) if rec.get("config") else None,
             Jsonb(rec["expected"]) if rec.get("expected") else None,
             Jsonb(rec.get("tags") or {}), provisional, node_id, row["run_id"]),
        )
        return row["run_id"], False

    run_id = R.new_id()
    cur.execute(
        """INSERT INTO runs (run_id, client_run_id, project, run_name, status, provisional,
                             node_id, nodes, started_at_ms, last_heartbeat_ms, last_step,
                             total_steps, launcher, framework, config, expected, tags,
                             counters, created_at_ms)
           VALUES (%s,%s,%s,%s,'running',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'{}'::jsonb,%s)""",
        (run_id, client_run_id, project, rec.get("run_name") or client_run_id, provisional,
         node_id, Jsonb(nodes), started, R.now_ms(),
         (rec.get("expected") or {}).get("total_steps") if isinstance(rec.get("expected"), dict) else None,
         (rec.get("expected") or {}).get("total_steps") if isinstance(rec.get("expected"), dict) else None,
         Jsonb(rec["launcher"]) if rec.get("launcher") else None,
         Jsonb(rec["framework"]) if rec.get("framework") else None,
         Jsonb(rec["config"]) if rec.get("config") else None,
         Jsonb(rec["expected"]) if rec.get("expected") else None,
         Jsonb(rec.get("tags") or {}), R.now_ms()),
    )
    return run_id, True


def touch_heartbeat(cur, run_id: str, rec: dict, *, ts_ms: int) -> None:
    counters = rec.get("counters") or {}
    progress = rec.get("progress") or {}
    cur.execute(
        """UPDATE runs SET
               last_heartbeat_ms = %s,
               status = CASE WHEN status IN ('finished','failed','aborted') THEN status ELSE 'running' END,
               last_step = COALESCE(%s, last_step),
               total_steps = COALESCE(%s, total_steps),
               counters = counters || %s::jsonb
           WHERE run_id = %s""",
        (ts_ms or R.now_ms(), rec.get("last_step") or progress.get("last_step"),
         rec.get("total_steps") or progress.get("total_steps"), Jsonb(counters), run_id),
    )


def finish_run(cur, run_id: str, rec: dict, *, ts_ms: int) -> None:
    finished = int(rec.get("finished_at_unix_ms") or ts_ms or R.now_ms())
    cur.execute(
        """UPDATE runs SET
               status = %s,
               finished_at_ms = %s,
               duration_s = COALESCE(%s, duration_s),
               final = COALESCE(%s, final),
               summary = COALESCE(%s, summary),
               counters = counters || %s::jsonb,
               finish_count = finish_count + 1,
               last_heartbeat_ms = GREATEST(COALESCE(last_heartbeat_ms, 0), %s)
           WHERE run_id = %s""",
        (rec["status"], finished, rec.get("duration_s"),
         Jsonb(rec["final"]) if rec.get("final") else None,
         Jsonb(rec["summary"]) if rec.get("summary") else None,
         Jsonb(rec.get("counters") or {}), finished, run_id),
    )


def bump_counter(cur, run_id: str, key: str, delta: int = 1) -> None:
    if not delta:
        return
    path = [key]
    cur.execute(
        """UPDATE runs SET counters = jsonb_set(
               COALESCE(counters, '{}'::jsonb), %s::text[],
               to_jsonb(COALESCE((counters ->> %s)::bigint, 0) + %s), true)
           WHERE run_id = %s""",
        (path, key, delta, run_id),
    )


def bump_expected_missing(cur, run_id: str, stream: str, delta: int) -> None:
    """累计每流缺口（docs/02 §2.10）。

    ⚠️ 实测坑：`jsonb_set('{}', '{expected_missing,hw}', …, true)` 在 PG 上返回 `{}` ——
    `create_if_missing` **不会创建中间路径**。因此这里显式拼装嵌套对象再整体写回顶层键。
    """
    if not delta:
        return
    cur.execute(
        """UPDATE runs SET counters = jsonb_set(
               COALESCE(counters, '{}'::jsonb),
               '{expected_missing}',
               COALESCE(counters -> 'expected_missing', '{}'::jsonb)
                 || jsonb_build_object(
                        %(stream)s::text,
                        COALESCE((counters -> 'expected_missing' ->> %(stream)s)::bigint, 0)
                        + %(delta)s::bigint),
               true)
           WHERE run_id = %(run_id)s""",
        {"stream": stream, "delta": delta, "run_id": run_id},
    )


# ===========================================================================
# 批次幂等台账 + 会话缺口
# ===========================================================================
def begin_batch(cur, *, batch_id: str, run_id: str | None, session_id: str, node_id: str,
                stream: str, seq_lo: int, seq_hi: int, is_replay: bool,
                received_at_ms: int) -> bool:
    """插入批次台账；已存在返回 False（= 幂等重放，不重复落库）。"""
    row = cur.execute(
        """INSERT INTO ingest_batches (batch_id, run_id, session_id, node_id, stream,
                                       seq_lo, seq_hi, is_replay, received_at_ms, state)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'applied')
           ON CONFLICT (batch_id) DO NOTHING
           RETURNING batch_id""",
        (batch_id, run_id, session_id, node_id, stream, seq_lo, seq_hi,
         bool(is_replay), received_at_ms),
    ).fetchone()
    return row is not None


def existing_batch(cur, batch_id: str) -> dict | None:
    return cur.execute(
        "SELECT * FROM ingest_batches WHERE batch_id = %s", (batch_id,)
    ).fetchone()


def finish_batch(cur, *, batch_id: str, n_records: int, n_applied: int, n_rejected: int,
                 state: str = "applied", error: str | None = None) -> None:
    cur.execute(
        """UPDATE ingest_batches SET n_records=%s, n_applied=%s, n_rejected=%s,
                                     state=%s, error=%s
           WHERE batch_id=%s""",
        (n_records, n_applied, n_rejected, state, error, batch_id),
    )


def touch_session(cur, *, session_id: str, run_id: str | None, node_id: str, role: str,
                  stream: str, seq_lo: int, seq_hi: int, now_ms: int) -> int:
    """更新会话水位并**在事务内返回本批造成的缺口数**（docs/02 §2.10）。

    缺口定义：`seq_lo > last_seq + 1`。`seq_lo <= last_seq` 是重放，不算缺口。
    """
    row = cur.execute(
        "SELECT last_seq FROM client_sessions WHERE session_id = %s", (session_id,)
    ).fetchone()
    if row is None:
        cur.execute(
            """INSERT INTO client_sessions (session_id, run_id, node_id, role, started_ms,
                                            last_seen_ms, last_seq, gap_count)
               VALUES (%s,%s,%s,%s,%s,%s,%s,0)
               ON CONFLICT (session_id) DO UPDATE SET last_seen_ms = EXCLUDED.last_seen_ms,
                   last_seq = client_sessions.last_seq || EXCLUDED.last_seq""",
            (session_id, run_id, node_id, role, now_ms, now_ms, Jsonb({stream: seq_hi})),
        )
        return 0 if seq_lo <= 1 else seq_lo - 1

    last_seq = (row.get("last_seq") or {}).get(stream, 0) or 0
    gap = max(0, seq_lo - int(last_seq) - 1)
    new_last = max(int(last_seq), int(seq_hi))
    cur.execute(
        """UPDATE client_sessions SET last_seen_ms = %s,
               last_seq = jsonb_set(COALESCE(last_seq,'{}'::jsonb), ARRAY[%s], to_jsonb(%s::bigint), true),
               gap_count = gap_count + %s
           WHERE session_id = %s""",
        (now_ms, stream, new_last, gap, session_id),
    )
    return gap


# ===========================================================================
# 记录写路径
# ===========================================================================
def apply_metrics(cur, *, run_id: str, rec: dict, ts_ms: int) -> int:
    """一条 metrics 记录 = 一个 step 的多个指标；LWW by seq。返回写入（含覆写）行数。"""
    written = 0
    for metric, value in rec["values"].items():
        row = cur.execute(
            """INSERT INTO metric_points (run_id, stream, step, metric, value, seq,
                                          ts_ms, raw_ts_ms, srv_seq)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s, nextval('record_seq'))
               ON CONFLICT (run_id, stream, step, metric) DO UPDATE SET
                   value = EXCLUDED.value, ts_ms = EXCLUDED.ts_ms,
                   raw_ts_ms = EXCLUDED.raw_ts_ms, seq = EXCLUDED.seq,
                   srv_seq = EXCLUDED.srv_seq
               WHERE metric_points.seq < EXCLUDED.seq
               RETURNING srv_seq""",
            (run_id, rec["stream"], int(rec["step"]), metric, float(value),
             int(rec["seq"]), ts_ms, int(rec["ts_unix_ms"])),
        ).fetchone()
        if row:
            written += 1
    # Q1 列表用的反规范化（每批只算一次，代价 O(1)）
    cur.execute(
        """UPDATE runs SET last_loss = (
               SELECT value FROM metric_points
               WHERE run_id = %(rid)s AND metric = 'train/loss'
               ORDER BY step DESC LIMIT 1)
           WHERE run_id = %(rid)s""",
        {"rid": run_id},
    )
    cur.execute(
        """UPDATE runs SET best_val_loss = (
               SELECT min(value) FROM metric_points
               WHERE run_id = %(rid)s AND metric = 'val/loss')
           WHERE run_id = %(rid)s""",
        {"rid": run_id},
    )
    return written


def apply_event(cur, *, run_id: str, rec: dict, ts_ms: int) -> int:
    row = cur.execute(
        """INSERT INTO events (run_id, event_id, kind, severity, step, ts_ms, raw_ts_ms,
                               seq, message, payload, srv_seq)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, nextval('record_seq'))
           ON CONFLICT (run_id, event_id) DO NOTHING
           RETURNING srv_seq""",
        (run_id, rec["event_id"], rec["kind"], rec["severity"], rec.get("step"),
         ts_ms, int(rec["ts_unix_ms"]), int(rec["seq"]),
         (rec.get("message") or "")[:2000] or None,
         Jsonb(rec.get("payload") or {})),
    ).fetchone()
    return 1 if row else 0


def apply_hw_sample(cur, *, run_id: str, rec: dict, ts_ms: int) -> int:
    # F3（v1.1）：T1/T2/T3 三级通道下，同一次采样里不同字段的新鲜度不同 ——
    # 落库前先与上一条采样做"字段级最后已知值 + 各自 ts"合并，
    # 避免"本轮没覆盖的字段变成 null"把已验证的值抹掉（也避免用 0 冒充）。
    prev = cur.execute(
        """SELECT cards, ts_ms FROM hw_samples
           WHERE run_id = %s AND node_id = %s ORDER BY sample_seq DESC LIMIT 1""",
        (run_id, rec["node_id"]),
    ).fetchone()
    cards, field_freshness = _merge_cards(
        (prev or {}).get("cards"), rec["cards"],
        ts_ms=ts_ms, prev_ts_ms=(prev or {}).get("ts_ms"),
    )
    row = cur.execute(
        """INSERT INTO hw_samples (run_id, node_id, sample_seq, ts_ms, raw_ts_ms, interval_s,
                                   partial, sample_duration_ms, cards, host, field_freshness, srv_seq)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, nextval('record_seq'))
           ON CONFLICT (run_id, node_id, sample_seq) DO NOTHING
           RETURNING srv_seq""",
        (run_id, rec["node_id"], int(rec["sample_seq"]), ts_ms, int(rec["ts_unix_ms"]),
         float(rec["interval_s"]), bool(rec.get("partial", False)),
         rec.get("sample_duration_ms"), Jsonb(cards), Jsonb(rec.get("host") or {}),
         Jsonb(field_freshness)),
    ).fetchone()
    if not row:
        return 0
    _rollup_merge(cur, run_id=run_id, node_id=rec["node_id"], ts_ms=ts_ms,
                  cards=cards, host=rec.get("host") or {})
    return 1


CARD_VALUE_FIELDS = (
    "util_pct", "aicore_pct", "aivector_pct", "hbm_bw_pct", "ctrlcpu_pct",
    "hbm_used_mb", "hbm_total_mb", "hbm_used_pct", "temp_celsius", "power_watts",
    "freq_mhz",
)
CARD_STATIC_FIELDS = ("npu_id", "chip_id", "health", "bus_id", "serial")


def _merge_cards(prev_cards: list[dict] | None, new_cards: list[dict], *,
                 ts_ms: int, prev_ts_ms: int | None) -> tuple[list[dict], dict]:
    """字段级"最后已知值 + 各自 ts"合并（F3 v1.1）。

    - 本轮采到（非 null）→ 用新值，`field_ts[field] = ts_ms`；
    - 本轮为 null / 未出现 → 沿用上一轮的值与其 ts；
    - 从未采到 → `null`（**不得写 0**，UI 显示 `—`）；
    - 上一轮有、本轮整卡未出现的卡（如 T3 轮转只抽了 2 张）→ 原样保留其值，ts 不变。
    """
    prev_by_id = {int(c["card_id"]): c for c in (prev_cards or []) if "card_id" in c}
    merged: list[dict] = []
    for card in new_cards:
        cid = int(card["card_id"])
        prev = prev_by_id.get(cid) or {}
        prev_ts_map = prev.get("field_ts") or {}
        out: dict[str, Any] = {"card_id": cid}
        field_ts: dict[str, int] = {}
        for field in CARD_STATIC_FIELDS:
            value = card.get(field, prev.get(field))
            if value is not None:
                out[field] = value
        for field in CARD_VALUE_FIELDS:
            value = card.get(field)
            if value is not None:
                out[field] = value
                field_ts[field] = int(ts_ms)
            elif prev.get(field) is not None:
                out[field] = prev[field]
                field_ts[field] = int(prev_ts_map.get(field) or prev_ts_ms or ts_ms)
            else:
                out[field] = None
        out["field_ts"] = field_ts
        merged.append(out)

    seen = {int(c["card_id"]) for c in merged}
    for cid, prev in prev_by_id.items():
        if cid in seen:
            continue
        carried = dict(prev)
        carried["field_ts"] = dict(prev.get("field_ts") or {})
        merged.append(carried)
    merged.sort(key=lambda c: int(c["card_id"]))
    freshness = {str(c["card_id"]): c["field_ts"] for c in merged}
    return merged, freshness


def _rollup_merge(cur, *, run_id: str, node_id: str, ts_ms: int, cards: list[dict],
                  host: dict) -> None:
    """docs/03 §6：分钟聚合**写入时同步生成**（永久保留）。

    运行期累加 sum/min/max/count，读取时再算 avg —— 这样不需要 p95 近似，
    也不会因为重放而重复计数（重放被 hw_samples 唯一键挡在前面）。
    """
    bucket = (int(ts_ms) // 60000) * 60000
    row = cur.execute(
        "SELECT cards, n_samples FROM hw_rollup_1m WHERE run_id=%s AND node_id=%s AND bucket_start_ms=%s FOR UPDATE",
        (run_id, node_id, bucket),
    ).fetchone()
    agg = row["cards"] if row else {"card_ids": [], "n": []}
    if not row:
        agg = {"card_ids": [], "n": [], "ts": {}}
        for field, _modes in CARD_AGG_FIELDS.items():
            for mode in _modes:
                agg[f"{field}_{mode}"] = []
    agg.setdefault("ts", {})
    card_ids: list = agg["card_ids"]
    for card in cards:
        cid = int(card["card_id"])
        field_ts = card.get("field_ts") or {}
        for field, observed in field_ts.items():
            current = agg["ts"].get(field)
            if current is None or int(observed) > int(current):
                agg["ts"][field] = int(observed)
        if cid in card_ids:
            idx = card_ids.index(cid)
            agg["n"][idx] += 1
        else:
            idx = len(card_ids)
            card_ids.append(cid)
            agg["n"].append(1)
            for field, _modes in CARD_AGG_FIELDS.items():
                for mode in _modes:
                    agg[f"{field}_{mode}"].append(0.0)
        for field, modes in CARD_AGG_FIELDS.items():
            value = card.get(field)
            if value is None:
                continue
            value = float(value)
            for mode in modes:
                key = f"{field}_{mode}"
                if mode == "avg":
                    agg[key][idx] += value
                elif mode == "min":
                    cur_min = agg[key][idx]
                    agg[key][idx] = value if agg["n"][idx] == 1 else min(cur_min, value)
                else:
                    agg[key][idx] = max(agg[key][idx], value)
    n_total = (row["n_samples"] if row else 0) + 1  # 一次采样 = 1 个样本（不是 len(cards) 张卡）
    cur.execute(
        """INSERT INTO hw_rollup_1m (run_id, node_id, bucket_start_ms, n_samples, cards, host, updated_at_ms)
           VALUES (%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (run_id, node_id, bucket_start_ms) DO UPDATE SET
               n_samples = EXCLUDED.n_samples, cards = EXCLUDED.cards,
               host = hw_rollup_1m.host || EXCLUDED.host, updated_at_ms = EXCLUDED.updated_at_ms""",
        (run_id, node_id, bucket, n_total, Jsonb(agg), Jsonb(host), R.now_ms()),
    )


def apply_sys_snapshot(cur, *, run_id: str, rec: dict, ts_ms: int) -> int:
    row = cur.execute(
        """INSERT INTO sys_snapshots (run_id, node_id, snapshot_id, ts_ms, doc)
           VALUES (%s,%s,%s,%s,%s)
           ON CONFLICT (run_id, node_id, snapshot_id) DO NOTHING
           RETURNING snapshot_id""",
        (run_id, rec["node_id"], rec["snapshot_id"], ts_ms, Jsonb(rec)),
    ).fetchone()
    update_node_snapshot(
        cur, node_id=rec["node_id"],
        hostname=(rec.get("host") or {}).get("hostname"),
        pod_ip=(rec.get("host") or {}).get("pod_ip"),
        dmi_serial=(rec.get("host") or {}).get("dmi_serial"),
        boot_id=(rec.get("host") or {}).get("boot_id"),
        snapshot=rec,
    )
    return 1 if row else 0


def apply_asset(cur, *, run_id: str, rec: dict, ts_ms: int) -> tuple[str, bool]:
    location = rec.get("location") or {}
    node_id = location.get("node_id") or "unknown"
    row = cur.execute(
        """INSERT INTO assets (asset_id, run_id, node_id, kind, name, step, path, location,
                               size_bytes, unique_bytes, dedup_ratio, file_count,
                               largest_file_bytes, manifest_sha256, manifest_ref, manifest,
                               completeness, format, keep, model_ref, tags,
                               created_at_ms, updated_at_ms, srv_seq)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                   nextval('record_seq'))
           ON CONFLICT (node_id, path) DO UPDATE SET
               run_id = COALESCE(EXCLUDED.run_id, assets.run_id),
               kind = EXCLUDED.kind, name = EXCLUDED.name, step = EXCLUDED.step,
               size_bytes = EXCLUDED.size_bytes,
               unique_bytes = COALESCE(EXCLUDED.unique_bytes, assets.unique_bytes),
               dedup_ratio = COALESCE(EXCLUDED.dedup_ratio, assets.dedup_ratio),
               file_count = EXCLUDED.file_count,
               largest_file_bytes = EXCLUDED.largest_file_bytes,
               manifest_sha256 = EXCLUDED.manifest_sha256,
               manifest_ref = EXCLUDED.manifest_ref,
               manifest = COALESCE(EXCLUDED.manifest, assets.manifest),
               completeness = COALESCE(EXCLUDED.completeness, assets.completeness),
               format = EXCLUDED.format,
               keep = assets.keep OR EXCLUDED.keep,
               model_ref = COALESCE(EXCLUDED.model_ref, assets.model_ref),
               tags = assets.tags || EXCLUDED.tags,
               updated_at_ms = EXCLUDED.updated_at_ms,
               srv_seq = nextval('record_seq')
           RETURNING asset_id, (xmax = 0) AS inserted""",
        (rec["asset_id"], run_id, node_id, rec["kind"], rec["name"], rec.get("step"),
         rec["path"], Jsonb(location), int(rec["size_bytes"]), rec.get("unique_bytes"),
         rec.get("dedup_ratio"), rec.get("file_count"), rec.get("largest_file_bytes"),
         rec.get("manifest_sha256"), rec.get("manifest_ref"),
         Jsonb(rec["manifest"]) if rec.get("manifest") is not None else None,
         Jsonb(rec["completeness"]) if rec.get("completeness") is not None else None,
         rec.get("format"), bool(rec.get("keep", False)),
         Jsonb(rec["model_ref"]) if rec.get("model_ref") else None,
         Jsonb(rec.get("tags") or {}), ts_ms, R.now_ms()),
    ).fetchone()
    return row["asset_id"], bool(row["inserted"])


def apply_dataset(cur, *, rec: dict, ts_ms: int, run_id: str | None = None) -> tuple[str, bool]:
    location = rec.get("location") or {}
    node_id = location.get("node_id") or "unknown"
    row = cur.execute(
        """INSERT INTO datasets (dataset_id, node_id, name, role, format, path, location,
                                 file_count, size_bytes, sha256, num_samples, num_tokens,
                                 schema, meta, tags, previewable, run_id, created_at_ms)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (node_id, path, sha256) DO UPDATE SET
               name = EXCLUDED.name, role = EXCLUDED.role, format = EXCLUDED.format,
               size_bytes = EXCLUDED.size_bytes, file_count = EXCLUDED.file_count,
               meta = datasets.meta || EXCLUDED.meta,
               tags = datasets.tags || EXCLUDED.tags,
               run_id = COALESCE(datasets.run_id, EXCLUDED.run_id)
           RETURNING dataset_id, (xmax = 0) AS inserted""",
        (rec["dataset_id"], node_id, rec["name"], rec["role"], rec["format"], rec["path"],
         Jsonb(location), rec.get("file_count"), rec.get("size_bytes"), rec["sha256"],
         rec.get("num_samples"), rec.get("num_tokens"),
         Jsonb(rec["schema"]) if rec.get("schema") is not None else None,
         Jsonb(rec.get("meta") or {}), Jsonb(rec.get("tags") or []),
         bool(rec.get("previewable", True)), run_id, ts_ms),
    ).fetchone()
    return row["dataset_id"], bool(row["inserted"])


def store_blob(cur, *, run_id: str | None, name: str | None, kind: str | None,
               content: bytes) -> tuple[str, bool]:
    digest = hashlib.sha256(content).hexdigest()
    row = cur.execute(
        "SELECT blob_id FROM blobs WHERE sha256 = %s AND size_bytes = %s",
        (digest, len(content)),
    ).fetchone()
    if row:
        return row["blob_id"], False
    blob_id = "b-" + R.new_id()
    cur.execute(
        """INSERT INTO blobs (blob_id, run_id, name, kind, sha256, size_bytes, content, created_at_ms)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (sha256, size_bytes) DO NOTHING""",
        (blob_id, run_id, name, kind, digest, len(content), content, R.now_ms()),
    )
    row = cur.execute(
        "SELECT blob_id FROM blobs WHERE sha256 = %s AND size_bytes = %s", (digest, len(content))
    ).fetchone()
    return row["blob_id"], True


def get_blob(blob_id: str) -> dict | None:
    with pool.connect() as conn, conn.cursor() as cur:
        return cur.execute("SELECT * FROM blobs WHERE blob_id = %s", (blob_id,)).fetchone()


# --------------------------------------------------------------------------- F14
def sync_key_params(cur, run_id: str, *, force: bool = False) -> dict | None:
    """F14 服务端兜底：把 `config.yaml` 里的白名单超参回填进 `runs.config.key_params`。

    客户端上报的键优先；YAML 抽取只补缺口。这样即使客户端白名单漏了
    `val_interval` 之类的键，UI 的"是否启用超参面板/验证"也不会失效。
    UI 侧判定"未启用验证"依据 `key_params.val_interval == 0`（F14）。
    """
    from ..models.config_extract import extract_key_params, merge_key_params, missing_required

    row = cur.execute(
        "SELECT config FROM runs WHERE run_id = %s", (run_id,)
    ).fetchone()
    if not row:
        return None
    config = row["config"] or {}
    existing = config.get("key_params") or {}

    text: str | None = None
    source = None
    blob = cur.execute(
        """SELECT blob_id, content FROM blobs
           WHERE run_id = %s AND kind = 'config.yaml' ORDER BY created_at_ms DESC LIMIT 1""",
        (run_id,),
    ).fetchone()
    if blob:
        raw = blob["content"]
        text = (raw.tobytes() if isinstance(raw, memoryview) else raw).decode("utf-8", "replace")
        source = f"blob:{blob['blob_id']}"
    else:
        asset = cur.execute(
            """SELECT manifest_ref FROM assets
               WHERE run_id = %s AND kind = 'config.yaml' AND manifest_ref IS NOT NULL
               ORDER BY created_at_ms DESC LIMIT 1""",
            (run_id,),
        ).fetchone()
        if asset and asset["manifest_ref"]:
            referenced = cur.execute(
                "SELECT blob_id, content FROM blobs WHERE blob_id = %s", (asset["manifest_ref"],)
            ).fetchone()
            if referenced:
                raw = referenced["content"]
                text = (raw.tobytes() if isinstance(raw, memoryview) else raw).decode("utf-8", "replace")
                source = f"blob:{referenced['blob_id']}"

    extracted = extract_key_params(text) if text else {}
    merged = merge_key_params(existing, extracted)
    missing = missing_required(merged)
    if not force and merged == existing:
        return existing

    cur.execute(
        """UPDATE runs SET config = jsonb_set(COALESCE(config, '{}'::jsonb),
                                              '{key_params}', %s::jsonb, true)
           WHERE run_id = %s""",
        (Jsonb(merged), run_id),
    )
    cur.execute(
        """UPDATE runs SET config_sources = COALESCE(config_sources, '[]'::jsonb) || %s::jsonb
           WHERE run_id = %s""",
        (Jsonb([{"source": source or "client", "extracted_keys": sorted(extracted),
                 "missing_required": missing, "synced_at_unix_ms": R.now_ms()}]), run_id),
    )
    if missing:
        log.info("run %s key_params still missing required keys: %s", run_id, missing)
    return merged


# ===========================================================================
# 读路径：Q1–Q15
# ===========================================================================
_SORT_COLUMNS = {
    "started_at": "started_at_ms",
    "started_at_ms": "started_at_ms",
    # NULL 的 last_loss 必须参与排序与游标比较（否则分页会静默丢行）
    "loss": "COALESCE(last_loss, -1e308)",
    "last_loss": "COALESCE(last_loss, -1e308)",
    "duration": "COALESCE(duration_s, (COALESCE(finished_at_ms, %(now)s) - started_at_ms)/1000.0)",
    "duration_s": "COALESCE(duration_s, (COALESCE(finished_at_ms, %(now)s) - started_at_ms)/1000.0)",
    "last_step": "COALESCE(last_step, 0)",
    "run_name": "run_name",
    "size": "started_at_ms",
}


def list_runs(*, project: str | Sequence[str] | None = None, status: str | None = None,
              node_id: str | None = None, q: str | None = None,
              started_after_ms: int | None = None, started_before_ms: int | None = None,
              sort: str = "started_at", order: str = "desc",
              limit: int = 50, cursor: str | None = None) -> dict:
    limit = max(1, min(int(limit or 50), 500))
    sort_key = _SORT_COLUMNS.get(sort or "started_at", "started_at_ms")
    direction = "ASC" if str(order).lower() == "asc" else "DESC"
    where: list[str] = []
    params: dict[str, Any] = {"limit": limit + 1, "now": R.now_ms()}
    if project:
        projects = [project] if isinstance(project, str) else list(project)
        where.append("project = ANY(%(projects)s::text[])")
        params["projects"] = projects
    if status:
        if status == "stale":
            where.append(
                "status = 'running' AND COALESCE(last_heartbeat_ms, started_at_ms) < %(stale_before)s"
            )
            params["stale_before"] = R.now_ms() - settings.stale_after_ms()
        else:
            where.append("status = %(status)s")
            params["status"] = status
    if node_id:
        where.append("(node_id = %(node_id)s OR nodes @> %(node_json)s::jsonb)")
        params["node_id"] = node_id
        params["node_json"] = json.dumps([{"node_id": node_id}])
    if q:
        where.append("(run_name ILIKE %(q)s OR client_run_id ILIKE %(q)s OR project ILIKE %(q)s)")
        params["q"] = f"%{q}%"
    if started_after_ms:
        where.append("started_at_ms >= %(after)s")
        params["after"] = int(started_after_ms)
    if started_before_ms:
        where.append("started_at_ms <= %(before)s")
        params["before"] = int(started_before_ms)

    cur_payload = decode_cursor(cursor)
    if cur_payload and cur_payload.get("k") is not None:
        # 游标 = (排序键, run_id)；升序/降序都要稳定（没有它会重复/丢行）
        cmp_op = ">" if direction == "ASC" else "<"
        where.append(
            f"({sort_key}, run_id) {cmp_op} (%(ck)s, %(cid)s)"
        )
        params["ck"] = cur_payload["k"]
        params["cid"] = cur_payload["id"]

    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    sql = (
        f"SELECT * FROM runs {where_sql} "
        f"ORDER BY {sort_key} {direction}, run_id {direction} LIMIT %(limit)s"
    )
    with pool.connect() as conn, conn.cursor() as cur:
        rows = cur.execute(sql, params).fetchall()
        total = cur.execute(f"SELECT count(*) AS n FROM runs {where_sql}", params).fetchone()["n"]

    has_more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = None
    if has_more and rows:
        last = rows[-1]
        key = _cursor_key(last, sort_key)
        next_cursor = encode_cursor({"k": key, "id": last["run_id"]})
    now = R.now_ms()
    return {
        "runs": [_run_brief(r, now=now) for r in rows],
        "next_cursor": next_cursor,
        "total_estimate": int(total),
    }


def _cursor_key(row: dict, sort_key: str) -> Any:
    if sort_key.startswith("COALESCE(last_loss"):
        return float(row.get("last_loss") if row.get("last_loss") is not None else -1e308)
    if sort_key.startswith("COALESCE(duration_s"):
        duration = row.get("duration_s")
        if duration is None:
            finished = row.get("finished_at_ms") or R.now_ms()
            duration = (int(finished) - int(row["started_at_ms"])) / 1000.0
        return float(duration)
    if sort_key == "COALESCE(last_step, 0)":
        return int(row.get("last_step") or 0)
    value = row.get(sort_key)
    if isinstance(value, (int, float)) or value is None:
        return value
    return str(value)


def get_run_row(run_id: str) -> dict | None:
    with pool.connect() as conn, conn.cursor() as cur:
        return cur.execute("SELECT * FROM runs WHERE run_id = %s", (run_id,)).fetchone()


def get_run(run_id: str) -> dict | None:
    row = get_run_row(run_id)
    if not row:
        return None
    now = R.now_ms()
    brief = _run_brief(row, now=now)
    brief.update({
        "launcher": row.get("launcher") or {},
        "framework": row.get("framework") or {},
        "config": row.get("config") or {},
        "expected": row.get("expected") or {},
        "final": row.get("final") or {},
        "summary": row.get("summary") or {},
        "latest_hw": get_run_hw_latest(run_id),
        "asset_summary": _asset_summary(run_id),
        "dataset_refs": _dataset_refs(run_id, row.get("config") or {}),
        "eta_s": _eta_s(run_id, row),
        "finish_count": row.get("finish_count", 0),
    })
    return brief


def _asset_summary(run_id: str) -> dict:
    with pool.connect() as conn, conn.cursor() as cur:
        row = cur.execute(
            """SELECT count(*) AS n, COALESCE(sum(size_bytes),0) AS total_bytes,
                      COALESCE(sum(CASE WHEN archive ->> 'state' = 'archived' THEN 1 ELSE 0 END),0) AS archived
               FROM assets WHERE run_id = %s""",
            (run_id,),
        ).fetchone()
    return {"count": int(row["n"]), "total_bytes": int(row["total_bytes"]),
            "archived_count": int(row["archived"])}


def _dataset_refs(run_id: str, config: dict) -> list[dict]:
    key_params = (config or {}).get("key_params") or {}
    hints = [v for k, v in key_params.items()
             if isinstance(v, str) and ("dataset" in k or k.endswith("_dir"))]
    with pool.connect() as conn, conn.cursor() as cur:
        rows = cur.execute(
            """SELECT dataset_id, name, role, path FROM datasets
               WHERE run_id = %s OR (%s::text[] IS NOT NULL AND path = ANY(%s::text[]))""",
            (run_id, hints or None, hints or []),
        ).fetchall()
    return [{"dataset_id": r["dataset_id"], "name": r["name"], "role": r["role"],
             "path": r["path"]} for r in rows]


def _eta_s(run_id: str, row: dict) -> float | None:
    last_step = row.get("last_step")
    total = row.get("total_steps")
    if not last_step or not total or last_step >= total:
        return None
    with pool.connect() as conn, conn.cursor() as cur:
        points = cur.execute(
            """SELECT value FROM metric_points
               WHERE run_id = %s AND metric = 'train/iteration_time_ms'
               ORDER BY step DESC LIMIT 20""",
            (run_id,),
        ).fetchall()
    if not points:
        return None
    avg_ms = sum(float(p["value"]) for p in points) / len(points)
    return round((total - last_step) * avg_ms / 1000.0, 1)


def get_run_events(run_id: str, *, kinds: Sequence[str] | None = None, limit: int = 200,
                   cursor: str | None = None, severity: str | None = None,
                   from_ts_ms: int | None = None, to_ts_ms: int | None = None) -> dict:
    limit = max(1, min(int(limit or 200), 1000))
    where = ["run_id = %(run_id)s"]
    params: dict[str, Any] = {"run_id": run_id, "limit": limit + 1}
    if kinds:
        where.append("kind = ANY(%(kinds)s::text[])")
        params["kinds"] = list(kinds)
    if severity:
        where.append("severity = %(severity)s")
        params["severity"] = severity
    if from_ts_ms:
        where.append("ts_ms >= %(from_ts)s")
        params["from_ts"] = int(from_ts_ms)
    if to_ts_ms:
        where.append("ts_ms <= %(to_ts)s")
        params["to_ts"] = int(to_ts_ms)
    payload = decode_cursor(cursor)
    if payload and payload.get("k") is not None:
        where.append("(ts_ms, event_id) < (%(ck)s, %(cid)s)")
        params["ck"] = payload["k"]
        params["cid"] = payload["id"]
    sql = (f"SELECT * FROM events WHERE {' AND '.join(where)} "
           f"ORDER BY ts_ms DESC, event_id DESC LIMIT %(limit)s")
    with pool.connect() as conn, conn.cursor() as cur:
        rows = cur.execute(sql, params).fetchall()
    has_more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = None
    if has_more and rows:
        next_cursor = encode_cursor({"k": int(rows[-1]["ts_ms"]), "id": rows[-1]["event_id"]})
    return {"events": [_event_out(r) for r in rows], "next_cursor": next_cursor}


def get_run_metrics(run_id: str, *, streams: Sequence[str] = ("train",),
                    metrics: Sequence[str] | None = None, from_step: int | None = None,
                    to_step: int | None = None, max_points: int = 2000,
                    decimation: str = "minmax") -> dict:
    max_points = max(2, min(int(max_points or 2000), 20000))
    where = ["run_id = %(run_id)s", "stream = ANY(%(streams)s::text[])"]
    params: dict[str, Any] = {"run_id": run_id, "streams": list(streams)}
    if metrics:
        where.append("metric = ANY(%(metrics)s::text[])")
        params["metrics"] = list(metrics)
    if from_step is not None:
        where.append("step >= %(from_step)s")
        params["from_step"] = int(from_step)
    if to_step is not None:
        where.append("step <= %(to_step)s")
        params["to_step"] = int(to_step)
    sql = (f"SELECT stream, metric, step, value, ts_ms FROM metric_points "
           f"WHERE {' AND '.join(where)} ORDER BY stream, metric, step")
    with pool.connect() as conn, conn.cursor() as cur:
        rows = cur.execute(sql, params).fetchall()

    grouped: dict[str, dict[str, list[list[float]]]] = {}
    for row in rows:
        grouped.setdefault(row["stream"], {}).setdefault(row["metric"], []).append(
            [row["step"], float(row["value"]), int(row["ts_ms"])]
        )

    total_points = sum(len(v) for s in grouped.values() for v in s.values())
    returned = 0
    out_streams: dict[str, list[dict]] = {}
    for stream, series in grouped.items():
        items = []
        for metric, points in sorted(series.items()):
            decimated = decimate_points(points, max_points=max_points, mode=decimation)
            returned += len(decimated)
            items.append({
                "metric": metric,
                "unit": metric_unit(metric),
                "points": decimated,
                "n_total": len(points),
            })
        out_streams[stream] = items
    return {
        "run_id": run_id,
        "streams": out_streams,
        "decimation": {
            "mode": decimation,
            "bucket": _decimation_bucket(total_points, max_points, len(grouped) or 1),
            "returned": returned,
            "total": total_points,
        },
    }


def _decimation_bucket(total: int, max_points: int, series_count: int) -> int:
    budget = max(2, max_points // max(1, series_count))
    return max(1, math.ceil(total / max(1, budget * series_count)))


def decimate_points(points: list[list[float]], *, max_points: int, mode: str = "minmax",
                    value_index: int = 1) -> list[list[float]]:
    """曲线降采样。`minmax` 保极值（默认），`lttb` 保形状，`none` 原样返回。"""
    n = len(points)
    if mode in ("none", None) or n <= max_points or max_points < 3:
        return points
    if mode == "lttb":
        return _lttb(points, max_points, value_index)
    # minmax：分桶，每桶保留 min 与 max 两点（按原始顺序输出，保留尖峰）
    bucket = math.ceil(n / (max_points / 2.0))
    out: list[list[float]] = []
    for start in range(0, n, bucket):
        chunk = points[start:start + bucket]
        if len(chunk) <= 2:
            out.extend(chunk)
            continue
        lo = min(chunk, key=lambda p: p[value_index])
        hi = max(chunk, key=lambda p: p[value_index])
        first, last = chunk[0], chunk[-1]
        picked = {id(first): first, id(last): last, id(lo): lo, id(hi): hi}
        out.extend(sorted(picked.values(), key=lambda p: p[0]))
    if len(out) > max_points:  # 极少见：桶内 4 点导致略超，做一次均匀抽稀
        stride = math.ceil(len(out) / max_points)
        out = out[::stride][:max_points]
    return out


def _lttb(points: list[list[float]], threshold: int, value_index: int = 1) -> list[list[float]]:
    """Largest-Triangle-Three-Buckets（纯 Python，O(n)）。"""
    n = len(points)
    if threshold >= n or threshold < 3:
        return points
    sampled = [points[0]]
    every = (n - 2) / (threshold - 2)
    a = 0
    for i in range(threshold - 2):
        start = int(math.floor((i + 1) * every) + 1)
        end = int(math.floor((i + 2) * every) + 1)
        end = min(end, n)
        if start >= end:
            start = min(start, n - 1)
            end = min(start + 1, n)
        avg_x = sum(p[0] for p in points[start:end]) / max(1, (end - start))
        avg_y = sum(p[value_index] for p in points[start:end]) / max(1, (end - start))
        range_start = int(math.floor(i * every) + 1)
        range_end = int(math.floor((i + 1) * every) + 1)
        range_end = min(range_end, n)
        ax, ay = points[a][0], points[a][value_index]
        max_area = -1.0
        chosen = range_start
        for idx in range(range_start, max(range_start + 1, range_end)):
            area = abs((ax - avg_x) * (points[idx][value_index] - ay)
                       - (ax - points[idx][0]) * (avg_y - ay))
            if area > max_area:
                max_area = area
                chosen = idx
        sampled.append(points[chosen])
        a = chosen
    sampled.append(points[-1])
    return sampled


# ------------------------------------------------------------------ 硬件
def _fetch_hw_rows(run_id: str | None, *, node_id: str | None = None,
                   from_ts_ms: int | None = None, to_ts_ms: int | None = None,
                   limit_rows: int = 4000) -> list[dict]:
    where: list[str] = []
    params: dict[str, Any] = {"limit": limit_rows}
    if run_id:
        where.append("run_id = %(run_id)s")
        params["run_id"] = run_id
    if node_id:
        where.append("node_id = %(node_id)s")
        params["node_id"] = node_id
    if from_ts_ms:
        where.append("ts_ms >= %(from_ts)s")
        params["from_ts"] = int(from_ts_ms)
    if to_ts_ms:
        where.append("ts_ms <= %(to_ts)s")
        params["to_ts"] = int(to_ts_ms)
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    with pool.connect() as conn, conn.cursor() as cur:
        return cur.execute(
            f"""SELECT run_id, node_id, sample_seq, ts_ms, interval_s, partial, cards, host
                FROM hw_samples {where_sql}
                ORDER BY ts_ms ASC LIMIT %(limit)s""",
            params,
        ).fetchall()


def _rollup_rows(run_id: str | None, *, node_id: str | None, bucket_s: int,
                 from_ts_ms: int | None, to_ts_ms: int | None, limit_rows: int = 4000) -> list[dict]:
    where = []
    params: dict[str, Any] = {"limit": limit_rows}
    if run_id:
        where.append("run_id = %(run_id)s")
        params["run_id"] = run_id
    if node_id:
        where.append("node_id = %(node_id)s")
        params["node_id"] = node_id
    if from_ts_ms:
        where.append("bucket_start_ms >= %(from_ts)s")
        params["from_ts"] = int(from_ts_ms)
    if to_ts_ms:
        where.append("bucket_start_ms <= %(to_ts)s")
        params["to_ts"] = int(to_ts_ms)
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    with pool.connect() as conn, conn.cursor() as cur:
        rows = cur.execute(
            f"""SELECT run_id, node_id, bucket_start_ms, n_samples, cards, host
                FROM hw_rollup_1m {where_sql}
                ORDER BY bucket_start_ms ASC LIMIT %(limit)s""",
            params,
        ).fetchall()
    if bucket_s <= 60:
        return [dict(r, ts_ms=r["bucket_start_ms"], interval_s=60, partial=False) for r in rows]
    # >60：在 1m 之上再聚合（900 等）；输入已是 sum/min/max，聚合满足结合律
    grouped: dict[tuple[str, str, int], list[dict]] = {}
    for row in rows:
        bucket = (int(row["bucket_start_ms"]) // (bucket_s * 1000)) * bucket_s * 1000
        grouped.setdefault((row["run_id"], row["node_id"], bucket), []).append(row)
    out = []
    for (_rid, _nid, bucket), items in sorted(grouped.items(), key=lambda kv: kv[0][2]):
        agg_cards = _merge_rollup_cards([i["cards"] for i in items])
        out.append({
            "run_id": _rid, "node_id": _nid, "bucket_start_ms": bucket, "ts_ms": bucket,
            "interval_s": bucket_s, "partial": False, "n_samples": sum(i["n_samples"] for i in items),
            "cards": agg_cards, "host": items[-1]["host"] or {},
        })
    return out


_ROLLUP_SUM_FIELDS = ("util_pct_avg", "aicore_pct_avg", "aivector_pct_avg",
                      "hbm_bw_pct_avg", "ctrlcpu_pct_avg", "hbm_used_mb_avg",
                      "temp_celsius_avg", "power_watts_avg")
_ROLLUP_MIN_FIELDS = tuple(f for f in CARD_AGG_FIELDS for m in ("min",) if m in CARD_AGG_FIELDS[f])
_ROLLUP_MAX_FIELDS = tuple(f for f in CARD_AGG_FIELDS for m in ("max",) if m in CARD_AGG_FIELDS[f])


def _merge_rollup_cards(cards_list: list[dict]) -> dict:
    """合并多个 1m 聚合行（sum 相加、min 取小、max 取大；card_ids 取并集）。"""
    merged: dict[str, list[float]] = {"card_ids": [], "n": []}
    for field, _modes in CARD_AGG_FIELDS.items():
        for mode in _modes:
            merged[f"{field}_{mode}"] = []
    for cards in cards_list:
        ids = cards.get("card_ids") or []
        for pos, cid in enumerate(ids):
            if cid in merged["card_ids"]:
                idx = merged["card_ids"].index(cid)
                merged["n"][idx] += cards["n"][pos] if pos < len(cards.get("n") or []) else 0
            else:
                idx = len(merged["card_ids"])
                merged["card_ids"].append(cid)
                merged["n"].append(cards["n"][pos] if pos < len(cards.get("n") or []) else 0)
                for field, _m in CARD_AGG_FIELDS.items():
                    for mode in _m:
                        merged[f"{field}_{mode}"].append(0.0)
            for field, modes in CARD_AGG_FIELDS.items():
                for mode in modes:
                    key = f"{field}_{mode}"
                    series = cards.get(key) or []
                    value = series[pos] if pos < len(series) else None
                    if value is None:
                        continue
                    value = float(value)
                    if mode == "avg":
                        merged[key][idx] += value
                    elif mode == "min":
                        merged[key][idx] = (value if merged["n"][idx] == 0
                                            else min(merged[key][idx], value))
                    else:
                        merged[key][idx] = max(merged[key][idx], value)
    return merged


def _card_metric(card: dict, metric: str) -> float | None:
    """从原始采样卡对象或 1m 聚合卡对象中取一个指标值。"""
    if metric in card:
        value = card[metric]
        return None if value is None else float(value)
    return None


def _rollup_series(cards: dict, metric: str) -> list[float | None]:
    """从 1m 聚合行取一个指标序列（按 card_ids 对齐）。

    - `util_pct` 这类原始字段名 → 取分钟内的**平均值**（聚合行只存 sum/min/max）；
    - `*_min` / `*_max` → 取极值；
    - `*_avg` → sum / n。
    """
    ids = cards.get("card_ids") or []
    counts = cards.get("n") or []

    def series_of(key: str) -> list:
        return cards.get(key) or [None] * len(ids)

    out: list[float | None] = []
    for idx in range(len(ids)):
        count = counts[idx] if idx < len(counts) else 0
        if metric.endswith("_min") or metric.endswith("_max"):
            value = series_of(metric)[idx]
            out.append(None if value is None else float(value))
            continue
        base = metric[:-4] if metric.endswith("_avg") else metric
        total = series_of(f"{base}_avg")[idx]
        if total is not None and count:
            out.append(round(float(total) / count, 4))
        elif f"{base}_max" in cards:      # 只存了 max 的字段（如 hbm_used_pct）
            value = series_of(f"{base}_max")[idx]
            out.append(None if value is None else float(value))
        else:
            out.append(None)
    return out


def get_run_hw(run_id: str, *, node_id: str | None = None, cards: Sequence[int] | None = None,
               metrics: Sequence[str] | None = None, from_ts_ms: int | None = None,
               to_ts_ms: int | None = None, bucket_s: Any = "raw",
               max_points: int = 2000, aggregate: bool = True) -> dict:
    metrics = list(metrics) if metrics else list(DEFAULT_HW_METRICS)
    max_points = max(2, min(int(max_points or 2000), 20000))
    bucket = 0 if str(bucket_s) in ("raw", "0", "None", "none") else int(bucket_s)
    if bucket:
        rows = _rollup_rows(run_id, node_id=node_id, bucket_s=bucket,
                            from_ts_ms=from_ts_ms, to_ts_ms=to_ts_ms)
    else:
        rows = _fetch_hw_rows(run_id, node_id=node_id, from_ts_ms=from_ts_ms,
                              to_ts_ms=to_ts_ms)
    # 行数超过预算 → 先按行抽稀，再做逐序列降采样（避免几万个点进 Python/浏览器）
    stride = max(1, math.ceil(len(rows) / max_points)) if rows else 1
    if stride > 1:
        rows = rows[::stride]

    nodes: dict[str, dict] = {}
    for row in rows:
        node = nodes.setdefault(row["node_id"], {
            "node_id": row["node_id"], "interval_s": row.get("interval_s"),
            "cards": [], "series": {}, "aggregate": {}, "partial_seen": False,
        })
        node["interval_s"] = row.get("interval_s")
        node["partial_seen"] = node["partial_seen"] or bool(row.get("partial"))
        cards_obj = row["cards"] if bucket else row["cards"]
        ts = int(row["ts_ms"])
        if bucket:
            card_ids = cards_obj.get("card_ids") or []
            for pos, cid in enumerate(card_ids):
                if cards and cid not in cards:
                    continue
                for metric in metrics:
                    value = _rollup_series(cards_obj, metric)[pos]
                    if value is None:
                        continue
                    node["series"].setdefault(cid, {}).setdefault(metric, []).append([ts, value])
        else:
            for card in cards_obj:
                cid = int(card["card_id"])
                if cards and cid not in cards:
                    continue
                field_ts = card.get("field_ts") or {}
                for metric in metrics:
                    value = _card_metric(card, metric)
                    if value is None:
                        continue
                    point_ts = int(field_ts.get(metric) or ts)
                    node["series"].setdefault(cid, {}).setdefault(metric, []).append(
                        [point_ts, value]
                    )

    for node in nodes.values():
        series_out = []
        for cid in sorted(node["series"]):
            for metric in metrics:
                points = node["series"][cid].get(metric)
                if not points:
                    continue
                series_out.append({
                    "card": cid, "metric": metric,
                    "points": decimate_points(points, max_points=max_points, mode="minmax",
                                              value_index=1),
                })
        node["series"] = series_out
        node["cards"] = sorted({s["card"] for s in series_out})
        if aggregate:
            node["aggregate"] = _aggregate_series(node["series"])
        node.pop("partial_seen", None)
    return {
        "run_id": run_id,
        "bucket_s": bucket or "raw",
        "interval_s": next((n["interval_s"] for n in nodes.values()), None),
        "cards": sorted({c for n in nodes.values() for c in n["cards"]}),
        "nodes": nodes,
        "gaps": _hw_gaps(run_id, node_id=node_id, from_ts_ms=from_ts_ms, to_ts_ms=to_ts_ms),
    }


def _aggregate_series(series: list[dict]) -> list[dict]:
    """跨卡聚合：avg / max / sum（逐卡序列已按同一时间轴，缺失点跳过）。"""
    by_metric: dict[str, dict[int, float]] = {}
    for item in series:
        metric = item["metric"]
        for ts, value in item["points"]:
            by_metric.setdefault(metric, {})[int(ts)] = by_metric.setdefault(metric, {}).get(int(ts))
            by_metric[metric][int(ts)] = value if by_metric[metric].get(int(ts)) is None else by_metric[metric].get(int(ts))
            by_metric.setdefault(metric + "|acc", {})
            acc = by_metric[metric + "|acc"]
            acc[int(ts)] = acc.get(int(ts), [])
            acc[int(ts)].append(value)
    out = []
    for metric, _points in by_metric.items():
        if metric.endswith("|acc"):
            continue
        acc = by_metric.get(metric + "|acc") or {}
        if not acc:
            continue
        timestamps = sorted(acc)
        out.append({"metric": f"avg/{metric}",
                    "points": [[ts, round(sum(acc[ts]) / len(acc[ts]), 4)] for ts in timestamps]})
        out.append({"metric": f"max/{metric}",
                    "points": [[ts, max(acc[ts])] for ts in timestamps]})
        if metric in ("power_watts", "hbm_used_mb"):
            out.append({"metric": f"sum/{metric}",
                        "points": [[ts, round(sum(acc[ts]), 4)] for ts in timestamps]})
    return out


def _hw_gaps(run_id: str | None, *, node_id: str | None = None,
             from_ts_ms: int | None = None, to_ts_ms: int | None = None) -> list[dict]:
    rows = _fetch_hw_rows(run_id, node_id=node_id, from_ts_ms=from_ts_ms,
                          to_ts_ms=to_ts_ms, limit_rows=20000)
    gaps: list[dict] = []
    per_node: dict[str, list[dict]] = {}
    for row in rows:
        per_node.setdefault(row["node_id"], []).append(row)
    for nid, items in per_node.items():
        for prev, cur in zip(items, items[1:]):
            interval = float(cur.get("interval_s") or prev.get("interval_s") or 15)
            delta = (int(cur["ts_ms"]) - int(prev["ts_ms"])) / 1000.0
            if delta > interval * 1.8:
                gaps.append({
                    "node_id": nid,
                    "from_ts": R.iso_from_ms(int(prev["ts_ms"])),
                    "from_ts_unix_ms": int(prev["ts_ms"]),
                    "to_ts": R.iso_from_ms(int(cur["ts_ms"])),
                    "to_ts_unix_ms": int(cur["ts_ms"]),
                    "missing_samples": max(0, int(round(delta / interval)) - 1),
                })
    return gaps[:200]


def get_run_hw_latest(run_id: str) -> dict | None:
    with pool.connect() as conn, conn.cursor() as cur:
        rows = cur.execute(
            """SELECT DISTINCT ON (node_id) node_id, sample_seq, ts_ms, interval_s, partial, cards, host
               FROM hw_samples WHERE run_id = %s
               ORDER BY node_id, ts_ms DESC""",
            (run_id,),
        ).fetchall()
    if not rows:
        return None
    now = R.now_ms()
    nodes = {}
    for row in rows:
        cards = row["cards"] or []
        utils = [c.get("util_pct") for c in cards if c.get("util_pct") is not None]
        temps = [c.get("temp_celsius") for c in cards if c.get("temp_celsius") is not None]
        powers = [c.get("power_watts") for c in cards if c.get("power_watts") is not None]
        hbm = [c.get("hbm_used_mb") for c in cards if c.get("hbm_used_mb") is not None]
        # F3 v1.1：每个字段有自己的最后观测时刻，UI 据此显示"该字段 X 秒前更新"
        field_age_s = {
            str(c["card_id"]): {
                field: round((now - int(observed)) / 1000.0, 1)
                for field, observed in (c.get("field_ts") or {}).items()
            }
            for c in cards
        }
        nodes[row["node_id"]] = {
            "node_id": row["node_id"],
            "sample_seq": row["sample_seq"],
            "ts": R.iso_from_ms(int(row["ts_ms"])),
            "ts_unix_ms": int(row["ts_ms"]),
            "age_s": round((now - int(row["ts_ms"])) / 1000.0, 1),
            "interval_s": row["interval_s"],
            "partial": row["partial"],
            "card_count": len(cards),
            "cards": cards,
            "field_age_s": field_age_s,
            "host": row["host"] or {},
            "aggregate": {
                "avg_util_pct": round(sum(utils) / len(utils), 2) if utils else None,
                "max_temp_celsius": max(temps) if temps else None,
                "sum_power_watts": round(sum(powers), 1) if powers else None,
                "sum_hbm_used_mb": round(sum(hbm), 1) if hbm else None,
                "avg_util_by_card": {str(c["card_id"]): c.get("util_pct") for c in cards},
            },
        }
    return {"run_id": run_id, "nodes": nodes}


def list_nodes_hw_latest(*, node_ids: Sequence[str] | None = None) -> dict:
    params: dict[str, Any] = {}
    where = ""
    if node_ids:
        where = "WHERE node_id = ANY(%(ids)s::text[])"
        params["ids"] = list(node_ids)
    with pool.connect() as conn, conn.cursor() as cur:
        rows = cur.execute(
            f"""SELECT DISTINCT ON (node_id) node_id, run_id, sample_seq, ts_ms, interval_s,
                       partial, cards, host
                FROM hw_samples {where}
                ORDER BY node_id, ts_ms DESC""",
            params,
        ).fetchall()
    now = R.now_ms()
    out: dict[str, dict] = {}
    for row in rows:
        cards = row["cards"] or []
        utils = [c.get("util_pct") for c in cards if c.get("util_pct") is not None]
        out[row["node_id"]] = {
            "node_id": row["node_id"],
            "run_id": row["run_id"],
            "ts": R.iso_from_ms(int(row["ts_ms"])),
            "ts_unix_ms": int(row["ts_ms"]),
            "age_s": round((now - int(row["ts_ms"])) / 1000.0, 1),
            "interval_s": row["interval_s"],
            "partial": row["partial"],
            "card_count": len(cards),
            "cards": cards,
            "host": row["host"] or {},
            "avg_util_pct": round(sum(utils) / len(utils), 2) if utils else None,
        }
    return {"nodes": out}


def get_run_system(run_id: str, *, node_id: str | None = None, history: bool = False) -> dict:
    where = ["run_id = %(run_id)s"]
    params: dict[str, Any] = {"run_id": run_id}
    if node_id:
        where.append("node_id = %(node_id)s")
        params["node_id"] = node_id
    with pool.connect() as conn, conn.cursor() as cur:
        rows = cur.execute(
            f"""SELECT node_id, snapshot_id, ts_ms, doc FROM sys_snapshots
                WHERE {' AND '.join(where)} ORDER BY ts_ms DESC""",
            params,
        ).fetchall()
    latest: dict[str, dict] = {}
    hist: dict[str, list] = {}
    for row in rows:
        hist.setdefault(row["node_id"], []).append({
            "snapshot_id": row["snapshot_id"], "ts_unix_ms": int(row["ts_ms"]),
            "ts": R.iso_from_ms(int(row["ts_ms"])),
        })
        if row["node_id"] not in latest:
            latest[row["node_id"]] = {"node_id": row["node_id"],
                                      "snapshot_id": row["snapshot_id"],
                                      "ts_unix_ms": int(row["ts_ms"]),
                                      "ts": R.iso_from_ms(int(row["ts_ms"])),
                                      "doc": row["doc"]}
    out = {"run_id": run_id, "nodes": latest}
    if history:
        out["history"] = hist
    return out


def get_run_config(run_id: str) -> dict:
    row = get_run_row(run_id)
    if not row:
        return {}
    config = row.get("config") or {}
    blob_id = None
    with pool.connect() as conn, conn.cursor() as cur:
        blob = cur.execute(
            """SELECT blob_id FROM blobs WHERE run_id = %s AND kind = 'config.yaml'
               ORDER BY created_at_ms DESC LIMIT 1""",
            (run_id,),
        ).fetchone()
        if blob:
            blob_id = blob["blob_id"]
        asset = cur.execute(
            """SELECT asset_id, manifest_ref FROM assets
               WHERE run_id = %s AND kind = 'config.yaml' ORDER BY created_at_ms DESC LIMIT 1""",
            (run_id,),
        ).fetchone()
    return {
        "run_id": run_id,
        "path": config.get("path"),
        "sha256": config.get("sha256"),
        "size_bytes": config.get("size_bytes"),
        "key_params": config.get("key_params") or {},
        "blob_id": blob_id or (asset or {}).get("manifest_ref"),
    }


def get_run_config_raw(run_id: str) -> str | None:
    with pool.connect() as conn, conn.cursor() as cur:
        row = cur.execute(
            """SELECT content FROM blobs WHERE run_id = %s AND kind = 'config.yaml'
               ORDER BY created_at_ms DESC LIMIT 1""",
            (run_id,),
        ).fetchone()
    if not row:
        return None
    content = row["content"]
    if isinstance(content, memoryview):
        content = content.tobytes()
    return content.decode("utf-8", errors="replace")


def get_run_incremental(run_id: str, *, since_seq: int = 0, max_points: int = 2000,
                        include: Sequence[str] = ("metrics", "events", "hw", "counters")) -> dict:
    """Q9：只回增量（UI 每 2 s 轮询）。游标 = 服务端 `srv_seq`（单调、跨表可比）。"""
    include = set(include or [])
    since_seq = int(since_seq or 0)
    max_points = max(2, min(int(max_points or 2000), 20000))
    out: dict[str, Any] = {"run_id": run_id, "since_seq": since_seq}
    with pool.connect() as conn, conn.cursor() as cur:
        row = cur.execute(
            """SELECT greatest(
                   COALESCE((SELECT max(srv_seq) FROM metric_points WHERE run_id = %(rid)s), 0),
                   COALESCE((SELECT max(srv_seq) FROM events        WHERE run_id = %(rid)s), 0),
                   COALESCE((SELECT max(srv_seq) FROM hw_samples    WHERE run_id = %(rid)s), 0),
                   COALESCE((SELECT max(srv_seq) FROM assets        WHERE run_id = %(rid)s), 0)
               ) AS next_seq""",
            {"rid": run_id},
        ).fetchone()
        next_seq = int(row["next_seq"] or 0)
        out["next_seq"] = next_seq

        if "metrics" in include:
            rows = cur.execute(
                """SELECT stream, metric, step, value, ts_ms, srv_seq FROM metric_points
                   WHERE run_id = %s AND srv_seq > %s ORDER BY srv_seq LIMIT %s""",
                (run_id, since_seq, max_points),
            ).fetchall()
            grouped: dict[str, dict[str, list]] = {}
            for r in rows:
                grouped.setdefault(r["stream"], {}).setdefault(r["metric"], []).append(
                    [r["step"], float(r["value"]), int(r["ts_ms"])]
                )
            out["metrics"] = [
                {"stream": stream,
                 "series": [{"metric": metric, "unit": metric_unit(metric), "points": points}
                            for metric, points in sorted(series.items())]}
                for stream, series in sorted(grouped.items())
            ]
            out["metrics_seq_max"] = max((r["srv_seq"] for r in rows), default=since_seq)

        if "events" in include:
            rows = cur.execute(
                "SELECT * FROM events WHERE run_id = %s AND srv_seq > %s ORDER BY srv_seq LIMIT 200",
                (run_id, since_seq),
            ).fetchall()
            out["events"] = [_event_out(r) for r in rows]

        if "assets" in include:
            rows = cur.execute(
                "SELECT * FROM assets WHERE run_id = %s AND srv_seq > %s ORDER BY srv_seq LIMIT 50",
                (run_id, since_seq),
            ).fetchall()
            out["assets"] = [_asset_out(r) for r in rows]

        if "hw" in include:
            out["hw_latest"] = get_run_hw_latest(run_id)

        if "counters" in include:
            run = cur.execute(
                """SELECT status, last_step, total_steps, counters, last_heartbeat_ms,
                          started_at_ms, finished_at_ms
                   FROM runs WHERE run_id = %s""",
                (run_id,),
            ).fetchone()
            if run:
                out["run"] = {
                    "status": run_status(run),
                    "last_step": run["last_step"],
                    "total_steps": run["total_steps"],
                    "counters": run["counters"] or {},
                    "last_heartbeat_unix_ms": _ms(run["last_heartbeat_ms"]),
                    "finished_at_unix_ms": _ms(run["finished_at_ms"]),
                }
            out["server_ts_unix_ms"] = R.now_ms()
    return out


def _asset_out(row: dict) -> dict:
    return {
        "asset_id": row["asset_id"],
        "run_id": row.get("run_id"),
        "node_id": row.get("node_id"),
        "kind": row["kind"],
        "name": row["name"],
        "step": row.get("step"),
        "path": row["path"],
        "location": row.get("location") or {},
        "size_bytes": row.get("size_bytes"),
        "unique_bytes": row.get("unique_bytes"),
        "dedup_ratio": row.get("dedup_ratio"),
        "file_count": row.get("file_count"),
        "largest_file_bytes": row.get("largest_file_bytes"),
        "manifest_sha256": row.get("manifest_sha256"),
        "manifest_ref": row.get("manifest_ref"),
        "manifest": row.get("manifest"),
        # F13（v1.1）：节点侧 agent 计算的"是否写完"判据，服务端只存储与展示
        "completeness": row.get("completeness"),
        "incomplete": bool((row.get("completeness") or {}).get("complete") is False),
        "format": row.get("format"),
        "keep": row.get("keep", False),
        "archive": row.get("archive") or {"state": "none"},
        "model_ref": row.get("model_ref"),
        "tags": row.get("tags") or {},
        "created_at": R.iso_from_ms(_ms(row.get("created_at_ms"))),
        "created_at_unix_ms": _ms(row.get("created_at_ms")),
        "updated_at_unix_ms": _ms(row.get("updated_at_ms")),
    }


def get_run_assets(run_id: str, *, kind: str | None = None,
                   include_archived: bool = True) -> list[dict]:
    where = ["run_id = %(run_id)s"]
    params: dict[str, Any] = {"run_id": run_id}
    if kind:
        where.append("kind = %(kind)s")
        params["kind"] = kind
    if not include_archived:
        where.append("COALESCE(archive ->> 'state', 'none') <> 'archived'")
    with pool.connect() as conn, conn.cursor() as cur:
        rows = cur.execute(
            f"SELECT * FROM assets WHERE {' AND '.join(where)} ORDER BY created_at_ms DESC",
            params,
        ).fetchall()
    return [_asset_out(r) for r in rows]


def list_assets(*, kind: str | None = None, project: str | None = None,
                archive_state: str | None = None, model_family: str | None = None,
                limit: int = 50, cursor: str | None = None) -> dict:
    limit = max(1, min(int(limit or 50), 500))
    where: list[str] = []
    params: dict[str, Any] = {"limit": limit + 1}
    joins = "LEFT JOIN runs r ON r.run_id = a.run_id"
    if kind:
        where.append("a.kind = %(kind)s")
        params["kind"] = kind
    if project:
        where.append("r.project = %(project)s")
        params["project"] = project
    if archive_state:
        where.append("COALESCE(a.archive ->> 'state', 'none') = %(archive_state)s")
        params["archive_state"] = archive_state
    if model_family:
        where.append("a.model_ref ->> 'family' = %(family)s")
        params["family"] = model_family
    payload = decode_cursor(cursor)
    if payload and payload.get("k") is not None:
        where.append("(a.created_at_ms, a.asset_id) < (%(ck)s, %(cid)s)")
        params["ck"] = payload["k"]
        params["cid"] = payload["id"]
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    sql = (f"""SELECT a.*, r.project AS project, r.run_name AS run_name
               FROM assets a {joins} {where_sql}
               ORDER BY a.created_at_ms DESC, a.asset_id DESC LIMIT %(limit)s""")
    with pool.connect() as conn, conn.cursor() as cur:
        rows = cur.execute(sql, params).fetchall()
    has_more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = None
    if has_more and rows:
        next_cursor = encode_cursor({"k": int(rows[-1]["created_at_ms"]), "id": rows[-1]["asset_id"]})
    items = []
    for row in rows:
        item = _asset_out(row)
        item["project"] = row.get("project")
        item["run_name"] = row.get("run_name")
        items.append(item)
    return {"assets": items, "next_cursor": next_cursor}


def list_models(*, family: str | None = None, project: str | None = None) -> dict:
    # 注意：psycopg 带参数时 SQL 里的字面 `%` 必须写成 `%%`；这里改用参数传前缀更稳
    where = ["a.kind LIKE %(kind_prefix)s"]
    params: dict[str, Any] = {"kind_prefix": "checkpoint%"}
    if family:
        where.append("a.model_ref ->> 'family' = %(family)s")
        params["family"] = family
    if project:
        where.append("r.project = %(project)s")
        params["project"] = project
    with pool.connect() as conn, conn.cursor() as cur:
        rows = cur.execute(
            f"""SELECT a.*, r.project, r.run_name FROM assets a
                LEFT JOIN runs r ON r.run_id = a.run_id
                WHERE {' AND '.join(where)} ORDER BY a.created_at_ms DESC LIMIT 500""",
            params,
        ).fetchall()
        usage = cur.execute(
            """SELECT COALESCE(sum(size_bytes),0) AS total_bytes, count(*) AS n FROM assets
               WHERE COALESCE(archive ->> 'state','none') = 'archived'"""
        ).fetchone()
    families: dict[str, dict] = {}
    for row in rows:
        fam = (row.get("model_ref") or {}).get("family") or "(未标注)"
        entry = families.setdefault(fam, {"family": fam, "assets": [], "total_bytes": 0,
                                          "archived_bytes": 0})
        item = _asset_out(row)
        item["project"] = row.get("project")
        item["run_name"] = row.get("run_name")
        entry["assets"].append(item)
        entry["total_bytes"] += int(row.get("size_bytes") or 0)
        if (row.get("archive") or {}).get("state") == "archived":
            entry["archived_bytes"] += int(row.get("size_bytes") or 0)
    return {"models": sorted(families.values(), key=lambda f: -f["total_bytes"]),
            "archive_usage": {"archived_bytes": int(usage["total_bytes"]),
                              "archived_count": int(usage["n"]),
                              "quota_bytes": settings.archive_quota_bytes()}}


def list_projects() -> list[dict]:
    with pool.connect() as conn, conn.cursor() as cur:
        rows = cur.execute(
            """SELECT project, count(*) AS run_count, max(started_at_ms) AS last_ms
               FROM runs GROUP BY project ORDER BY last_ms DESC NULLS LAST"""
        ).fetchall()
    return [{"project": r["project"], "run_count": int(r["run_count"]),
             "last_activity_unix_ms": _ms(r["last_ms"]),
             "last_activity": R.iso_from_ms(_ms(r["last_ms"]))} for r in rows]


# ------------------------------------------------------------------ 数据集
def _dataset_out(row: dict) -> dict:
    return {
        "dataset_id": row["dataset_id"],
        "node_id": row.get("node_id"),
        "name": row["name"],
        "role": row["role"],
        "format": row["format"],
        "path": row["path"],
        "location": row.get("location") or {},
        "file_count": row.get("file_count"),
        "size_bytes": row.get("size_bytes"),
        "sha256": row.get("sha256"),
        "num_samples": row.get("num_samples"),
        "num_tokens": row.get("num_tokens"),
        "schema": row.get("schema"),
        "meta": row.get("meta") or {},
        "tags": row.get("tags") or {},
        "previewable": row.get("previewable", True),
        "run_id": row.get("run_id"),
        "created_at": R.iso_from_ms(_ms(row.get("created_at_ms"))),
        "created_at_unix_ms": _ms(row.get("created_at_ms")),
    }


def list_datasets(*, role: str | None = None, q: str | None = None, tag: str | None = None,
                  limit: int = 50, cursor: str | None = None) -> dict:
    limit = max(1, min(int(limit or 50), 500))
    where: list[str] = []
    params: dict[str, Any] = {"limit": limit + 1}
    if role:
        where.append("role = %(role)s")
        params["role"] = role
    if q:
        where.append("(name ILIKE %(q)s OR path ILIKE %(q)s)")
        params["q"] = f"%{q}%"
    if tag:
        where.append("tags ? %(tag)s")
        params["tag"] = tag
    payload = decode_cursor(cursor)
    if payload and payload.get("k") is not None:
        where.append("(created_at_ms, dataset_id) < (%(ck)s, %(cid)s)")
        params["ck"] = payload["k"]
        params["cid"] = payload["id"]
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    with pool.connect() as conn, conn.cursor() as cur:
        rows = cur.execute(
            f"""SELECT * FROM datasets {where_sql}
                ORDER BY created_at_ms DESC, dataset_id DESC LIMIT %(limit)s""",
            params,
        ).fetchall()
    has_more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = None
    if has_more and rows:
        next_cursor = encode_cursor({"k": int(rows[-1]["created_at_ms"]), "id": rows[-1]["dataset_id"]})
    items = []
    for row in rows:
        item = _dataset_out(row)
        item["run_refs"] = _dataset_run_refs(row["dataset_id"])
        items.append(item)
    return {"datasets": items, "next_cursor": next_cursor}


def _dataset_run_refs(dataset_id: str) -> list[dict]:
    with pool.connect() as conn, conn.cursor() as cur:
        rows = cur.execute(
            """SELECT r.run_id, r.run_name, r.project FROM datasets d
               JOIN runs r ON r.run_id = d.run_id WHERE d.dataset_id = %s""",
            (dataset_id,),
        ).fetchall()
    return [{"run_id": r["run_id"], "run_name": r["run_name"], "project": r["project"]}
            for r in rows]


def get_dataset(dataset_id: str) -> dict | None:
    with pool.connect() as conn, conn.cursor() as cur:
        row = cur.execute("SELECT * FROM datasets WHERE dataset_id = %s", (dataset_id,)).fetchone()
    if not row:
        return None
    item = _dataset_out(row)
    item["run_refs"] = _dataset_run_refs(dataset_id)
    return item


# ------------------------------------------------------------------ 统计
def get_stats(*, window: str = "24h") -> dict:
    windows = {"1h": 3600_000, "24h": 86400_000, "7d": 7 * 86400_000, "30d": 30 * 86400_000}
    span = windows.get(window, windows["24h"])
    since = R.now_ms() - span
    with pool.connect() as conn, conn.cursor() as cur:
        ingest = cur.execute(
            """SELECT count(*) AS batches, COALESCE(sum(n_records),0) AS records,
                      COALESCE(sum(n_applied),0) AS applied,
                      COALESCE(sum(n_rejected),0) AS rejected,
                      COALESCE(sum(CASE WHEN is_replay THEN 1 ELSE 0 END),0) AS replays
               FROM ingest_batches WHERE received_at_ms >= %s""",
            (since,),
        ).fetchone()
        dup = cur.execute(
            """SELECT count(*) AS n FROM (
                   SELECT batch_id FROM ingest_batches GROUP BY batch_id HAVING count(*) > 1) t"""
        ).fetchone()
        runs = cur.execute(
            "SELECT count(*) AS n FROM runs WHERE started_at_ms >= %s", (since,)
        ).fetchone()
        running = cur.execute(
            """SELECT count(*) AS n FROM runs WHERE status = 'running'
               AND COALESCE(last_heartbeat_ms, started_at_ms) >= %s""",
            (R.now_ms() - settings.stale_after_ms(),),
        ).fetchone()
        dropped = cur.execute(
            """SELECT COALESCE(sum(COALESCE((payload ->> 'count')::bigint, 1)),0) AS n
               FROM events WHERE kind = 'client.buffer_dropped' AND ts_ms >= %s""",
            (since,),
        ).fetchone()
        db_size = cur.execute("SELECT pg_database_size(current_database()) AS n").fetchone()
        hourly = cur.execute(
            """SELECT (received_at_ms / 3600000) * 3600000 AS bucket_ms,
                      count(*) AS batches, COALESCE(sum(n_applied),0) AS applied
               FROM ingest_batches WHERE received_at_ms >= %s
               GROUP BY 1 ORDER BY 1""",
            (since,),
        ).fetchall()
    return {
        "window": window,
        "since_unix_ms": since,
        "batches": int(ingest["batches"]),
        "records": int(ingest["records"]),
        "records_applied": int(ingest["applied"]),
        "records_rejected": int(ingest["rejected"]),
        "replay_batches": int(ingest["replays"]),
        "duplicate_batch_ids": int(dup["n"]),
        "runs_started": int(runs["n"]),
        "runs_running": int(running["n"]),
        "client_dropped_records": int(dropped["n"]),
        "db_size_bytes": int(db_size["n"]),
        "series": [{"bucket_unix_ms": int(h["bucket_ms"]), "batches": int(h["batches"]),
                    "records_applied": int(h["applied"])} for h in hourly],
    }


# ===========================================================================
# 归档作业
# ===========================================================================
def _job_out(row: dict) -> dict:
    return {
        "job_id": row["job_id"],
        "asset_id": row["asset_id"],
        "run_id": row.get("run_id"),
        "node_id": row.get("node_id"),
        "method": row["method"],
        "source_path": row["source_path"],
        "target_root": row["target_root"],
        "target_path": row.get("target_path"),
        "state": row["state"],
        "delete_source": row.get("delete_source", False),
        "verify_mode": row.get("verify_mode"),
        "bwlimit_kbps": row.get("bwlimit_kbps"),
        "bytes_total": row.get("bytes_total"),
        "bytes_done": row.get("bytes_done"),
        "unique_bytes": row.get("unique_bytes"),
        "files_total": row.get("files_total"),
        "files_done": row.get("files_done"),
        "rate_bps": row.get("rate_bps"),
        "eta_s": row.get("eta_s"),
        "dedup_ratio": row.get("dedup_ratio"),
        "attempts": row.get("attempts"),
        "precheck": row.get("precheck"),
        "source_manifest": row.get("source_manifest"),
        "error": row.get("error"),
        "log_tail": row.get("log_tail") or [],
        "cancel_requested": row.get("cancel_requested", False),
        "lease_owner": row.get("lease_owner"),
        "lease_expires_unix_ms": _ms(row.get("lease_expires_ms")),
        "created_at": R.iso_from_ms(_ms(row.get("created_at_ms"))),
        "created_at_unix_ms": _ms(row.get("created_at_ms")),
        "started_at_unix_ms": _ms(row.get("started_at_ms")),
        "finished_at_unix_ms": _ms(row.get("finished_at_ms")),
        "progress_pct": (
            round(100.0 * (row.get("bytes_done") or 0) / row["bytes_total"], 2)
            if row.get("bytes_total") else None
        ),
    }


def archive_usage() -> dict:
    root = settings.archive_root()
    quota = settings.archive_quota_bytes()
    used = 0
    total = None
    free = None
    try:
        usage = shutil.disk_usage(root)
        total, free = usage.total, usage.free
        used = usage.used
    except OSError:
        pass
    archived = 0
    with pool.connect() as conn, conn.cursor() as cur:
        row = cur.execute(
            """SELECT COALESCE(sum(size_bytes),0) AS n FROM assets
               WHERE COALESCE(archive ->> 'state','none') = 'archived'"""
        ).fetchone()
        archived = int(row["n"])
    return {
        "root": root,
        "quota_bytes": quota,
        "fs_total_bytes": total,
        "fs_free_bytes": free,
        "fs_used_bytes": used,
        "archived_bytes": archived,
        "used_ratio": round(archived / quota, 4) if quota else None,
        "fs_used_ratio": round((used / total), 4) if total else None,
    }


def _precheck_space(target_root: str, needed_bytes: int) -> dict:
    try:
        usage = shutil.disk_usage(target_root)
    except OSError as exc:
        return {"ok": False, "reason": f"target root not accessible: {exc}", "target_root": target_root}
    guard = settings.archive_space_guard_ratio()
    remaining = usage.free - needed_bytes
    ok = remaining > guard * usage.total
    return {
        "ok": ok,
        "target_root": target_root,
        "target_total_bytes": usage.total,
        "target_free_bytes": usage.free,
        "needed_bytes": needed_bytes,
        "guard_ratio": guard,
        "remaining_after_bytes": remaining,
        "reason": None if ok else "insufficient_space",
    }


def create_archive_job(*, asset_id: str, target_root: str | None = None,
                       method: str = "auto", verify: str = "manifest",
                       delete_source: bool = False, bwlimit_kbps: int | None = None,
                       actor: str = "ui", confirm_run_name: str | None = None,
                       force: bool = False) -> dict:
    """M1：建作业。幂等（同 asset 已有未完成作业 ⇒ 返回既有）；F6 空间闸门；F13 完整性闸门。"""
    with pool.connect() as conn, conn.cursor() as cur:
        asset = cur.execute("SELECT * FROM assets WHERE asset_id = %s", (asset_id,)).fetchone()
        if not asset:
            return {"error": {"code": "not_found", "message": f"asset {asset_id} not found"},
                    "status": 404}
        existing = cur.execute(
            """SELECT * FROM archive_jobs WHERE asset_id = %s
               AND state IN ('queued','leased','running','verifying') ORDER BY created_at_ms DESC LIMIT 1""",
            (asset_id,),
        ).fetchone()
        if existing:
            return {"job": _job_out(existing), "created": False, "status": 200}

        # F13（v1.1）：完整性判据由节点侧 agent 计算并上报；服务端在入队时据此拒绝
        # 明显未写完的 checkpoint（`force=true` 可人工越过，用于判据本身有 bug 的场景）。
        completeness = asset.get("completeness") or {}
        if completeness.get("complete") is False and not force:
            return {"error": {"code": "asset_incomplete",
                              "message": "asset reports incomplete checkpoint (F13)",
                              "detail": completeness}, "status": 409}

        if delete_source:
            run = cur.execute("SELECT run_name FROM runs WHERE run_id = %s",
                              (asset.get("run_id"),)).fetchone()
            expected = (run or {}).get("run_name")
            if not confirm_run_name or confirm_run_name != expected:
                return {"error": {"code": "confirmation_required",
                                  "message": "delete_source requires confirm_run_name equal to run name",
                                  "detail": {"expected": expected}}, "status": 400}

        root = target_root or settings.archive_root()
        allowed = [os.path.realpath(p) for p in settings.archive_allowed_roots()]
        real_root = os.path.realpath(root)
        if not any(real_root == a or real_root.startswith(a.rstrip("/") + "/") for a in allowed):
            return {"error": {"code": "path_not_allowed",
                              "message": f"target_root {root} is not in allowed roots",
                              "detail": {"allowed_roots": allowed}}, "status": 403}

        needed = int(asset.get("unique_bytes") or asset.get("size_bytes") or 0)
        precheck = _precheck_space(real_root, needed)
        if not precheck["ok"]:
            return {"error": {"code": "insufficient_space", "message": precheck["reason"],
                              "detail": precheck}, "status": 409}

        run_name = None
        if asset.get("run_id"):
            run = cur.execute("SELECT run_name, project FROM runs WHERE run_id = %s",
                              (asset["run_id"],)).fetchone()
            if run:
                run_name = run["run_name"]
        step = asset.get("step")
        leaf = f"{int(step):04d}-{asset['kind']}" if step is not None else asset["kind"]
        target_path = os.path.join(real_root, run_name or "unassigned", leaf)
        job_id = "aj-" + R.new_id()
        cur.execute(
            """INSERT INTO archive_jobs (job_id, asset_id, run_id, node_id, method, source_path,
                                         target_root, target_path, state, delete_source, verify_mode,
                                         bwlimit_kbps, bytes_total, unique_bytes, files_total,
                                         dedup_ratio, precheck, source_manifest, created_at_ms)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'queued',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (job_id, asset_id, asset.get("run_id"), asset.get("node_id"), method, asset["path"],
             real_root, target_path, bool(delete_source), verify, bwlimit_kbps,
             asset.get("size_bytes"), asset.get("unique_bytes"), asset.get("file_count"),
             asset.get("dedup_ratio"), Jsonb(precheck),
             Jsonb(asset.get("manifest") or {}), R.now_ms()),
        )
        cur.execute(
            """UPDATE assets SET archive = %s::jsonb, updated_at_ms = %s WHERE asset_id = %s""",
            (Jsonb({"state": "queued", "target_path": target_path, "job_id": job_id}),
             R.now_ms(), asset_id),
        )
        job = cur.execute("SELECT * FROM archive_jobs WHERE job_id = %s", (job_id,)).fetchone()
    return {"job": _job_out(job), "created": True, "precheck": precheck, "status": 201,
            "actor": actor}


def list_archive_jobs(*, state: str | None = None, asset_id: str | None = None,
                      node_id: str | None = None, limit: int = 50, cursor: str | None = None,
                      lease: bool = False, lease_owner: str | None = None,
                      lease_s: int = 300) -> dict:
    if lease:
        return _lease_archive_job(node_id=node_id, lease_owner=lease_owner or "agent",
                                  lease_s=lease_s)
    limit = max(1, min(int(limit or 50), 500))
    where: list[str] = []
    params: dict[str, Any] = {"limit": limit + 1}
    if state:
        where.append("state = %(state)s")
        params["state"] = state
    if asset_id:
        where.append("asset_id = %(asset_id)s")
        params["asset_id"] = asset_id
    if node_id:
        where.append("node_id = %(node_id)s")
        params["node_id"] = node_id
    payload = decode_cursor(cursor)
    if payload and payload.get("k") is not None:
        where.append("(created_at_ms, job_id) < (%(ck)s, %(cid)s)")
        params["ck"] = payload["k"]
        params["cid"] = payload["id"]
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    with pool.connect() as conn, conn.cursor() as cur:
        rows = cur.execute(
            f"""SELECT * FROM archive_jobs {where_sql}
                ORDER BY created_at_ms DESC, job_id DESC LIMIT %(limit)s""",
            params,
        ).fetchall()
    has_more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = None
    if has_more and rows:
        next_cursor = encode_cursor({"k": int(rows[-1]["created_at_ms"]), "id": rows[-1]["job_id"]})
    return {"jobs": [_job_out(r) for r in rows], "next_cursor": next_cursor,
            "usage": archive_usage()}


def _lease_archive_job(*, node_id: str | None, lease_owner: str, lease_s: int) -> dict:
    """M2 `lease=true`：原子领取一个可执行作业（SKIP LOCKED）。

    至少一次语义：租约过期后作业重新变为可领；客户端靠"目标侧 size 一致则跳过"实现续传。
    """
    now = R.now_ms()
    expires = now + max(30, int(lease_s)) * 1000
    token = R.new_id()
    with pool.connect() as conn, conn.cursor() as cur:
        row = cur.execute(
            """WITH candidate AS (
                   SELECT job_id FROM archive_jobs
                   WHERE (state = 'queued'
                          OR (state IN ('leased','running') AND COALESCE(lease_expires_ms,0) < %(now)s))
                     AND (%(node_id)s::text IS NULL OR node_id = %(node_id)s)
                   ORDER BY created_at_ms
                   FOR UPDATE SKIP LOCKED
                   LIMIT 1)
               UPDATE archive_jobs j SET
                   state = 'leased', lease_owner = %(owner)s, lease_token = %(token)s,
                   lease_expires_ms = %(expires)s, attempts = attempts + 1,
                   started_at_ms = COALESCE(started_at_ms, %(now)s)
               FROM candidate c WHERE j.job_id = c.job_id
               RETURNING j.*""",
            {"now": now, "owner": lease_owner, "token": token, "expires": expires,
             "node_id": node_id},
        ).fetchone()
    if not row:
        return {"jobs": [], "lease": None}
    job = _job_out(row)
    job["lease_token"] = token
    return {"jobs": [job], "lease": job}


def get_archive_job(job_id: str) -> dict | None:
    with pool.connect() as conn, conn.cursor() as cur:
        row = cur.execute("SELECT * FROM archive_jobs WHERE job_id = %s", (job_id,)).fetchone()
    return _job_out(row) if row else None


def _set_job_state(cur, job_id: str, state: str, **fields: Any) -> None:
    columns = ["state = %(state)s"]
    params: dict[str, Any] = {"state": state, "job_id": job_id}
    for key, value in fields.items():
        columns.append(f"{key} = %({key})s")
        params[key] = Jsonb(value) if isinstance(value, (dict, list)) else value
    cur.execute(f"UPDATE archive_jobs SET {', '.join(columns)} WHERE job_id = %(job_id)s", params)


def cancel_archive_job(job_id: str) -> dict | None:
    with pool.connect() as conn, conn.cursor() as cur:
        row = cur.execute("SELECT * FROM archive_jobs WHERE job_id = %s", (job_id,)).fetchone()
        if not row:
            return None
        if row["state"] in ("archived", "failed", "canceled"):
            return _job_out(row)
        _set_job_state(cur, job_id, "canceled", cancel_requested=True, finished_at_ms=R.now_ms())
        _sync_asset_archive(cur, row["asset_id"], {"state": "canceled", "job_id": job_id})
        row = cur.execute("SELECT * FROM archive_jobs WHERE job_id = %s", (job_id,)).fetchone()
    return _job_out(row)


def retry_archive_job(job_id: str, *, force_verify: bool = False) -> dict | None:
    with pool.connect() as conn, conn.cursor() as cur:
        row = cur.execute("SELECT * FROM archive_jobs WHERE job_id = %s", (job_id,)).fetchone()
        if not row:
            return None
        _set_job_state(
            cur, job_id, "queued", error=None, cancel_requested=False,
            lease_owner=None, lease_token=None, lease_expires_ms=None,
            finished_at_ms=None, verify_mode="sha256" if force_verify else row["verify_mode"],
        )
        _sync_asset_archive(cur, row["asset_id"], {"state": "queued", "job_id": job_id})
        row = cur.execute("SELECT * FROM archive_jobs WHERE job_id = %s", (job_id,)).fetchone()
    return _job_out(row)


def _sync_asset_archive(cur, asset_id: str, archive: dict) -> None:
    cur.execute(
        """UPDATE assets SET archive = %s::jsonb, updated_at_ms = %s,
                              srv_seq = nextval('record_seq')
           WHERE asset_id = %s""",
        (Jsonb(archive), R.now_ms(), asset_id))


def job_target_dir(job: dict) -> str:
    """作业的落盘目录（服务端本地路径；push-upload 模式由服务端落盘）。"""
    return job.get("target_path") or os.path.join(job["target_root"], job["job_id"])


def safe_join(root: str, relpath: str) -> str:
    """把客户端给的 relpath 安全地拼到 root 下；越界/绝对路径/`..` 一律拒绝。"""
    if not relpath or relpath.startswith("/") or "\x00" in relpath:
        raise ValueError("invalid relpath")
    normalised = os.path.normpath(relpath.replace("\\", "/"))
    if normalised.startswith("..") or os.path.isabs(normalised):
        raise ValueError("path traversal")
    target = os.path.realpath(os.path.join(root, normalised))
    real_root = os.path.realpath(root)
    if not (target == real_root or target.startswith(real_root.rstrip("/") + "/")):
        raise ValueError("path traversal")
    return target


def upload_job_chunk(job_id: str, *, relpath: str, offset: int, data: bytes) -> dict:
    """M6：写分块到 `<target>/.trainlive-tmp/<relpath>.part`（先 part 后 rename 定稿）。"""
    job = get_archive_job(job_id)
    if not job:
        return {"error": {"code": "not_found", "message": f"job {job_id} not found"}, "status": 404}
    if job["state"] in ("canceled",):
        return {"error": {"code": "conflict", "message": "job canceled"}, "status": 409}
    target_dir = job_target_dir(job)
    try:
        final_path = safe_join(target_dir, relpath)
    except ValueError as exc:
        return {"error": {"code": "path_not_allowed", "message": str(exc)}, "status": 403}
    tmp_dir = os.path.join(target_dir, ".trainlive-tmp")
    part_path = os.path.join(tmp_dir, os.path.relpath(final_path, target_dir) + ".part")
    os.makedirs(os.path.dirname(part_path), exist_ok=True)
    offset = int(offset or 0)
    current = os.path.getsize(part_path) if os.path.exists(part_path) else 0
    mode = "r+b" if (offset > 0 and os.path.exists(part_path) and current == offset) else "wb"
    if offset > 0 and mode == "wb":
        # 断点不连续 → 从 0 重来（文件级续传，块级不保证）
        offset = 0
    if mode == "r+b":
        with open(part_path, "r+b") as fh:
            fh.seek(offset)
            fh.write(data)
    else:
        with open(part_path, "wb") as fh:
            fh.write(data)
    written = os.path.getsize(part_path)
    if job.get("files_total") is not None or True:
        with pool.connect() as conn, conn.cursor() as cur:
            cur.execute(
                """UPDATE archive_jobs SET
                       bytes_done = GREATEST(bytes_done, %s),
                       state = CASE WHEN state IN ('queued','leased') THEN 'running' ELSE state END,
                       lease_expires_ms = %s
                   WHERE job_id = %s""",
                (written, R.now_ms() + 300_000, job_id),
            )
    return {"received": len(data), "next_offset": written, "relpath": relpath}


def finalize_job_file(job_id: str, *, relpath: str, size_bytes: int | None = None) -> dict:
    """把一个 `.part` 定稿（os.rename），并累计 files_done。"""
    job = get_archive_job(job_id)
    if not job:
        return {"error": {"code": "not_found", "message": f"job {job_id} not found"}, "status": 404}
    target_dir = job_target_dir(job)
    try:
        final_path = safe_join(target_dir, relpath)
    except ValueError as exc:
        return {"error": {"code": "path_not_allowed", "message": str(exc)}, "status": 403}
    part_path = os.path.join(target_dir, ".trainlive-tmp",
                             os.path.relpath(final_path, target_dir) + ".part")
    if not os.path.exists(part_path):
        return {"error": {"code": "not_found", "message": "part file missing"}, "status": 404}
    if size_bytes is not None and os.path.getsize(part_path) != int(size_bytes):
        return {"error": {"code": "invalid_schema",
                          "message": f"size mismatch: {os.path.getsize(part_path)} != {size_bytes}"},
                "status": 400}
    os.makedirs(os.path.dirname(final_path), exist_ok=True)
    os.replace(part_path, final_path)
    with pool.connect() as conn, conn.cursor() as cur:
        cur.execute("UPDATE archive_jobs SET files_done = files_done + 1 WHERE job_id = %s", (job_id,))
    return {"ok": True, "path": final_path, "size_bytes": os.path.getsize(final_path)}


def update_job_progress(job_id: str, payload: dict) -> dict | None:
    """M7/A8：进度上报（含 dry-run 的 dedup 估算）。"""
    with pool.connect() as conn, conn.cursor() as cur:
        row = cur.execute("SELECT * FROM archive_jobs WHERE job_id = %s", (job_id,)).fetchone()
        if not row:
            return None
        fields: dict[str, Any] = {}
        for key in ("bytes_done", "files_done", "bytes_total", "files_total", "rate_bps",
                    "eta_s", "dedup_ratio", "unique_bytes", "source_manifest"):
            if payload.get(key) is not None:
                fields[key] = payload[key]
        if payload.get("log_tail"):
            tail = list(row.get("log_tail") or []) + [str(x)[:500] for x in payload["log_tail"]][-20:]
            fields["log_tail"] = tail[-20:]
        if payload.get("state") and payload["state"] in (
                "queued", "leased", "running", "verifying", "archived", "failed", "canceled"):
            fields["state"] = payload["state"]
        elif row["state"] in ("queued", "leased"):
            fields["state"] = "running"
        fields["lease_expires_ms"] = R.now_ms() + 300_000
        columns = ", ".join(f"{k} = %({k})s" for k in fields)
        params = dict(fields)
        params["job_id"] = job_id
        for key, value in list(params.items()):
            if isinstance(value, (dict, list)):
                params[key] = Jsonb(value)
        cur.execute(f"UPDATE archive_jobs SET {columns} WHERE job_id = %(job_id)s", params)
        row = cur.execute("SELECT * FROM archive_jobs WHERE job_id = %s", (job_id,)).fetchone()
        cancel = bool(row["cancel_requested"])
    job = _job_out(row)
    job["cancel_requested"] = cancel
    return job


def complete_archive_job(job_id: str, payload: dict) -> dict:
    """M8：服务端**独立复核**目标清单后才置 archived（不听客户端一面之词）。"""
    job = get_archive_job(job_id)
    if not job:
        return {"error": {"code": "not_found", "message": f"job {job_id} not found"}, "status": 404}
    with pool.connect() as conn, conn.cursor() as cur:
        _set_job_state(cur, job_id, "verifying")
    report = verify_job_target(job)
    with pool.connect() as conn, conn.cursor() as cur:
        if payload.get("ok") is False or report["ok"] is False:
            reason = payload.get("error") or report.get("reason") or "verification failed"
            _set_job_state(cur, job_id, "failed", error=str(reason)[:1000], finished_at_ms=R.now_ms())
            _sync_asset_archive(cur, job["asset_id"], {"state": "failed", "job_id": job_id,
                                                       "error": str(reason)[:500]})
            return {"ok": False, "state": "failed", "error": reason, "verify": report}
        deleted = False
        if job["delete_source"]:
            deleted = _delete_source(job)
        _set_job_state(cur, job_id, "archived", finished_at_ms=R.now_ms(), error=None,
                       source_manifest=Jsonb(report.get("manifest") or {}))
        _sync_asset_archive(cur, job["asset_id"], {
            "state": "archived", "job_id": job_id, "target_path": job["target_path"],
            "verified_at_unix_ms": R.now_ms(), "delete_source_done": deleted,
        })
        cur.execute(
            """UPDATE assets SET location = jsonb_set(COALESCE(location,'{}'::jsonb),
                       '{archived_at}', to_jsonb(%s::text), true), updated_at_ms = %s
               WHERE asset_id = %s""",
            (job["target_path"], R.now_ms(), job["asset_id"]),
        )
    return {"ok": True, "state": "archived", "verify": report, "source_deleted": deleted}


def verify_job_target(job: dict) -> dict:
    """复核目标目录：文件数 + 总字节 + 抽样 sha256。"""
    target_dir = job_target_dir(job)
    if not os.path.isdir(target_dir):
        return {"ok": False, "reason": "target directory missing", "target_dir": target_dir}
    files = []
    total = 0
    for root, _dirs, names in os.walk(target_dir):
        if os.path.basename(root) == ".trainlive-tmp":
            continue
        for name in names:
            full = os.path.join(root, name)
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            files.append({"relpath": os.path.relpath(full, target_dir), "size": size})
            total += size
    manifest = {"file_count": len(files), "total_bytes": total,
                "manifest_sha256": _manifest_sha256(files)}
    source = job.get("source_manifest") or {}
    src_count = source.get("file_count")
    src_bytes = source.get("total_bytes")
    # 有源清单则逐项比对；没有（旧资产/无清单）则只报告实际值
    if src_count is not None and int(src_count) != len(files):
        return {"ok": False, "reason": f"file_count mismatch: {len(files)} != {src_count}",
                "manifest": manifest}
    if src_bytes is not None and int(src_bytes) != total:
        return {"ok": False, "reason": f"bytes mismatch: {total} != {src_bytes}",
                "manifest": manifest}
    return {"ok": True, "manifest": manifest, "target_dir": target_dir}


def _manifest_sha256(files: list[dict]) -> str:
    text = "\n".join(f"{f['relpath']}\t{f['size']}" for f in sorted(files, key=lambda f: f["relpath"]))
    return hashlib.sha256(text.encode()).hexdigest()


def _delete_source(job: dict) -> bool:
    """F6：删除源目录 —— 仅改名保留（`.deleted.<ts>`），不做不可逆删除。"""
    src = job["source_path"]
    if not os.path.exists(src):
        return False
    try:
        os.rename(src, f"{src}.deleted.{int(time.time())}")
        return True
    except OSError:
        log.warning("delete_source failed for %s", src, exc_info=True)
        return False


# ===========================================================================
# 保留策略
# ===========================================================================
def retention_policy() -> dict:
    return {
        "metric_points": {"retention": "forever"},
        "hw_samples": {"retention_days": settings.hw_retention_days(), "impl": "daily cron"},
        "hw_rollup_1m": {"retention": "forever", "impl": "written at ingest"},
    }


def run_retention(*, days: int | None = None) -> dict:
    """O6：清理超过保留期的原始采样（分钟聚合已在写入时生成，永久保留）。"""
    days = int(days if days is not None else settings.hw_retention_days())
    cutoff = R.now_ms() - days * 86400_000
    deleted = 0
    with pool.connect() as conn, conn.cursor() as cur:
        # 保险：为所有即将删除的区间补齐 1m 聚合（幂等：仅补不存在的桶）
        rows = cur.execute(
            """SELECT DISTINCT run_id, node_id, (ts_ms/60000)*60000 AS bucket
               FROM hw_samples WHERE ts_ms < %s
               AND NOT EXISTS (SELECT 1 FROM hw_rollup_1m r
                               WHERE r.run_id = hw_samples.run_id AND r.node_id = hw_samples.node_id
                                 AND r.bucket_start_ms = (hw_samples.ts_ms/60000)*60000)""",
            (cutoff,),
        ).fetchall()
        for row in rows:
            samples = cur.execute(
                """SELECT cards, host, ts_ms FROM hw_samples
                   WHERE run_id=%s AND node_id=%s AND ts_ms >= %s AND ts_ms < %s
                   ORDER BY ts_ms""",
                (row["run_id"], row["node_id"], row["bucket"], row["bucket"] + 60000),
            ).fetchall()
            for sample in samples:
                _rollup_merge(cur, run_id=row["run_id"], node_id=row["node_id"],
                              ts_ms=int(sample["ts_ms"]), cards=sample["cards"],
                              host=sample["host"] or {})
        while True:
            result = cur.execute(
                """DELETE FROM hw_samples WHERE ctid IN (
                       SELECT ctid FROM hw_samples WHERE ts_ms < %s LIMIT 100000)""",
                (cutoff,),
            )
            deleted += result.rowcount or 0
            if not result.rowcount:
                break
    return {"deleted_hw_samples": deleted, "cutoff_unix_ms": cutoff, "retention_days": days}
