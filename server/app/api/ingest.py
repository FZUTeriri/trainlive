"""上报端点 A1–A8（节点 → 服务端）。docs/02 §6.2 / docs/03 §5。"""
from __future__ import annotations

import hashlib
import logging
from typing import Any

from fastapi import APIRouter, Body, Depends, Query, Request, Response
from psycopg.types.json import Jsonb

from .. import agent_enrollment
from ..db import pool, queries as Q
from ..db import settings
from ..models import records as R
from . import instances
from .deps import request_body, require_machine_node, require_node
from .errors import ApiError
from .user_keys import guard_registration, is_user_principal, require_run_owner, save_run_owner

log = logging.getLogger("trainlive.api.ingest")
router = APIRouter(tags=["ingest"])

APPLIED_KEY = {
    "run.register": "run.register",
    "run.heartbeat": "run.heartbeat",
    "run.finish": "run.finish",
    "metrics": "metrics",
    "event": "event",
    "hw.sample": "hw.sample",
    "sys.snapshot": "sys.snapshot",
    "asset.register": "asset.register",
    "dataset.register": "dataset.register",
}


def hints(**overrides: Any) -> dict:
    base = {
        "hw_interval_s": settings.hint_hw_interval_s(),
        "max_batch_records": settings.max_batch_records(),
        "max_batch_bytes": settings.max_batch_bytes(),
        "retry_after_ms": None,
        "schema_version": R.SCHEMA_VERSION,
    }
    base.update(overrides)
    return base


# --------------------------------------------------------------------------- A1
@router.post("/time")
def server_time() -> dict:
    """A1：时钟基准（免鉴权，客户端三次取样取最小 RTT）。"""
    return {
        "ts": R.iso_from_ms(R.now_ms()),
        "ts_unix_ms": R.now_ms(),
        "server_mono_ns": R.now_ms() * 1_000_000,
    }


# --------------------------------------------------------------------------- A2
@router.post("/runs")
def register_run(response: Response, payload: Any = Body(...),
                 node: dict = Depends(require_node)) -> dict:
    """A2：创建/重注册 run（幂等键 `(project, client_run_id)`）。"""
    record = _extract_single(payload, "run.register")
    agent_enrollment.scope_registration(node, record)
    instances.scope_registration(node, record)
    if node.get("auth_kind") == "user_api_key":
        record["nodes"] = [{"node_id": node["node_id"], "role": "trainer"}]
    with pool.connect() as conn, conn.cursor() as cur:
        guard_registration(cur, record, node)
        run_id, created = Q.upsert_run_register(cur, record, node_id=node["node_id"])
        agent_enrollment.save_owner(cur, run_id, node)
        save_run_owner(cur, run_id=run_id, node=node)
        if not is_user_principal(node):
            Q.update_node_snapshot(cur, node_id=node["node_id"])
        # F14：key_params 规范化（客户端已给的键优先；YAML blob 到达后再补齐，见 A7）
        Q.sync_key_params(cur, run_id)
    response.status_code = 201 if created else 200
    return {
        "run_id": run_id,
        "client_run_id": record.get("client_run_id"),
        "project": record.get("project"),
        "run_name": record.get("run_name"),
        "created": created,
        "server_ts_unix_ms": R.now_ms(),
        "hints": hints(),
    }


# --------------------------------------------------------------------------- A3
@router.post("/runs/{run_id}/batches")
def post_batches(run_id: str, response: Response, payload: Any = Body(...),
                 node: dict = Depends(require_node)) -> dict:
    """A3：统一批量入口（幂等；`rejected[]` 部分失败；`hints` 回包）。"""
    return _handle_batch(run_id=run_id, payload=payload, node=node, response=response)


# --------------------------------------------------------------------------- A4
@router.post("/runs/by-client-id/{client_run_id}/batches")
def post_batches_by_client_id(client_run_id: str, response: Response, payload: Any = Body(...),
                              node: dict = Depends(require_machine_node),
                              project: str | None = Query(default=None)) -> dict:
    """A4：离线冷启动路径 —— run 还不存在时自动建 provisional run。"""
    envelope, accepted, rejected = _validate(payload)
    with pool.connect() as conn, conn.cursor() as cur:
        row = cur.execute(
            "SELECT run_id FROM runs WHERE project = %s AND client_run_id = %s",
            (project or "default", client_run_id),
        ).fetchone()
        if row:
            run_id = row["run_id"]
        else:
            stub = {
                "client_run_id": client_run_id,
                "run_name": client_run_id,
                "project": project or "default",
                "started_at_unix_ms": envelope.get("sent_at_unix_ms"),
                "ts_unix_ms": envelope.get("sent_at_unix_ms"),
                "nodes": [{"node_id": node["node_id"], "role": "trainer"}],
            }
            agent_enrollment.scope_registration(node, stub)
            instances.scope_registration(node, stub)
            guard_registration(cur, stub, node)
            run_id, _created = Q.upsert_run_register(
                cur, stub, node_id=node["node_id"], provisional=True,
                project_override=project or "default",
            )
    return _apply_and_respond(run_id=run_id, envelope=envelope, accepted=accepted,
                              rejected=rejected, node=node, response=response)


