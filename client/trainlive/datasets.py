"""数据集登记（docs/02 §2.8）。

- 只读**前 N 行**推断 schema（10 GB jsonl 全扫一遍不可接受）；
- 单文件给 sha256（超大文件跳过并标 `meta.hash_skipped`，绝不假装算过）；
- 目录给清单哈希（与 asset 同一套规则）。
"""

from __future__ import annotations

import json
import os
from typing import Any, Optional

from .assets import classify_storage, dir_manifest, file_sha256

HASH_MAX_BYTES = 512 * 1024 * 1024          # 超过 512 MB 不做全量哈希


def _detect_format(path: str) -> str:
    if os.path.isdir(path):
        exts = {}
        try:
            for name in os.listdir(path)[:2000]:
                ext = os.path.splitext(name)[1].lower()
                exts[ext] = exts.get(ext, 0) + 1
        except Exception:
            pass
        if exts.get(".json") or exts.get(".jsonl"):
            return "json" if exts.get(".json", 0) >= exts.get(".jsonl", 0) else "jsonl"
        if exts.get(".parquet"):
            return "parquet"
        if exts.get(".arrow"):
            return "arrow"
        if exts.get(".jpg") or exts.get(".png") or exts.get(".jpeg"):
            return "image-dir"
        return "mixed"
    low = path.lower()
    if low.endswith(".jsonl") or low.endswith(".ndjson"):
        return "jsonl"
    if low.endswith(".json"):
        return "json"
    if low.endswith(".parquet"):
        return "parquet"
    if low.endswith(".arrow"):
        return "arrow"
    return "other"


def _infer_field_type(value: Any) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        inner = _infer_field_type(value[0]) if value else "any"
        return "array<%s>" % inner
    if isinstance(value, dict):
        return "object"
    if value is None:
        return "null"
    return "any"


def _infer_schema(lines: list, fmt: str) -> Optional[dict]:
    """从样本行推断字段名/类型（声明式，不做全量推断）。"""
    fields: dict = {}
    scanned = 0
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if isinstance(obj, list):
            obj = obj[0] if obj else None
        if not isinstance(obj, dict):
            continue
        scanned += 1
        for k, v in obj.items():
            t = _infer_field_type(v)
            if k not in fields:
                fields[k] = t
            elif fields[k] != t and t != "null":
                fields[k] = "any"
    if not fields:
        return None
    return {"format": fmt, "sample_scanned": scanned,
            "fields": [{"name": k, "type": v, "desc": None} for k, v in fields.items()]}


def _read_sample_lines(path: str, scan_lines: int) -> list:
    out = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                if i >= max(1, int(scan_lines)):
                    break
                out.append(line)
                if sum(len(x) for x in out) > 4 * 1024 * 1024:   # 样本总量上限 4 MB
                    break
    except Exception:
        pass
    return out


def _count_samples(path: str, fmt: str, size: Optional[int]) -> Optional[int]:
    if fmt == "jsonl":
        n = 0
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                for _ in fh:
                    n += 1
                    if n > 5_000_000:
                        return None
            return n
        except Exception:
            return None
    if fmt == "json" and size is not None and size < 64 * 1024 * 1024:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                data = json.load(fh)
            return len(data) if isinstance(data, list) else None
        except Exception:
            return None
    return None


def describe_dataset(path: str, *, fmt: Optional[str] = None,
                     scan_lines: int = 100, node_id: Optional[str] = None) -> dict:
    """采集 dataset.register 需要的字段（不抛异常，取不到给 None）。"""
    real = os.path.realpath(path) if os.path.exists(path) else path
    out: dict = {"path": real, "format": fmt or _detect_format(real),
                 "file_count": None, "size_bytes": None, "sha256": None,
                 "num_samples": None, "schema": None,
                 "location": classify_storage(real, node_id=node_id),
                 "meta": {}}
    if os.path.isdir(real):
        man = dir_manifest(real)
        out["file_count"] = man.get("file_count")
        out["size_bytes"] = man.get("size_bytes")
        out["sha256"] = man.get("manifest_sha256")
        out["meta"]["manifest_partial"] = man.get("partial")
        # 目录内首个 json/jsonl 文件用于 schema 推断
        try:
            for name in sorted(os.listdir(real)):
                if name.endswith((".json", ".jsonl")):
                    sample = os.path.join(real, name)
                    lines = _read_sample_lines(sample, scan_lines)
                    out["schema"] = _infer_schema(lines, out["format"])
                    break
        except Exception:
            pass
        return out
    if not os.path.exists(real):
        return out
    try:
        size = os.path.getsize(real)
    except Exception:
        size = None
    out["file_count"] = 1
    out["size_bytes"] = size
    if size is not None and size <= HASH_MAX_BYTES:
        out["sha256"] = file_sha256(real)
    else:
        out["meta"]["hash_skipped"] = "size>%d" % HASH_MAX_BYTES
    if out["format"] in ("json", "jsonl"):
        lines = _read_sample_lines(real, scan_lines)
        out["schema"] = _infer_schema(lines, out["format"])
        out["num_samples"] = _count_samples(real, out["format"], size)
    return out
