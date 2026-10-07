"""记录与信封构造（docs/02 §2.1–§2.8，schema_version = 1.0）。

纯函数，无 IO、无全局状态：便于单测与「字段名/单位」的机械校验。
"""

from __future__ import annotations

import platform
import sys
from typing import Any, Mapping, Optional, Sequence

from .util import new_id, safe_float, ts_triplet, truncate

SCHEMA_VERSION = "1.0"
CLIENT_NAME = "trainlive"


# ---------------------------------------------------------------------------
# 信封
# ---------------------------------------------------------------------------

def envelope(
    *,
    session_id: str,
    node_id: str,
    stream: str,
    records: Sequence[dict],
    seq_lo: int,
    seq_hi: int,
    clock: Optional[Mapping] = None,
    role: str = "sidecar",
    local_rank: Optional[int] = None,
    hostname: Optional[str] = None,
    is_replay: bool = False,
    batch_id: Optional[str] = None,
    sent_at_ms: Optional[int] = None,
    client_version: str = "0.1.0",
) -> dict:
    ts, ms, mono = ts_triplet(sent_at_ms)
    ck = dict(clock or {})
    return {
        "schema_version": SCHEMA_VERSION,
        "batch_id": batch_id or new_id(),
        "session_id": session_id,
        "client": {
            "name": CLIENT_NAME,
            "version": client_version,
            "python": "%d.%d.%d" % sys.version_info[:3],
            "pid": _pid(),
            "hostname": hostname,
            "node_id": node_id,
            "role": role,
            "local_rank": local_rank,
        },
        "sent_at": ts,
        "sent_at_unix_ms": ms,
        "mono_ns": mono,
        "clock": {
            "offset_ms": ck.get("offset_ms"),
            "rtt_ms": ck.get("rtt_ms"),
            "synced_at_unix_ms": ck.get("synced_at_unix_ms"),
            "skew_warn": bool(ck.get("skew_warn", False)),
        },
        "stream": stream,
        "seq_lo": int(seq_lo),
        "seq_hi": int(seq_hi),
        "is_replay": bool(is_replay),
        "records": list(records),
    }


def _pid() -> Optional[int]:
    try:
        import os
        return os.getpid()
    except Exception:
        return None


def _with_ts(rec: dict) -> dict:
    ts, ms, mono = ts_triplet()
    rec["record_id"] = rec.get("record_id") or new_id()
    rec["ts"] = ts
    rec["ts_unix_ms"] = ms
    rec["mono_ns"] = mono
    return rec


# ---------------------------------------------------------------------------
# run.register / heartbeat / finish
# ---------------------------------------------------------------------------

def run_register(
    *,
    seq: int,
    client_run_id: str,
    run_name: str,
    project: str,
    node_id: str,
    identity: Mapping,
    launcher: Optional[Mapping] = None,
    framework: Optional[Mapping] = None,
    config: Optional[Mapping] = None,
    expected: Optional[Mapping] = None,
    tags: Optional[Mapping] = None,
    status: str = "running",
    started_at_ms: Optional[int] = None,
    world_size: Optional[int] = None,
) -> dict:
    ts, ms, mono = ts_triplet()
    started_at, started_ms, _ = ts_triplet(started_at_ms)
    rec = {
        "type": "run.register",
        "record_id": new_id(),
        "seq": int(seq),
        "ts": ts,
        "ts_unix_ms": ms,
        "mono_ns": mono,
        "client_run_id": client_run_id,
        "run_name": run_name,
        "project": project,
        "status": status,
        "started_at": started_at,
        "started_at_unix_ms": started_ms,
        "nodes": [{
            "node_id": node_id,
            "role": "trainer",
            "hostname": identity.get("hostname"),
            "ip": identity.get("pod_ip"),
            "world_size": world_size,
            "rank_offset": 0,
        }],
        "launcher": dict(launcher or {}),
        "framework": dict(framework or {}),
        "config": dict(config or {}),
        "expected": dict(expected or {}),
        "tags": dict(tags or {}),
        "extra": {},
    }
    # 佐证字段（F1）：dmi_serial/boot_id 直接放在 extra.identity，服务端可做冲突告警
    rec["extra"]["identity"] = dict(identity or {})
    return rec


def run_heartbeat(
    *,
    seq: int,
    status: str,
    last_step: Optional[int],
    total_steps: Optional[int],
    consumed_samples: Optional[int],
    counters: Mapping,
    client_state: Mapping,
) -> dict:
    rec = {
        "type": "run.heartbeat",
        "seq": int(seq),
        "status": status,
        "last_step": last_step,
        "total_steps": total_steps,
        "progress": {
            "last_step": last_step,
            "total_steps": total_steps,
            "consumed_samples": consumed_samples,
        },
        "counters": dict(counters),
        "client_state": dict(client_state),
    }
    return _with_ts(rec)


