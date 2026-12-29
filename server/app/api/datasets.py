"""数据集端点 M11–M16 + 只读文件查看器（docs/02 §6.4）。

安全要点（docs/02 §9-R12）：`files/preview` 与 `files/list` 只允许
`files.preview_roots` 白名单内的路径，且必须 `realpath` 之后再做前缀匹配 ——
这样 `..` 逃逸与符号链接逃逸都会被 `403 path_not_allowed` 挡掉。
服务端**不做语法高亮**（高亮在前端，避免把用户数据当 HTML 渲染）。
"""
from __future__ import annotations

import logging
import os

from fastapi import APIRouter, Body, Depends, Header, Query

from ..db import queries as Q
from ..db import settings
from ..models import records as R
from .deps import bearer_token, require_machine_node
from .errors import ApiError

log = logging.getLogger("trainlive.api.datasets")
router = APIRouter(tags=["datasets"])

PREVIEW_MAX_BYTES = 262144      # 默认 256 KiB
PREVIEW_MAX_LINES = 2000
LIST_MAX_ENTRIES = 2000


def _assert_allowed(path: str) -> str:
    if not path or not isinstance(path, str):
        raise ApiError("invalid_schema", "missing path", status=400)
    real = os.path.realpath(path)
    for root in settings.preview_roots():
        real_root = os.path.realpath(root)
        if real == real_root or real.startswith(real_root.rstrip("/") + "/"):
            return real
    raise ApiError("path_not_allowed", f"path is outside allowed roots: {path}", status=403,
                   detail={"allowed_roots": settings.preview_roots()})


def _guess_kind(path: str, kind: str = "auto") -> str:
    if kind and kind != "auto":
        return kind
    lower = path.lower()
    if lower.endswith((".yaml", ".yml")):
        return "yaml"
    if lower.endswith((".json", ".jsonl", ".ndjson")):
        return "json"
    return "text"


# --------------------------------------------------------------------------- M11
@router.post("/datasets")
def register_dataset(payload: dict = Body(...),
                     authorization: str | None = Header(default=None)) -> dict:
    """登记数据集条目。节点侧带 token；UI 侧由 nginx auth_basic 保护。"""
    if authorization:
        node = require_machine_node(authorization)
        node_id = node["node_id"]
    else:
        node_id = None
    record = payload
    if payload.get("records") is not None:
        _env, accepted, _rej = R.validate_envelope(payload, max_records=100)
        record = next((r for r in accepted if r["type"] == "dataset.register"), None)
        if record is None:
            raise ApiError("invalid_schema", "no dataset.register record in batch", status=400)
    if record.get("type") != "dataset.register":
        raise ApiError("invalid_schema", "expected a dataset.register record", status=400)
    if not isinstance(record.get("location"), dict):
        record["location"] = {"node_id": node_id or "unknown", "storage": "unknown"}
    elif node_id and not record["location"].get("node_id"):
        record["location"]["node_id"] = node_id
    ts_ms = R.corrected_ts_ms(record, {})
    with Q.pool.connect() as conn, conn.cursor() as cur:
        dataset_id, created = Q.apply_dataset(cur, rec=record, ts_ms=ts_ms)
    return {"dataset_id": dataset_id, "created": created, "name": record.get("name")}


# --------------------------------------------------------------------------- M12
@router.get("/datasets")
def list_datasets(role: str | None = None, q: str | None = None, tag: str | None = None,
                  limit: int = 50, cursor: str | None = None) -> dict:
    return Q.list_datasets(role=role, q=q, tag=tag, limit=limit, cursor=cursor)


# --------------------------------------------------------------------------- M13
@router.get("/datasets/{dataset_id}")
def get_dataset(dataset_id: str) -> dict:
    dataset = Q.get_dataset(dataset_id)
    if not dataset:
        raise ApiError("not_found", f"dataset {dataset_id} not found", status=404)
    return dataset


# --------------------------------------------------------------------------- M14
@router.get("/datasets/{dataset_id}/files")
def get_dataset_files(dataset_id: str, limit: int = 500, cursor: str | None = None) -> dict:
    dataset = Q.get_dataset(dataset_id)
    if not dataset:
        raise ApiError("not_found", f"dataset {dataset_id} not found", status=404)
    path = dataset["path"]
    try:
        real = _assert_allowed(path)
    except ApiError as exc:
        return {"dataset_id": dataset_id, "path": path, "available": False,
                "reason": exc.message, "entries": []}
    if not os.path.exists(real):
        return {"dataset_id": dataset_id, "path": path, "available": False,
                "reason": "path not accessible from server", "entries": []}
    entries: list[dict] = []
    if os.path.isdir(real):
        for root, _dirs, names in os.walk(real):
            for name in sorted(names):
                if len(entries) >= min(limit or 500, LIST_MAX_ENTRIES):
                    break
                full = os.path.join(root, name)
                try:
                    stat = os.stat(full)
                except OSError:
                    continue
                entries.append({"relpath": os.path.relpath(full, real), "size_bytes": stat.st_size,
                                "mtime_unix_ms": int(stat.st_mtime * 1000)})
            if len(entries) >= min(limit or 500, LIST_MAX_ENTRIES):
                break
    else:
        stat = os.stat(real)
        entries.append({"relpath": os.path.basename(real), "size_bytes": stat.st_size,
                        "mtime_unix_ms": int(stat.st_mtime * 1000)})
    return {"dataset_id": dataset_id, "path": path, "available": True,
            "entries": entries, "truncated": len(entries) >= min(limit or 500, LIST_MAX_ENTRIES)}


# --------------------------------------------------------------------------- M15
@router.get("/files/preview")
def preview_file(path: str = Query(...), offset: int = 0, limit: int | None = None,
                 kind: str = "auto", max_lines: int = PREVIEW_MAX_LINES) -> dict:
    """只读预览（yaml/json/text）。**只做路径校验与读取，不做高亮。**"""
    real = _assert_allowed(path)
    if not os.path.isfile(real):
        raise ApiError("not_found", f"not a regular file: {path}", status=404)
    limit = int(limit or PREVIEW_MAX_BYTES)
    limit = max(1, min(limit, 4 * 1024 * 1024))
    total = os.path.getsize(real)
    with open(real, "rb") as fh:
        fh.seek(max(0, int(offset)))
        raw = fh.read(limit)
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    truncated_lines = len(lines) > max_lines
    if truncated_lines:
        lines = lines[:max_lines]
        text = "\n".join(lines)
    detected = _guess_kind(real, kind)
    return {
        "kind": detected,
        "language": detected,
        "text": text,
        "truncated": (int(offset) + len(raw)) < total or truncated_lines,
        "total_bytes": total,
        "offset": int(offset),
        "bytes_returned": len(raw),
        "lines_returned": len(lines),
    }


# --------------------------------------------------------------------------- M16
@router.get("/files/list")
def list_files(path: str = Query(...), limit: int = 500) -> dict:
    real = _assert_allowed(path)
    if not os.path.isdir(real):
        raise ApiError("not_found", f"not a directory: {path}", status=404)
    entries = []
    for name in sorted(os.listdir(real)):
        full = os.path.join(real, name)
        try:
            stat = os.stat(full)
        except OSError:
            continue
        entries.append({
            "name": name,
            "type": "dir" if os.path.isdir(full) else "file",
            "size_bytes": stat.st_size,
            "mtime_unix_ms": int(stat.st_mtime * 1000),
        })
        if len(entries) >= min(limit or 500, LIST_MAX_ENTRIES):
            break
    return {"path": real, "entries": entries, "truncated": len(entries) >= min(limit or 500, LIST_MAX_ENTRIES)}