# --------------------------------------------------------------------------- A5
@router.post("/runs/{run_id}/heartbeat")
def heartbeat(run_id: str, payload: Any = Body(...),
              node: dict = Depends(require_node)) -> dict:
    record = _extract_single(payload, "run.heartbeat")
    envelope = payload if isinstance(payload, dict) and "batch_id" in payload else {}
    clock = (envelope or {}).get("clock") or {}
    ts_ms = R.corrected_ts_ms(record, clock)
    with pool.connect() as conn, conn.cursor() as cur:
        _require_run(cur, run_id, node)
        Q.touch_heartbeat(cur, run_id, record, ts_ms=ts_ms or R.now_ms())
        Q.update_node_snapshot(cur, node_id=node["node_id"])
    return {"ok": True, "server_ts_unix_ms": R.now_ms(), "hints": hints()}


# --------------------------------------------------------------------------- A6
@router.post("/runs/{run_id}/finish")
def finish_run(run_id: str, payload: Any = Body(...),
               node: dict = Depends(require_node)) -> dict:
    record = _extract_single(payload, "run.finish")
    envelope = payload if isinstance(payload, dict) and "batch_id" in payload else {}
    clock = (envelope or {}).get("clock") or {}
    ts_ms = R.corrected_ts_ms(record, clock)
    with pool.connect() as conn, conn.cursor() as cur:
        _require_run(cur, run_id, node)
        Q.finish_run(cur, run_id, record, ts_ms=ts_ms or R.now_ms())
    return {"ok": True, "run_id": run_id, "status": record["status"],
            "server_ts_unix_ms": R.now_ms(), "hints": hints()}


# --------------------------------------------------------------------------- A7
@router.post("/runs/{run_id}/blobs")
def upload_blob(run_id: str, response: Response,
                content: bytes = Depends(request_body),
                name: str | None = Query(default=None), kind: str | None = Query(default=None),
                node: dict = Depends(require_machine_node)) -> dict:
    """A7：小文本 blob（配置/脚本/日志/manifest），≤ `max_blob_bytes`。

    请求体为**裸字节**（`Content-Type` 任意，建议 `application/gzip` 或 `text/plain`）；
    端点通过 async 依赖拿到原始体，因此不需要自定义头。
    """
    if len(content) > settings.max_blob_bytes():
        raise ApiError("payload_too_large",
                       f"blob exceeds {settings.max_blob_bytes()} bytes", status=413)
    with pool.connect() as conn, conn.cursor() as cur:
        _require_run(cur, run_id, node)
        blob_id, created = Q.store_blob(cur, run_id=run_id, name=name, kind=kind, content=content)
        if kind == "config.yaml":
            # F14：拿到 YAML 原文后兜底回填 key_params 白名单（UI 依赖 val_interval 等键）
            Q.sync_key_params(cur, run_id)
    response.status_code = 201 if created else 200
    return {"blob_id": blob_id, "sha256": hashlib.sha256(content).hexdigest(),
            "size_bytes": len(content), "duplicate": not created}


# --------------------------------------------------------------------------- A8
@router.post("/nodes/{node_id}/progress")
def node_progress(node_id: str, payload: dict = Body(...),
                  node: dict = Depends(require_machine_node)) -> dict:
    """A8：节点侧归档执行器的进度上报（与 M7 同语义，路径不同）。"""
    from .errors import ApiError
    if node["node_id"] != node_id:
        raise ApiError("forbidden_node", "token does not belong to this node", status=403)
    job_id = payload.get("job_id")
    if not job_id:
        raise ApiError("invalid_schema", "missing job_id", status=400)
    job = Q.update_job_progress(job_id, payload)
    if job is None:
        raise ApiError("not_found", f"job {job_id} not found", status=404)
    return {"ok": True, "cancel_requested": job.get("cancel_requested", False),
            "job": job}


