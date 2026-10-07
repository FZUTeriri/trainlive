"""运维端点 O1–O6（docs/02 §6.5）。"""
from __future__ import annotations

import logging
import secrets
import time

from fastapi import APIRouter, Body, Depends, Response

from .. import __version__
from ..db import migrate, pool
from ..db import queries as Q
from ..db import settings
from ..models import records as R
from .deps import require_admin, require_node
from .errors import ApiError

log = logging.getLogger("trainlive.api.ops")
router = APIRouter(tags=["ops"])          # 挂在 /api/v1
health_router = APIRouter(tags=["health"])  # 挂在根（nginx `location = /healthz`）

_STARTED_AT = time.time()


# --------------------------------------------------------------------------- O1
@health_router.get("/healthz")
def healthz(response: Response) -> dict:
    """免鉴权健康检查（nginx `location = /healthz`）。"""
    ok = pool.ping()
    if not ok:
        response.status_code = 503
    return {
        "ok": ok,
        "db": "ok" if ok else "unavailable",
        "version": __version__,
        "uptime_s": round(time.time() - _STARTED_AT, 1),
        "server_ts_unix_ms": R.now_ms(),
    }


# --------------------------------------------------------------------------- O2
@router.get("/capabilities")
def capabilities(node: dict = Depends(require_node)) -> dict:
    """节点能力协商端点（docs/03 §5 v1.3 安全边界）。

    **必须 Bearer（`require_node`）**：真机 E2E 发现节点侧 `doctor` 取 capabilities 被 nginx
    basic auth 挡成 401；节点不允许持有 UI 口令，因此该端点归节点通道
    （nginx 侧需 `location = /api/v1/capabilities { auth_basic off; }`）。
    UI 页面不通过 HTTP 调它（页面走 `store.py`），所以加 Bearer 不影响前端。
    """
    return {
        "schema_version": R.SCHEMA_VERSION,
        "server_version": __version__,
        "node_id": node["node_id"],
        "features": [
            "hw.sample", "metrics", "events", "sys.snapshot", "asset.register",
            "dataset.register", "batch.idempotency", "gzip.request",
            "files.preview", "incremental", "archive.push-upload", "archive.lease",
            "archive.lease_endpoint", "archive.link_to", "archive.probe",
            "hw.rollup_1m", "decimation.minmax", "decimation.lttb",
            "clock.provenance",
        ],
        "limits": {
            "max_batch_records": settings.max_batch_records(),
            "max_batch_bytes": settings.max_batch_bytes(),
            "max_blob_bytes": settings.max_blob_bytes(),
            "max_points": 20000,
        },
        "retention": Q.retention_policy(),
        "server_ts_unix_ms": R.now_ms(),
    }


# --------------------------------------------------------------------------- O3
@router.post("/nodes")
def create_node(payload: dict = Body(...), _admin: str = Depends(require_admin)) -> dict:
    """创建节点并**一次性返回明文 token**（库里只存 sha256）。"""
    node_id = (payload.get("node_id") or "").strip()
    if not node_id or not node_id.replace("-", "").isalnum() or node_id != node_id.lower():
        raise ApiError("invalid_schema", "node_id must be lowercase [a-z0-9-]", status=400)
    token = secrets.token_urlsafe(32)
    created = Q.create_node(
        node_id=node_id, token=token, hostname=payload.get("hostname"),
        pod_ip=payload.get("pod_ip"), dmi_serial=payload.get("dmi_serial"),
        boot_id=payload.get("boot_id"), tags=payload.get("tags"), rotate=False,
    )
    return {"node_id": node_id, "token": token, "token_returned_once": True, **created}


# --------------------------------------------------------------------------- O4
@router.post("/nodes/{node_id}/rotate-token")
def rotate_token(node_id: str, _admin: str = Depends(require_admin)) -> dict:
    """轮换 token：旧 token 立即失效（无缓存 TTL）。"""
    if not Q.get_node(node_id):
        raise ApiError("not_found", f"node {node_id} not found", status=404)
    token = secrets.token_urlsafe(32)
    created = Q.create_node(node_id=node_id, token=token, rotate=True)
    return {"node_id": node_id, "token": token, "token_returned_once": True,
            "rotated": True, **created}


# --------------------------------------------------------------------------- O5
@router.get("/retention/policy")
def retention_policy() -> dict:
    return Q.retention_policy()


# --------------------------------------------------------------------------- O6
@router.post("/admin/retention/run")
def retention_run(payload: dict = Body(default={}),
                  _admin: str = Depends(require_admin)) -> dict:
    """手工触发保留清理（cron 容器每日也调它）。

    可选 `max_backfill_buckets`：单次补齐分钟聚合的上限（默认 5000）。
    返回 `deferred_buckets > 0` 表示还有旧样本因聚合未补齐而**有意保留**，下次再清。
    """
    days = payload.get("days")
    budget = payload.get("max_backfill_buckets")
    return Q.run_retention(days=int(days) if days is not None else None,
                           max_backfill_buckets=int(budget) if budget is not None else 5000)


# --------------------------------------------------------------------------- 追加：迁移（部署/测试便利）
@router.post("/admin/migrate")
def run_migrations(_admin: str = Depends(require_admin)) -> dict:
    applied = migrate.run_migrations()
    return {"applied": applied}


@router.get("/admin/db")
def db_info(_admin: str = Depends(require_admin)) -> dict:
    with pool.connect() as conn, conn.cursor() as cur:
        size = cur.execute("SELECT pg_database_size(current_database()) AS n").fetchone()["n"]
        version = cur.execute("SELECT version() AS v").fetchone()["v"]
        counts = {}
        for table in ("runs", "metric_points", "events", "hw_samples", "hw_rollup_1m",
                      "assets", "datasets", "archive_jobs", "ingest_batches", "nodes"):
            counts[table] = cur.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"]
    return {"database_size_bytes": int(size), "postgres": version.split(" on ")[0],
            "counts": counts}
