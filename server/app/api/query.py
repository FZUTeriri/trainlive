"""查询端点 Q1–Q15（UI → 服务端，只读；docs/02 §6.3 / docs/03 §5）。

应用侧不做用户鉴权（F12）：nginx `auth_basic` 已拦截，`X-TL-User` 仅用于审计。
"""
from __future__ import annotations

import logging
from typing import Any, Sequence

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import PlainTextResponse

from .. import store
from ..db import queries as Q
from ..models import records as R

log = logging.getLogger("trainlive.api.query")
router = APIRouter(tags=["query"])


def _csv(value: str | None) -> list[str] | None:
    if not value:
        return None
    return [part.strip() for part in value.split(",") if part.strip()]


def _ints(value: str | None) -> list[int] | None:
    items = _csv(value)
    if not items:
        return None
    try:
        return [int(x) for x in items]
    except ValueError:
        return None


# --------------------------------------------------------------------------- Q1
@router.get("/runs")
def list_runs(project: list[str] | None = Query(default=None), status: str | None = None,
              node_id: str | None = None, q: str | None = None,
              started_after: int | None = None, started_before: int | None = None,
              sort: str = "started_at", order: str = "desc", limit: int = 50,
              cursor: str | None = None) -> dict:
    return store.list_runs(project=project, status=status, node_id=node_id, q=q,
                           started_after_ms=started_after, started_before_ms=started_before,
                           sort=sort, order=order, limit=limit, cursor=cursor)


# --------------------------------------------------------------------------- Q2
@router.get("/runs/{run_id}")
def get_run(run_id: str) -> dict:
    run = store.get_run(run_id)
    if not run:
        from .errors import ApiError
        raise ApiError("not_found", f"run {run_id} not found", status=404)
    return run


# --------------------------------------------------------------------------- Q3
@router.get("/runs/{run_id}/metrics")
def get_run_metrics(run_id: str, stream: str | None = Query(default=None),
                    metrics: str | None = None, from_step: int | None = None,
                    to_step: int | None = None, max_points: int = 2000,
                    decimation: str = "minmax", smooth: str = "none",
                    format: str = "json") -> Any:
    streams: Sequence[str] = _csv(stream) or ["train"]
    if "val" not in streams:
        streams = list(streams)
    payload = Q.get_run_metrics(run_id, streams=streams, metrics=_csv(metrics),
                                from_step=from_step, to_step=to_step,
                                max_points=max_points, decimation=decimation)
    if smooth and smooth.startswith("ema:"):
        try:
            alpha = float(smooth.split(":", 1)[1])
        except ValueError:
            alpha = 0.9
        for series in payload["streams"].values():
            for item in series:
                item["points"] = _ema(item["points"], alpha)
    if format == "csv":
        rows = ["stream,metric,step,value,ts_unix_ms"]
        for stream_name, series in payload["streams"].items():
            for item in series:
                for step, value, ts_ms in item["points"]:
                    rows.append(f"{stream_name},{item['metric']},{step},{value},{ts_ms}")
        return PlainTextResponse("\n".join(rows) + "\n", media_type="text/csv")
    return payload


def _ema(points: list[list[float]], alpha: float) -> list[list[float]]:
    out = []
    prev: float | None = None
    for step, value, ts_ms in points:
        prev = float(value) if prev is None else alpha * prev + (1 - alpha) * float(value)
        out.append([step, round(prev, 6), ts_ms])
    return out


# --------------------------------------------------------------------------- Q4
@router.get("/runs/{run_id}/events")
def get_run_events(run_id: str, kind: list[str] | None = Query(default=None),
                   severity: str | None = None, from_ts: int | None = None,
                   to_ts: int | None = None, limit: int = 200,
                   cursor: str | None = None) -> dict:
    return Q.get_run_events(run_id, kinds=kind, limit=limit, cursor=cursor,
                            severity=severity, from_ts_ms=from_ts, to_ts_ms=to_ts)


# --------------------------------------------------------------------------- Q5
@router.get("/runs/{run_id}/hw")
def get_run_hw(run_id: str, node_id: str | None = None, cards: str | None = None,
               metrics: str | None = None, from_ts: int | None = None,
               to_ts: int | None = None, bucket_s: str = "raw", max_points: int = 2000,
               aggregate: bool = True) -> dict:
    return Q.get_run_hw(run_id, node_id=node_id, cards=_ints(cards), metrics=_csv(metrics),
                        from_ts_ms=from_ts, to_ts_ms=to_ts, bucket_s=bucket_s,
                        max_points=max_points, aggregate=aggregate)


# --------------------------------------------------------------------------- Q6
@router.get("/runs/{run_id}/hw/latest")
def get_run_hw_latest(run_id: str) -> dict:
    payload = store.get_run_hw_latest(run_id)
    if payload is None:
        return {"run_id": run_id, "nodes": {}}
    return payload