# =========================================================================== 内部
def _validate(payload: Any) -> tuple[dict, list[dict], list[dict]]:
    return R.validate_envelope(payload, max_records=settings.max_batch_records())


def _extract_single(payload: Any, record_type: str) -> dict:
    """接受"单条记录"或"含该记录的信封"两种体（客户端两种都会用到）。"""
    if isinstance(payload, dict) and payload.get("records") is not None:
        _env, accepted, _rej = _validate(payload)
        for record in accepted:
            if record["type"] == record_type:
                return record
        from .errors import ApiError
        raise ApiError("invalid_schema", f"no {record_type} record in batch", status=400)
    if not isinstance(payload, dict) or payload.get("type") != record_type:
        from .errors import ApiError
        raise ApiError("invalid_schema", f"expected a {record_type} record", status=400)
    _env, accepted, _rej = _validate({
        "schema_version": R.SCHEMA_VERSION,
        "batch_id": R.new_id(),
        "session_id": "single",
        "client": {"name": "trainlive", "version": "0", "node_id": "cp0", "role": "sidecar"},
        "sent_at": R.iso_from_ms(R.now_ms()),
        "sent_at_unix_ms": R.now_ms(),
        "stream": "run",
        "seq_lo": 1,
        "seq_hi": 1,
        "records": [payload],
    })
    return accepted[0]


def _require_run(cur, run_id: str, node: dict) -> dict:
    from .errors import ApiError
    row = cur.execute("SELECT * FROM runs WHERE run_id = %s", (run_id,)).fetchone()
    if not row:
        raise ApiError("not_found", f"run {run_id} not found", status=404)
    require_run_owner(cur, run_id=run_id, node=node)
    agent_enrollment.require_owner(cur, run_id, node)
    if is_user_principal(node):
        return row
    nodes = row.get("nodes") or []
    node_ids = {n.get("node_id") for n in nodes if isinstance(n, dict)}
    if node_ids and node["node_id"] not in node_ids:
        raise ApiError("forbidden_node",
                       f"node {node['node_id']} is not part of run {run_id}", status=403)
    return row


def _handle_batch(*, run_id: str, payload: Any, node: dict, response: Response) -> dict:
    envelope, accepted, rejected = _validate(payload)
    return _apply_and_respond(run_id=run_id, envelope=envelope, accepted=accepted,
                              rejected=rejected, node=node, response=response)


