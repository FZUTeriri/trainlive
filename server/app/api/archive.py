"""归档 / 资产 / 模型端点 M1–M10（docs/02 §6.4 / docs/03 §2 F4–F6）。"""
from __future__ import annotations

import logging
import os

from fastapi import APIRouter, Body, Depends, Header, Query, Response

from ..db import queries as Q
from ..models import records as R
from .deps import check_admin_token, request_body, require_admin, require_node
from .errors import ApiError

log = logging.getLogger("trainlive.api.archive")
router = APIRouter(tags=["archive"])


def _job_response(result: dict) -> dict:
    job = result["job"]
    return {
        "job_id": job["job_id"],
        "asset_id": job["asset_id"],
        "state": job["state"],
        "method": job["method"],
        "source_path": job["source_path"],
        "target_root": job["target_root"],
        "target_path": job["target_path"],
        "bytes_total": job["bytes_total"],
        "unique_bytes": job.get("unique_bytes"),
        "files_total": job.get("files_total"),
        "precheck": result.get("precheck") or job.get("precheck"),
        "created": result.get("created", False),
    }


# --------------------------------------------------------------------------- M1
@router.post("/archive/jobs")
def create_archive_job(response: Response, payload: dict = Body(...),
                       x_tl_admin_token: str | None = Header(default=None)) -> dict:
    """入队归档作业。F6 空间闸门；`delete_source=true` 需要管理员 token + run 名二次确认。"""
    asset_id = payload.get("asset_id")
    if not asset_id:
        raise ApiError("invalid_schema", "missing asset_id", status=400)
    delete_source = bool(payload.get("delete_source", False))
    if delete_source:
        check_admin_token(x_tl_admin_token)
    result = Q.create_archive_job(
        asset_id=asset_id,
        target_root=payload.get("target_root"),
        method=payload.get("method", "auto"),
        verify=payload.get("verify", "manifest"),
        delete_source=delete_source,
        bwlimit_kbps=payload.get("bwlimit_kbps"),
        actor=payload.get("actor", "ui"),
        confirm_run_name=payload.get("confirm_run_name"),
        force=bool(payload.get("force", False)),
    )
    if "error" in result:
        raise ApiError(result["error"]["code"], result["error"]["message"],
                       status=result.get("status", 400), detail=result["error"].get("detail"))
    response.status_code = 201 if result.get("created") else 200
    return _job_response(result)


# --------------------------------------------------------------------------- M2
@router.get("/archive/jobs")
def list_archive_jobs(state: str | None = None, asset_id: str | None = None,
                      node_id: str | None = None, limit: int = 50, cursor: str | None = None,
                      lease: bool = False, lease_s: int = 300,
                      authorization: str | None = Header(default=None)) -> dict:
    """`lease=true` 时原子领取一个作业（节点侧 agent 用；需要节点 token）。"""
    owner = None
    if lease:
        node = require_node(authorization)
        if node_id and node_id != node["node_id"]:
            raise ApiError("forbidden_node", "token does not belong to this node", status=403)
        node_id = node_id or node["node_id"]
        owner = node["node_id"]
    return Q.list_archive_jobs(state=state, asset_id=asset_id, node_id=node_id,
                               limit=limit, cursor=cursor, lease=lease,
                               lease_owner=owner, lease_s=lease_s)


# --------------------------------------------------------------------------- M3
@router.get("/archive/jobs/{job_id}")
def get_archive_job(job_id: str) -> dict:
    job = Q.get_archive_job(job_id)
    if not job:
        raise ApiError("not_found", f"job {job_id} not found", status=404)
    return job


# --------------------------------------------------------------------------- M4
@router.post("/archive/jobs/{job_id}/cancel")
def cancel_archive_job(job_id: str, _admin: str = Depends(require_admin)) -> dict:
    job = Q.cancel_archive_job(job_id)
    if not job:
        raise ApiError("not_found", f"job {job_id} not found", status=404)
    return {"ok": True, "job": job}


# --------------------------------------------------------------------------- M5
@router.post("/archive/jobs/{job_id}/retry")
def retry_archive_job(job_id: str, payload: dict = Body(default={}),
                      _admin: str = Depends(require_admin)) -> dict:
    job = Q.retry_archive_job(job_id, force_verify=bool(payload.get("force_verify", False)))
    if not job:
        raise ApiError("not_found", f"job {job_id} not found", status=404)
    return {"ok": True, "job": job}