# --------------------------------------------------------------------------- Q7
@router.get("/runs/{run_id}/system")
def get_run_system(run_id: str, node_id: list[str] | None = Query(default=None),
                   history: bool = False) -> dict:
    node = node_id[0] if node_id else None
    return store.get_run_system(run_id, node_id=node, history=history)


# --------------------------------------------------------------------------- Q8
@router.get("/runs/{run_id}/config")
def get_run_config(run_id: str, format: str = "json") -> Any:
    if format == "raw":
        text = store.get_run_config_raw(run_id)
        if text is None:
            from .errors import ApiError
            raise ApiError("not_found", "no config blob for this run", status=404)
        return PlainTextResponse(text, media_type="text/plain; charset=utf-8")
    return store.get_run_config(run_id)


# --------------------------------------------------------------------------- Q9
@router.get("/runs/{run_id}/incremental")
def get_run_incremental(run_id: str, since_seq: int = 0, max_points: int = 2000,
                        include: str = "metrics,events,hw,counters") -> dict:
    inc = _csv(include) or ["metrics", "events", "hw", "counters"]
    return store.get_run_incremental(run_id, since_seq=since_seq, max_points=max_points,
                                     include=tuple(inc))


# --------------------------------------------------------------------------- Q10
@router.get("/runs/{run_id}/assets")
def get_run_assets(run_id: str, kind: str | None = None,
                   include_archived: bool = True) -> dict:
    return {"assets": store.get_run_assets(run_id, kind=kind,
                                           include_archived=include_archived)}


# --------------------------------------------------------------------------- Q11
@router.get("/projects")
def list_projects() -> dict:
    return {"projects": store.list_projects()}


# --------------------------------------------------------------------------- Q12
@router.get("/nodes")
def list_nodes() -> dict:
    return {"nodes": store.list_nodes()}


# --------------------------------------------------------------------------- Q13
@router.get("/nodes/hw/latest")
def list_nodes_hw_latest(node_id: list[str] | None = Query(default=None)) -> dict:
    return store.list_nodes_hw_latest(node_ids=node_id)


# --------------------------------------------------------------------------- Q14
@router.get("/nodes/{node_id}/hw")
def get_node_hw(node_id: str, run_id: str | None = None, cards: str | None = None,
                metrics: str | None = None, from_ts: int | None = None,
                to_ts: int | None = None, bucket_s: str = "raw",
                max_points: int = 2000) -> dict:
    rid = run_id
    if not rid:
        runs = store.list_runs(node_id=node_id, limit=1, sort="started_at", order="desc")
        rid = runs["runs"][0]["run_id"] if runs["runs"] else None
    if not rid:
        return {"run_id": None, "node_id": node_id, "nodes": {}, "gaps": [],
                "bucket_s": bucket_s, "cards": [], "interval_s": None}
    payload = Q.get_run_hw(rid, node_id=node_id, cards=_ints(cards), metrics=_csv(metrics),
                           from_ts_ms=from_ts, to_ts_ms=to_ts, bucket_s=bucket_s,
                           max_points=max_points)
    payload["node_id"] = node_id
    return payload


# --------------------------------------------------------------------------- 追加：时钟 provenance
@router.get("/runs/{run_id}/clock")
def get_run_clock(run_id: str, limit: int = 100, history: bool = False) -> dict:
    """该 run 的时钟校正信息（migrations/006）。

    - 概览：最新 / 最小 / 最大 / 平均 offset、rtt、`skew_warn`、是否有被忽略的 offset；
    - `history=true` 时附按批次的明细（二期多节点时间对齐用）。
    """
    summary = Q.run_clock_summary(run_id)
    payload: dict = {"run_id": run_id, "clock": summary}
    if history:
        payload["batches"] = Q.list_batch_clocks(run_id, limit=limit)
    return payload


# --------------------------------------------------------------------------- Q15
@router.get("/stats")
def get_stats(window: str = "24h") -> dict:
    return store.get_stats(window=window)


# --------------------------------------------------------------------------- 辅助（追加）
@router.get("/runs/{run_id}/hw/rollup")
def get_run_hw_rollup(run_id: str, bucket_s: int = 60, node_id: str | None = None,
                      max_points: int = 2000) -> dict:
    """分钟聚合直读（永久保留层）。Q5 的 `bucket_s=60` 走同一条路径。"""
    return Q.get_run_hw(run_id, node_id=node_id, bucket_s=bucket_s, max_points=max_points)


@router.get("/time")
def get_time() -> dict:
    """GET 版本的时间基准（便于 curl/浏览器直接测；A1 是 POST 版本）。"""
    return {"ts": R.iso_from_ms(R.now_ms()), "ts_unix_ms": R.now_ms()}
