"""训练记录模型与校验（docs/02 §2 / 附录 A；docs/03 §2 F1–F9 修正）。

不用 pydantic 做记录校验：这里需要**精确控制"部分失败"语义**（单条不合法进
`rejected[]`，整批仍成功落库）。手写表驱动校验只有一处真相，且便于给出
"字段级 reason"，与契约 §6.6 的错误码一一对应。
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from typing import Any

SCHEMA_VERSION = "1.0"
SCHEMA_MAJOR = 1

CLIENT_ROLES = {"rank0", "rankN", "sidecar"}
STREAMS = {"run", "train", "val", "hw", "sys", "asset", "dataset", "events", "aux"}
EVENT_SEVERITIES = {"info", "warn", "error"}
ASSET_KINDS = {
    "checkpoint.dcp", "checkpoint.hf", "checkpoint.ptr", "log.train", "log.sidecar",
    "config.yaml", "script.sh", "manifest", "eval.report",
}
DATASET_ROLES = {"train", "val", "eval", "test", "other"}
DATASET_FORMATS = {"json", "jsonl", "parquet", "arrow", "hf-dataset-dir", "image-dir", "mixed"}

_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_NODE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class EnvelopeError(Exception):
    """整批级错误（HTTP 4xx；客户端不得重试）。"""

    def __init__(self, code: str, message: str, status: int = 400, detail: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.detail = detail


# --------------------------------------------------------------------------- 时间工具
def now_ms() -> int:
    return int(datetime.now(tz=timezone.utc).timestamp() * 1000)


def iso_from_ms(ms: int | None) -> str | None:
    """统一输出带时区的 ISO-8601（UTC，`Z` 后缀由前端按浏览器时区显示；F9）。"""
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).isoformat(timespec="milliseconds")


def ms_from_iso(value: Any) -> int | None:
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:  # 无时区 → 视为 UTC（客户端必须带时区，这里只做兜底）
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def new_id() -> str:
    return str(uuid.uuid4())


def is_uuid(value: Any) -> bool:
    return isinstance(value, str) and bool(_UUID_RE.match(value))


# --------------------------------------------------------------------------- 基础校验器
def _req(rec: dict, key: str, kind: type | tuple[type, ...], reason_prefix: str = "missing_field") -> Any:
    if key not in rec or rec[key] is None:
        raise _Rejected(f"{reason_prefix}: {key}")
    value = rec[key]
    if not isinstance(value, kind):
        raise _Rejected(f"invalid_type: {key}")
    return value


class _Rejected(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _num(value: Any, lo: float | None = None, hi: float | None = None) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _Rejected("invalid_type: number")
    out = float(value)
    if lo is not None and out < lo:
        raise _Rejected("out_of_range")
    if hi is not None and out > hi:
        raise _Rejected("out_of_range")
    return out


def _record_base(rec: dict) -> dict:
    _req(rec, "record_id", str)
    if not is_uuid(rec["record_id"]):
        raise _Rejected("invalid_uuid: record_id")
    seq = _req(rec, "seq", int)
    if isinstance(seq, bool) or seq < 1:
        raise _Rejected("out_of_range: seq")
    _req(rec, "ts", str)
    ts_ms = _req(rec, "ts_unix_ms", int)
    if isinstance(ts_ms, bool) or ts_ms < 1_600_000_000_000:
        raise _Rejected("out_of_range: ts_unix_ms")
    mono = _req(rec, "mono_ns", int)
    if isinstance(mono, bool) or mono < 0:
        raise _Rejected("out_of_range: mono_ns")
    return rec


def _validate_run_register(rec: dict) -> dict:
    _record_base(rec)
    _req(rec, "client_run_id", str)
    _req(rec, "run_name", str)
    _req(rec, "project", str)
    if rec.get("status") not in (None, "running"):
        raise _Rejected("invalid_value: status")
    if rec.get("config") is not None:
        if not isinstance(rec["config"], dict):
            raise _Rejected("invalid_type: config")
        key_params = rec["config"].get("key_params")
        if key_params is not None and not isinstance(key_params, dict):
            raise _Rejected("invalid_type: config.key_params")
    nodes = _req(rec, "nodes", list)
    if not nodes:
        raise _Rejected("empty: nodes")
    for node in nodes:
        if not isinstance(node, dict) or not isinstance(node.get("node_id"), str):
            raise _Rejected("invalid_item: nodes")
        if node.get("role") not in ("trainer", "evaluator", "preprocess", None):
            raise _Rejected("invalid_item: nodes.role")
    return rec


def _validate_heartbeat(rec: dict) -> dict:
    _record_base(rec)
    if rec.get("status") not in ("running", "finishing", None):
        raise _Rejected("invalid_value: status")
    _req(rec, "counters", dict)
    return rec


def _validate_finish(rec: dict) -> dict:
    _record_base(rec)
    status = _req(rec, "status", str)
    if status not in ("finished", "failed", "aborted"):
        raise _Rejected("invalid_value: status")
    _req(rec, "finished_at_unix_ms", int)
    if rec.get("exit_code") is not None and not isinstance(rec["exit_code"], int):
        raise _Rejected("invalid_type: exit_code")
    return rec


def _validate_metrics(rec: dict) -> dict:
    _record_base(rec)
    stream = _req(rec, "stream", str)
    if stream not in ("train", "val", "aux"):
        raise _Rejected("invalid_value: stream")
    step = _req(rec, "step", int)
    if isinstance(step, bool) or step < 0:
        raise _Rejected("out_of_range: step")
    values = _req(rec, "values", dict)
    if not values:
        raise _Rejected("empty: values")
    for key, value in values.items():
        if not isinstance(key, str) or not key:
            raise _Rejected("invalid_key: values")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise _Rejected(f"invalid_type: values.{key}")
    return rec


def _validate_event(rec: dict) -> dict:
    _record_base(rec)
    event_id = _req(rec, "event_id", str)
    if not is_uuid(event_id):
        raise _Rejected("invalid_uuid: event_id")
    kind = _req(rec, "kind", str)
    if not re.match(r"^[a-z][a-z0-9_.]{2,63}$", kind):
        raise _Rejected("invalid_value: kind")
    severity = _req(rec, "severity", str)
    if severity not in EVENT_SEVERITIES:
        raise _Rejected("invalid_value: severity")
    if rec.get("step") is not None and not isinstance(rec["step"], int):
        raise _Rejected("invalid_type: step")
    if rec.get("payload") is not None and not isinstance(rec["payload"], dict):
        raise _Rejected("invalid_type: payload")
    return rec


def _validate_card(card: Any) -> dict:
    if not isinstance(card, dict):
        raise _Rejected("invalid_item: cards")
    if not isinstance(card.get("card_id"), int) or isinstance(card.get("card_id"), bool):
        raise _Rejected("invalid_item: cards.card_id")
    if card["card_id"] < 0 or card["card_id"] > 63:
        raise _Rejected("out_of_range: cards.card_id")
    # F3：慢层轮转采不到时字段为 null（禁止用 0 冒充）；快层必须给关键字段
    for key, lo, hi in (
        ("util_pct", 0, 100), ("aicore_pct", 0, 100), ("aivector_pct", 0, 100),
        ("hbm_bw_pct", 0, None), ("ctrlcpu_pct", 0, None),
        ("hbm_used_mb", 0, None), ("hbm_total_mb", 0, None), ("hbm_used_pct", 0, 100),
        ("temp_celsius", -40, 150), ("power_watts", 0, None), ("freq_mhz", 0, None),
    ):
        if key in card:
            try:
                _num(card[key], lo, hi)
            except _Rejected as exc:
                raise _Rejected(f"{exc.reason}: cards.{key}") from None
    return card


def _validate_hw_sample(rec: dict) -> dict:
    _record_base(rec)
    node_id = _req(rec, "node_id", str)
    if not _NODE_ID_RE.match(node_id):
        raise _Rejected("invalid_value: node_id")
    sample_seq = _req(rec, "sample_seq", int)
    if isinstance(sample_seq, bool) or sample_seq < 1:
        raise _Rejected("out_of_range: sample_seq")
    interval = _req(rec, "interval_s", (int, float))
    if isinstance(interval, bool) or not (0.5 <= float(interval) <= 3600):
        raise _Rejected("out_of_range: interval_s")
    cards = _req(rec, "cards", list)
    if not cards:  # F2：卡数可变，但 0 张卡的"采样"没有意义
        raise _Rejected("empty: cards")
    if len(cards) > 64:
        raise _Rejected("out_of_range: cards")
    for card in cards:
        _validate_card(card)
    if rec.get("host") is not None and not isinstance(rec["host"], dict):
        raise _Rejected("invalid_type: host")
    if rec.get("partial") is not None and not isinstance(rec["partial"], bool):
        raise _Rejected("invalid_type: partial")
    return rec


def _validate_sys_snapshot(rec: dict) -> dict:
    _record_base(rec)
    node_id = _req(rec, "node_id", str)
    if not _NODE_ID_RE.match(node_id):
        raise _Rejected("invalid_value: node_id")
    _req(rec, "snapshot_id", str)
    host = _req(rec, "host", dict)
    for key in ("hostname", "os", "arch"):
        if not isinstance(host.get(key), str):
            raise _Rejected(f"missing_field: host.{key}")
    accel = _req(rec, "accelerator", dict)
    if not isinstance(accel.get("model"), str):
        raise _Rejected("missing_field: accelerator.model")
    count = accel.get("count")
    if not isinstance(count, int) or isinstance(count, bool) or count < 1:
        raise _Rejected("invalid_value: accelerator.count")
    return rec


def _validate_asset_register(rec: dict) -> dict:
    _record_base(rec)
    _req(rec, "asset_id", str)
    if not is_uuid(rec["asset_id"]):
        raise _Rejected("invalid_uuid: asset_id")
    kind = _req(rec, "kind", str)
    if kind not in ASSET_KINDS:
        raise _Rejected("invalid_value: kind")
    _req(rec, "name", str)
    path = _req(rec, "path", str)
    if not path.startswith("/"):
        raise _Rejected("invalid_value: path")
    location = _req(rec, "location", dict)
    if not isinstance(location.get("node_id"), str) or not isinstance(location.get("storage"), str):
        raise _Rejected("missing_field: location")
    size = _req(rec, "size_bytes", int)
    if isinstance(size, bool) or size < 0:
        raise _Rejected("out_of_range: size_bytes")
    if rec.get("manifest_sha256") is not None and not _SHA256_RE.match(str(rec["manifest_sha256"])):
        raise _Rejected("invalid_value: manifest_sha256")
    # F13（v1.1）：归档完成判据由节点侧 agent 计算并上报；服务端只校验形状
    if rec.get("completeness") is not None and not isinstance(rec["completeness"], dict):
        raise _Rejected("invalid_type: completeness")
    return rec


def _validate_dataset_register(rec: dict) -> dict:
    _record_base(rec)
    _req(rec, "dataset_id", str)
    if not is_uuid(rec["dataset_id"]):
        raise _Rejected("invalid_uuid: dataset_id")
    _req(rec, "name", str)
    role = _req(rec, "role", str)
    if role not in DATASET_ROLES:
        raise _Rejected("invalid_value: role")
    fmt = _req(rec, "format", str)
    if fmt not in DATASET_FORMATS:
        raise _Rejected("invalid_value: format")
    _req(rec, "path", str)
    sha = _req(rec, "sha256", str)
    if not _SHA256_RE.match(sha):
        raise _Rejected("invalid_value: sha256")
    if not isinstance(rec.get("previewable", True), bool):
        raise _Rejected("invalid_type: previewable")
    return rec


_VALIDATORS = {
    "run.register": _validate_run_register,
    "run.heartbeat": _validate_heartbeat,
    "run.finish": _validate_finish,
    "metrics": _validate_metrics,
    "event": _validate_event,
    "hw.sample": _validate_hw_sample,
    "sys.snapshot": _validate_sys_snapshot,
    "asset.register": _validate_asset_register,
    "dataset.register": _validate_dataset_register,
}


# --------------------------------------------------------------------------- 信封
def validate_envelope(payload: Any, *, max_records: int = 1000) -> tuple[dict, list[dict], list[dict]]:
    """校验信封与记录。

    返回 `(envelope, accepted_records, rejected)`；`rejected` 为 `[{"index","reason"}]`。
    整批不可修复的问题抛 `EnvelopeError`（HTTP 4xx）。
    """
    if not isinstance(payload, dict):
        raise EnvelopeError("invalid_json", "body must be a JSON object")

    version = payload.get("schema_version")
    if not isinstance(version, str):
        raise EnvelopeError("invalid_schema", "missing schema_version")
    parts = version.split(".")
    try:
        major = int(parts[0])
    except (ValueError, IndexError):
        raise EnvelopeError("invalid_schema", f"bad schema_version: {version!r}") from None
    if major != SCHEMA_MAJOR:
        raise EnvelopeError(
            "unsupported_schema_version",
            f"schema_version {version} is not supported (server supports {SCHEMA_MAJOR}.x)",
            status=422,
            detail={"supported": SCHEMA_VERSION},
        )

    for key, kind in (
        ("batch_id", str), ("session_id", str), ("client", dict), ("stream", str),
    ):
        if not isinstance(payload.get(key), kind):
            raise EnvelopeError("invalid_schema", f"missing or bad field: {key}")
    if payload["stream"] not in STREAMS:
        raise EnvelopeError("invalid_schema", f"bad stream: {payload['stream']!r}")
    for key in ("sent_at", "sent_at_unix_ms", "seq_lo", "seq_hi"):
        if payload.get(key) is None:
            raise EnvelopeError("invalid_schema", f"missing field: {key}")
    clock = payload.get("clock") or {}
    if not isinstance(clock, dict):
        raise EnvelopeError("invalid_schema", "clock must be an object")

    client = payload["client"]
    if not isinstance(client.get("node_id"), str) or not _NODE_ID_RE.match(client["node_id"]):
        raise EnvelopeError("invalid_schema", "bad client.node_id")
    if client.get("role") not in CLIENT_ROLES:
        raise EnvelopeError("invalid_schema", "bad client.role")
    for key in ("name", "version"):
        if not isinstance(client.get(key), str):
            raise EnvelopeError("invalid_schema", f"missing client.{key}")

    records = payload.get("records")
    if not isinstance(records, list) or not records:
        raise EnvelopeError("invalid_schema", "records must be a non-empty array")
    if len(records) > max_records:
        raise EnvelopeError(
            "payload_too_large",
            f"too many records: {len(records)} > {max_records}",
            status=413,
        )

    accepted: list[dict] = []
    rejected: list[dict] = []
    for index, raw in enumerate(records):
        if not isinstance(raw, dict):
            rejected.append({"index": index, "reason": "invalid_record: not an object"})
            continue
        rec_type = raw.get("type")
        validator = _VALIDATORS.get(rec_type if isinstance(rec_type, str) else "")
        if validator is None:
            rejected.append({"index": index, "reason": f"unknown_type: {rec_type!r}"})
            continue
        try:
            validator(raw)
        except _Rejected as exc:
            rejected.append({"index": index, "reason": exc.reason})
            continue
        accepted.append(raw)

    if not accepted:
        raise EnvelopeError(
            "invalid_schema", "no valid record in batch", detail={"rejected": rejected}
        )
    return payload, accepted, rejected


# 服务端采纳 offset 的上限：超过就不校正（避免把曲线拉飞），但**原始上报值仍会持久化**
CLOCK_OFFSET_LIMIT_MS = 600_000


def corrected_ts_ms(record: dict, clock: dict | None) -> int:
    """docs/02 §2.11：`ts_ms = ts_unix_ms + clock.offset_ms`（服务端权威绘图时间）。"""
    raw = int(record["ts_unix_ms"])
    if not clock:
        return raw
    offset = clock.get("offset_ms")
    if not isinstance(offset, (int, float)) or isinstance(offset, bool):
        return raw
    if abs(offset) > CLOCK_OFFSET_LIMIT_MS:  # 明显异常（>10 min）不采纳
        return raw
    return int(round(raw + float(offset)))


def clock_offset_ms(clock: dict | None) -> float:
    if not clock:
        return 0.0
    offset = clock.get("offset_ms")
    if not isinstance(offset, (int, float)) or isinstance(offset, bool):
        return 0.0
    return float(offset)