# --------------------------------------------------------------------------- M6
@router.put("/archive/jobs/{job_id}/files")
def upload_job_file(job_id: str, relpath: str = Query(...), offset: int = Query(default=0),
                    body: bytes = Depends(request_body),
                    content_range: str | None = Header(default=None),
                    node: dict = Depends(require_node)) -> dict:
    """分块上传（断点续传）：服务端先写 `.trainlive-tmp/<relpath>.part`。"""
    job = Q.get_archive_job(job_id)
    if not job:
        raise ApiError("not_found", f"job {job_id} not found", status=404)
    if job.get("node_id") and job["node_id"] != node["node_id"]:
        raise ApiError("forbidden_node", "token does not belong to this job's node", status=403)
    if content_range:
        offset = _parse_content_range_offset(content_range, default=offset)
    result = Q.upload_job_chunk(job_id, relpath=relpath, offset=offset, data=body)
    if "error" in result:
        raise ApiError(result["error"]["code"], result["error"]["message"],
                       status=result.get("status", 400))
    return result


def _parse_content_range_offset(value: str, *, default: int) -> int:
    try:
        # 形如 "bytes 0-268435455/140445001728"
        spec = value.split(" ", 1)[1] if " " in value else value
        start = spec.split("-", 1)[0]
        return int(start)
    except (IndexError, ValueError):
        return default


@router.post("/archive/jobs/{job_id}/files/finalize")
def finalize_job_file(job_id: str, payload: dict = Body(...),
                      node: dict = Depends(require_node)) -> dict:
    """把一个 `.part` 定稿为最终文件（`os.rename`，同分区原子）。"""
    relpath = payload.get("relpath")
    if not relpath:
        raise ApiError("invalid_schema", "missing relpath", status=400)
    result = Q.finalize_job_file(job_id, relpath=relpath,
                                 size_bytes=payload.get("size_bytes"))
    if "error" in result:
        raise ApiError(result["error"]["code"], result["error"]["message"],
                       status=result.get("status", 400))
    return result


# --------------------------------------------------------------------------- M7
@router.post("/archive/jobs/{job_id}/progress")
def job_progress(job_id: str, payload: dict = Body(...),
                 node: dict = Depends(require_node)) -> dict:
    job = Q.get_archive_job(job_id)
    if not job:
        raise ApiError("not_found", f"job {job_id} not found", status=404)
    if job.get("node_id") and job["node_id"] != node["node_id"]:
        raise ApiError("forbidden_node", "token does not belong to this job's node", status=403)
    updated = Q.update_job_progress(job_id, payload)
    return {"ok": True, "cancel_requested": bool(updated and updated.get("cancel_requested")),
            "job": updated}


# --------------------------------------------------------------------------- M8
@router.post("/archive/jobs/{job_id}/complete")
def complete_job(job_id: str, payload: dict = Body(default={}),
                 node: dict = Depends(require_node)) -> dict:
    job = Q.get_archive_job(job_id)
    if not job:
        raise ApiError("not_found", f"job {job_id} not found", status=404)
    if job.get("node_id") and job["node_id"] != node["node_id"]:
        raise ApiError("forbidden_node", "token does not belong to this job's node", status=403)
    result = Q.complete_archive_job(job_id, payload)
    # 校验失败是"业务结果"而非传输错误：返回 200 + ok=false + 原因，便于 agent 读因重试；
    # 只有结构性问题（error 为 dict，如 not_found）才转成 HTTP 错误。
    if isinstance(result.get("error"), dict):
        raise ApiError(result["error"]["code"], result["error"]["message"],
                       status=result.get("status", 400))
    return result


# --------------------------------------------------------------------------- M9
@router.get("/assets")
def list_assets(kind: str | None = None, project: str | None = None,
                archive_state: str | None = None, model_family: str | None = None,
                limit: int = 50, cursor: str | None = None) -> dict:
    return Q.list_assets(kind=kind, project=project, archive_state=archive_state,
                         model_family=model_family, limit=limit, cursor=cursor)


# --------------------------------------------------------------------------- M10
@router.get("/models")
def list_models(family: str | None = None, project: str | None = None) -> dict:
    return Q.list_models(family=family, project=project)


# --------------------------------------------------------------------------- 容量（追加，UI 顶栏水位）
@router.get("/archive/usage")
def archive_usage() -> dict:
    return Q.archive_usage()


@router.get("/archive/jobs/{job_id}/verify")
def verify_job(job_id: str, _admin: str = Depends(require_admin)) -> dict:
    """管理员手动复核目标目录（不改变作业状态，仅报告）。"""
    job = Q.get_archive_job(job_id)
    if not job:
        raise ApiError("not_found", f"job {job_id} not found", status=404)
    return Q.verify_job_target(job)