def run_finish(
    *,
    seq: int,
    status: str,
    exit_code: Optional[int],
    started_at_ms: Optional[int],
    last_step: Optional[int],
    total_steps: Optional[int],
    best_metric: Optional[Mapping],
    summary: Optional[Mapping],
    counters: Mapping,
    finished_at_ms: Optional[int] = None,
) -> dict:
    ts, ms, mono = ts_triplet(finished_at_ms)
    dur = None
    if started_at_ms:
        dur = round(max(0.0, (ms - int(started_at_ms)) / 1000.0), 3)
    rec = {
        "type": "run.finish",
        "seq": int(seq),
        "ts": ts,
        "ts_unix_ms": ms,
        "mono_ns": mono,
        "status": status,
        "exit_code": exit_code,
        "finished_at": ts,
        "finished_at_unix_ms": ms,
        "duration_s": dur,
        "final": {
            "last_step": last_step,
            "total_steps": total_steps,
            "best_metric": dict(best_metric) if best_metric else None,
        },
        "summary": dict(summary or {}),
        "counters": dict(counters),
    }
    # ⚠️ 必须补 record_id：服务端基类要求每条记录都有合法 uuid4。
    # 这里**不能**用 _with_ts()，它会重新取时间戳、丢掉 finished_at_ms 的精度。
    rec["record_id"] = rec.get("record_id") or new_id()
    return rec


# ---------------------------------------------------------------------------
# metrics / event
# ---------------------------------------------------------------------------

def metrics(*, seq: int, stream: str, step: int, values: Mapping[str, Any],
            ts_ms: Optional[int] = None) -> dict:
    ts, ms, mono = ts_triplet(ts_ms)
    clean: dict = {}
    for k, v in values.items():
        fv = safe_float(v)
        if fv is None:
            # 非有限值（NaN/Inf）绝不入库：转成事件，交给上层（docs/02 §2.4 train.nan_loss）
            continue
        clean[str(k)] = fv
    return {
        "type": "metrics",
        "record_id": new_id(),
        "seq": int(seq),
        "ts": ts,
        "ts_unix_ms": ms,
        "mono_ns": mono,
        "stream": stream,
        "step": int(step),
        "values": clean,
    }


def event(
    *,
    seq: int,
    kind: str,
    severity: str = "info",
    step: Optional[int] = None,
    message: Optional[str] = None,
    payload: Optional[Mapping] = None,
    event_id: Optional[str] = None,
    ts_ms: Optional[int] = None,
) -> dict:
    ts, ms, mono = ts_triplet(ts_ms)
    return {
        "type": "event",
        "record_id": new_id(),
        "seq": int(seq),
        "ts": ts,
        "ts_unix_ms": ms,
        "mono_ns": mono,
        "stream": "events",
        "event_id": event_id or new_id(),
        "kind": kind,
        "severity": severity,
        "step": step,
        "message": truncate(message or "", 2000) or None,
        "payload": dict(payload or {}),
    }


# ---------------------------------------------------------------------------
# hw.sample
# ---------------------------------------------------------------------------

CARD_FIELDS = (
    "card_id", "npu_id", "chip_id", "health", "bus_id",
    "util_pct", "aicore_pct", "aivector_pct", "hbm_bw_pct", "ctrlcpu_pct",
    "hbm_used_mb", "hbm_total_mb", "hbm_used_pct",
    "temp_celsius", "power_watts", "freq_mhz",
)


def hw_sample(
    *,
    seq: int,
    node_id: str,
    sample_seq: int,
    interval_s: float,
    sample_duration_ms: Optional[float],
    partial: bool,
    cards: Sequence[Mapping],
    host: Optional[Mapping] = None,
    ts_ms: Optional[int] = None,
) -> dict:
    ts, ms, mono = ts_triplet(ts_ms)
    return {
        "type": "hw.sample",
        "record_id": new_id(),
        "seq": int(seq),
        "ts": ts,
        "ts_unix_ms": ms,
        "mono_ns": mono,
        "stream": "hw",
        "node_id": node_id,
        "sample_seq": int(sample_seq),
        "interval_s": float(interval_s),
        "sample_duration_ms": sample_duration_ms,
        "partial": bool(partial),
        "cards": [dict(c) for c in cards],
        "host": dict(host or {}),
        "extra": {},
    }