def _apply_and_respond(*, run_id: str, envelope: dict, accepted: list[dict],
                       rejected: list[dict], node: dict, response: Response) -> dict:
    agent_enrollment.scope_batch(node, run_id, envelope, accepted)
    instances.scope_batch(node, run_id, envelope, accepted)
    if node.get("auth_kind") == "user_api_key" and any(
        record["type"] not in ("metrics", "run.heartbeat", "run.finish") for record in accepted
    ):
        raise ApiError("forbidden", "API key can only upload training metrics and status", status=403)
    batch_id = envelope["batch_id"]
    clock = envelope.get("clock") or {}
    applied: dict[str, int] = {}
    is_replay = bool(envelope.get("is_replay"))
    with pool.connect() as conn, conn.cursor() as cur:
        _require_run(cur, run_id, node)  # 403/404 前置校验
        for record in accepted:
            if record["type"] == "run.register":
                agent_enrollment.scope_registration(node, record)
                instances.scope_registration(node, record)
                guard_registration(cur, record, node)
        if not Q.begin_batch(
            cur, batch_id=batch_id, run_id=run_id, session_id=envelope["session_id"],
            node_id=node["node_id"], stream=envelope["stream"],
            seq_lo=int(envelope["seq_lo"]), seq_hi=int(envelope["seq_hi"]),
            is_replay=is_replay, received_at_ms=R.now_ms(), clock=clock,
        ):
            existing = Q.existing_batch(cur, batch_id)
            conn.rollback()
            response.status_code = 200
            return {
                "ok": True,
                "duplicate": True,
                "applied": {},
                "rejected": [],
                "server_ts_unix_ms": R.now_ms(),
                "acked_seq_hi": int((existing or {}).get("seq_hi") or envelope["seq_hi"]),
                "hints": hints(),
            }

        metrics_applied = False
        for index, record in enumerate(accepted):
            ts_ms = R.corrected_ts_ms(record, clock)
            rtype = record["type"]
            try:
                n = _apply_one(cur, run_id=run_id, record=record, ts_ms=ts_ms)
            except Exception as exc:  # 单条落库错误 → 进 rejected，不影响整批
                log.warning("record rejected (%s): %s", rtype, exc)
                rejected.append({"index": index, "reason": f"db_error: {exc}"})
                continue
            if n and rtype == "metrics":
                metrics_applied = True
            if n:
                # `applied` 计**记录条数**（不是落库行数）：一条 metrics 记录含多个指标键，
                # 但客户端视角只有"1 条记录被接受"，这样 `applied` 与 `records` 可对账。
                applied[APPLIED_KEY[rtype]] = applied.get(APPLIED_KEY[rtype], 0) + 1

        if metrics_applied:
            # 批级一次（不是每条记录一次）：负载演练实测可把 1000 条 metrics 批
            # 从 ~4.2 s 降到 ~1 s 量级
            Q.refresh_run_metric_summary(cur, run_id)

        gap = Q.touch_session(
            cur, session_id=envelope["session_id"], run_id=run_id, node_id=node["node_id"],
            role=(envelope.get("client") or {}).get("role") or "sidecar",
            stream=envelope["stream"], seq_lo=int(envelope["seq_lo"]),
            seq_hi=int(envelope["seq_hi"]), now_ms=R.now_ms(),
        )
        Q.bump_expected_missing(cur, run_id, envelope["stream"], gap)
        Q.bump_counter(cur, run_id, "batches_total", 1)
        Q.bump_counter(cur, run_id, "records_applied", sum(applied.values()))
        if rejected:
            Q.bump_counter(cur, run_id, "records_rejected", len(rejected))
        if is_replay:
            Q.bump_counter(cur, run_id, "replayed_batches", 1)
        Q.update_node_snapshot(cur, node_id=node["node_id"])
        Q.finish_batch(cur, batch_id=batch_id, n_records=len(envelope["records"]),
                       n_applied=sum(applied.values()), n_rejected=len(rejected))
        acked = int(envelope["seq_hi"])

    response.status_code = 200
    return {
        "ok": True,
        "duplicate": False,
        "applied": applied,
        "rejected": rejected,
        "server_ts_unix_ms": R.now_ms(),
        "acked_seq_hi": acked,
        "hints": hints(),
    }


def _apply_one(cur, *, run_id: str, record: dict, ts_ms: int) -> int:
    rtype = record["type"]
    if rtype == "metrics":
        return Q.apply_metrics(cur, run_id=run_id, rec=record, ts_ms=ts_ms)
    if rtype == "event":
        return Q.apply_event(cur, run_id=run_id, rec=record, ts_ms=ts_ms)
    if rtype == "hw.sample":
        return Q.apply_hw_sample(cur, run_id=run_id, rec=record, ts_ms=ts_ms)
    if rtype == "sys.snapshot":
        n = Q.apply_sys_snapshot(cur, run_id=run_id, rec=record, ts_ms=ts_ms)
        _check_node_identity(cur, run_id=run_id, record=record)
        return n
    if rtype == "asset.register":
        Q.apply_asset(cur, run_id=run_id, rec=record, ts_ms=ts_ms)
        return 1
    if rtype == "dataset.register":
        Q.apply_dataset(cur, rec=record, ts_ms=ts_ms, run_id=run_id)
        return 1
    if rtype == "run.register":
        Q.upsert_run_register(cur, record, node_id=(record.get("nodes") or [{}])[0].get("node_id", "unknown"))
        Q.sync_key_params(cur, run_id)
        return 1
    if rtype == "run.heartbeat":
        Q.touch_heartbeat(cur, run_id, record, ts_ms=ts_ms or R.now_ms())
        return 1
    if rtype == "run.finish":
        Q.finish_run(cur, run_id, record, ts_ms=ts_ms or R.now_ms())
        return 1
    return 0


def _check_node_identity(cur, *, run_id: str, record: dict) -> None:
    """F1：dmi_serial 与 node_id 的冲突告警（写一条 warning 事件，不阻断上报）。"""
    host = record.get("host") or {}
    dmi = host.get("dmi_serial")
    node_id = record["node_id"]
    warnings = Q.node_identity_warnings(cur, node_id=node_id, dmi_serial=dmi)
    for text in warnings:
        Q.apply_event(cur, run_id=run_id, ts_ms=R.now_ms(), rec={
            "event_id": R.new_id(),
            "kind": "node.identity_warning",
            "severity": "warn",
            "step": None,
            "ts_unix_ms": R.now_ms(),
            "seq": 1,
            "message": text,
            "payload": {"node_id": node_id, "dmi_serial": dmi},
        })