def card(*, card_id: int, npu_id: Optional[int] = None, chip_id: Optional[int] = None,
         health: Optional[str] = None, bus_id: Optional[str] = None,
         util_pct: Any = None, aicore_pct: Any = None, aivector_pct: Any = None,
         hbm_bw_pct: Any = None, ctrlcpu_pct: Any = None,
         hbm_used_mb: Any = None, hbm_total_mb: Any = None,
         temp_celsius: Any = None, power_watts: Any = None,
         freq_mhz: Any = None) -> dict:
    """构造一张卡的采样；**任何取不到的字段给 None，绝不用 0 冒充**。"""
    used = safe_float(hbm_used_mb)
    total = safe_float(hbm_total_mb)
    pct = None
    if used is not None and total:
        pct = round(100.0 * used / total, 2)
    return {
        "card_id": int(card_id),
        "npu_id": int(npu_id) if npu_id is not None else int(card_id),
        "chip_id": chip_id,
        "health": health,
        "bus_id": bus_id,
        "util_pct": safe_float(util_pct),
        "aicore_pct": safe_float(aicore_pct),
        "aivector_pct": safe_float(aivector_pct),
        "hbm_bw_pct": safe_float(hbm_bw_pct),
        "ctrlcpu_pct": safe_float(ctrlcpu_pct),
        "hbm_used_mb": used,
        "hbm_total_mb": total,
        "hbm_used_pct": pct,
        "temp_celsius": safe_float(temp_celsius),
        "power_watts": safe_float(power_watts),
        "freq_mhz": safe_float(freq_mhz),
    }


# ---------------------------------------------------------------------------
# sys.snapshot / asset / dataset
# ---------------------------------------------------------------------------

def sys_snapshot(*, seq: int, node_id: str, host: Mapping, accelerator: Mapping,
                 software: Mapping, nics: Sequence[Mapping] = (),
                 mounts: Sequence[Mapping] = (), topology: Optional[Mapping] = None,
                 collection: Optional[Mapping] = None,
                 snapshot_id: Optional[str] = None) -> dict:
    rec = {
        "type": "sys.snapshot",
        "seq": int(seq),
        "stream": "sys",
        "node_id": node_id,
        "snapshot_id": snapshot_id or new_id(),
        "host": dict(host),
        "accelerator": dict(accelerator),
        "software": dict(software),
        "nics": [dict(n) for n in nics],
        "mounts": [dict(m) for m in mounts],
        "topology": dict(topology or {}),
        "collection": dict(collection or {}),
    }
    return _with_ts(rec)


def asset_register(*, seq: int, asset_id: Optional[str], kind: str, name: str,
                   path: str, location: Mapping, size_bytes: Optional[int],
                   file_count: Optional[int], largest_file_bytes: Optional[int],
                   manifest_sha256: Optional[str], step: Optional[int] = None,
                   format: Optional[str] = None, keep: bool = False,
                   model_ref: Optional[Mapping] = None,
                   tags: Optional[Mapping] = None,
                   created_at_ms: Optional[int] = None,
                   extra: Optional[Mapping] = None) -> dict:
    rec = {
        "type": "asset.register",
        "seq": int(seq),
        "stream": "asset",
        "asset_id": asset_id or new_id(),
        "kind": kind,
        "name": name,
        "step": step,
        "path": path,
        "location": dict(location),
        "size_bytes": size_bytes,
        "file_count": file_count,
        "largest_file_bytes": largest_file_bytes,
        "manifest_sha256": manifest_sha256,
        "manifest_ref": None,
        "format": format,
        "created_at": None,
        "created_at_unix_ms": created_at_ms,
        "keep": bool(keep),
        "model_ref": dict(model_ref) if model_ref else None,
        "archive": {"state": "none", "target_path": None, "job_id": None},
        "tags": dict(tags or {}),
        "extra": dict(extra or {}),
    }
    return _with_ts(rec)


def dataset_register(*, seq: int, dataset_id: Optional[str], name: str, role: str,
                     fmt: str, path: str, location: Mapping,
                     file_count: Optional[int] = None, size_bytes: Optional[int] = None,
                     sha256: Optional[str] = None, num_samples: Optional[int] = None,
                     schema: Optional[Mapping] = None, meta: Optional[Mapping] = None,
                     tags: Optional[Sequence[str]] = None,
                     previewable: bool = True) -> dict:
    return _with_ts({
        "type": "dataset.register",
        "seq": int(seq),
        "stream": "dataset",
        "dataset_id": dataset_id or new_id(),
        "name": name,
        "role": role,
        "format": fmt,
        "path": path,
        "location": dict(location),
        "file_count": file_count,
        "size_bytes": size_bytes,
        "sha256": sha256,
        "num_samples": num_samples,
        "schema": dict(schema) if schema else None,
        "meta": dict(meta or {}),
        "tags": list(tags or []),
        "previewable": bool(previewable),
        "extra": {},
    })


def empty_counters() -> dict:
    """心跳/结束里携带的计数器全集（docs/02 §2.2）。"""
    return {
        "records_sent_total": 0,
        "records_dropped_total": 0,
        "batches_replayed_total": 0,
        "buffer_backlog_batches": 0,
        "buffer_backlog_bytes": 0,
        "parse_miss_total": 0,
        "npu_sample_fail_total": 0,
        "http_fail_total": 0,
        "last_http_ok_unix_ms": None,
    }


def python_version() -> str:
    return platform.python_version()
