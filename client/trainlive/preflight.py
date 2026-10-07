"""**客户端预检**：镜像服务端 `app/models/records.py` 的硬性要求。

为什么需要它（真机踩过 3 次，每次都是"整批 400 + 进 dead/"）：
1. `run.finish` 缺 `record_id` → `missing_field: record_id`；
2. `asset.register.location` 缺 `node_id` → `missing_field: location`；
3. `sys.snapshot` 在 `--no-hw`（npu-smi 不可用）时 `accelerator.model/count` 为 null
   → `missing_field: accelerator.model`。

服务端的语义是**整批拒绝**（`no valid record in batch`），所以一条毒丸记录会带走
同批所有好数据。这里在**写 WAL 之前**做一次预检：不合格的记录**不入批**，
只计数 + 告警（`client.buffer_dropped`，reason=preflight），批次里只留合格记录。

镜像的规则必须与服务端一致；`tests/client/test_server_validator_crosscheck.py`
会用服务端**真实校验器**对拍本模块的判断（服务端代码可导入时）。
"""

from __future__ import annotations

import re
from typing import Any, Optional, Tuple

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                     r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
NODE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
EVENT_KIND_RE = re.compile(r"^[a-z][a-z0-9_.]{2,63}$")
SEVERITIES = {"info", "warn", "error"}
ASSET_KINDS = {"checkpoint.dcp", "checkpoint.hf", "checkpoint.ptr", "log.train",
               "log.sidecar", "config.yaml", "script.sh", "manifest", "eval.report"}
DATASET_ROLES = {"train", "val", "eval", "test", "other"}
DATASET_FORMATS = {"json", "jsonl", "parquet", "arrow", "hf-dataset-dir", "image-dir",
                   "mixed", "other"}
METRIC_STREAMS = {"train", "val", "aux"}
CARD_NUM_RANGES = (
    ("util_pct", 0, 100), ("aicore_pct", 0, 100), ("aivector_pct", 0, 100),
    ("hbm_bw_pct", 0, None), ("ctrlcpu_pct", 0, None), ("hbm_used_mb", 0, None),
    ("hbm_total_mb", 0, None), ("hbm_used_pct", 0, 100), ("temp_celsius", -40, 150),
    ("power_watts", 0, None), ("freq_mhz", 0, None),
)
MIN_TS_MS = 1_600_000_000_000


class Rejected(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _req(rec: dict, key: str, kind, prefix: str = "missing_field") -> Any:
    if key not in rec or rec[key] is None:
        raise Rejected("%s: %s" % (prefix, key))
    value = rec[key]
    if not isinstance(value, kind):
        raise Rejected("invalid_type: %s" % key)
    return value


def _num(value: Any, lo: Optional[float] = None, hi: Optional[float] = None):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise Rejected("invalid_type: number")
    out = float(value)
    if lo is not None and out < lo:
        raise Rejected("out_of_range")
    if hi is not None and out > hi:
        raise Rejected("out_of_range")
    return out


def _base(rec: dict) -> None:
    _req(rec, "record_id", str)
    if not UUID_RE.match(rec["record_id"]):
        raise Rejected("invalid_uuid: record_id")
    seq = _req(rec, "seq", int)
    if isinstance(seq, bool) or seq < 1:
        raise Rejected("out_of_range: seq")
    _req(rec, "ts", str)
    ts = _req(rec, "ts_unix_ms", int)
    if isinstance(ts, bool) or ts < MIN_TS_MS:
        raise Rejected("out_of_range: ts_unix_ms")
    mono = _req(rec, "mono_ns", int)
    if isinstance(mono, bool) or mono < 0:
        raise Rejected("out_of_range: mono_ns")


# ---------------------------------------------------------------------------
# 各类型（与服务端 _VALIDATORS 一一对应）
# ---------------------------------------------------------------------------

def check_run_register(rec: dict) -> None:
    _base(rec)
    _req(rec, "client_run_id", str)
    _req(rec, "run_name", str)
    _req(rec, "project", str)
    if rec.get("status") not in (None, "running"):
        raise Rejected("invalid_value: status")
    nodes = _req(rec, "nodes", list)
    if not nodes:
        raise Rejected("empty: nodes")
    for node in nodes:
        if not isinstance(node, dict) or not isinstance(node.get("node_id"), str):
            raise Rejected("invalid_item: nodes")
        if node.get("role") not in ("trainer", "evaluator", "preprocess", None):
            raise Rejected("invalid_item: nodes.role")


def check_run_heartbeat(rec: dict) -> None:
    _base(rec)
    if rec.get("status") not in ("running", "finishing", None):
        raise Rejected("invalid_value: status")
    _req(rec, "counters", dict)


def check_run_finish(rec: dict) -> None:
    _base(rec)
    if rec.get("status") not in ("finished", "failed", "aborted"):
        raise Rejected("invalid_value: status")
    _req(rec, "finished_at_unix_ms", int)
    if rec.get("exit_code") is not None and not isinstance(rec["exit_code"], int):
        raise Rejected("invalid_type: exit_code")


def check_metrics(rec: dict) -> None:
    _base(rec)
    stream = _req(rec, "stream", str)
    if stream not in METRIC_STREAMS:
        raise Rejected("invalid_value: stream")
    step = _req(rec, "step", int)
    if isinstance(step, bool) or step < 0:
        raise Rejected("out_of_range: step")
    values = _req(rec, "values", dict)
    if not values:
        raise Rejected("empty: values")
    for key, value in values.items():
        if not isinstance(key, str) or not key:
            raise Rejected("invalid_key: values")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise Rejected("invalid_type: values.%s" % key)


def check_event(rec: dict) -> None:
    _base(rec)
    event_id = _req(rec, "event_id", str)
    if not UUID_RE.match(event_id):
        raise Rejected("invalid_uuid: event_id")
    kind = _req(rec, "kind", str)
    if not EVENT_KIND_RE.match(kind):
        raise Rejected("invalid_value: kind")
    if _req(rec, "severity", str) not in SEVERITIES:
        raise Rejected("invalid_value: severity")


def _check_card(card: Any) -> None:
    if not isinstance(card, dict):
        raise Rejected("invalid_item: cards")
    cid = card.get("card_id")
    if not isinstance(cid, int) or isinstance(cid, bool):
        raise Rejected("invalid_item: cards.card_id")
    if cid < 0 or cid > 63:
        raise Rejected("out_of_range: cards.card_id")
    for key, lo, hi in CARD_NUM_RANGES:
        if key in card:
            try:
                _num(card[key], lo, hi)
            except Rejected as exc:
                raise Rejected("%s: cards.%s" % (exc.reason, key)) from None


def check_hw_sample(rec: dict) -> None:
    _base(rec)
    node_id = _req(rec, "node_id", str)
    if not NODE_ID_RE.match(node_id):
        raise Rejected("invalid_value: node_id")
    seq = _req(rec, "sample_seq", int)
    if isinstance(seq, bool) or seq < 1:
        raise Rejected("out_of_range: sample_seq")
    interval = _req(rec, "interval_s", (int, float))
    if isinstance(interval, bool) or not (0.5 <= float(interval) <= 3600):
        raise Rejected("out_of_range: interval_s")
    cards = _req(rec, "cards", list)
    if not cards:
        raise Rejected("empty: cards")          # F2：0 张卡的"采样"没有意义
    if len(cards) > 64:
        raise Rejected("out_of_range: cards")
    for card in cards:
        _check_card(card)


def check_sys_snapshot(rec: dict) -> None:
    _base(rec)
    node_id = _req(rec, "node_id", str)
    if not NODE_ID_RE.match(node_id):
        raise Rejected("invalid_value: node_id")
    _req(rec, "snapshot_id", str)
    host = _req(rec, "host", dict)
    for key in ("hostname", "os", "arch"):
        if not isinstance(host.get(key), str):
            raise Rejected("missing_field: host.%s" % key)
    accel = _req(rec, "accelerator", dict)
    if not isinstance(accel.get("model"), str):
        raise Rejected("missing_field: accelerator.model")
    count = accel.get("count")
    if not isinstance(count, int) or isinstance(count, bool) or count < 1:
        raise Rejected("invalid_value: accelerator.count")


def check_asset_register(rec: dict) -> None:
    _base(rec)
    asset_id = _req(rec, "asset_id", str)
    if not UUID_RE.match(asset_id):
        raise Rejected("invalid_uuid: asset_id")
    if _req(rec, "kind", str) not in ASSET_KINDS:
        raise Rejected("invalid_value: kind")
    _req(rec, "name", str)
    path = _req(rec, "path", str)
    if not path.startswith("/"):
        raise Rejected("invalid_value: path")
    location = _req(rec, "location", dict)
    if not isinstance(location.get("node_id"), str) or \
            not isinstance(location.get("storage"), str):
        raise Rejected("missing_field: location")
    size = _req(rec, "size_bytes", int)
    if isinstance(size, bool) or size < 0:
        raise Rejected("out_of_range: size_bytes")
    if rec.get("manifest_sha256") is not None and \
            not SHA256_RE.match(str(rec["manifest_sha256"])):
        raise Rejected("invalid_value: manifest_sha256")


def check_dataset_register(rec: dict) -> None:
    _base(rec)
    dataset_id = _req(rec, "dataset_id", str)
    if not UUID_RE.match(dataset_id):
        raise Rejected("invalid_uuid: dataset_id")
    _req(rec, "name", str)
    if _req(rec, "role", str) not in DATASET_ROLES:
        raise Rejected("invalid_value: role")
    if _req(rec, "format", str) not in DATASET_FORMATS:
        raise Rejected("invalid_value: format")
    _req(rec, "path", str)
    sha = _req(rec, "sha256", str)
    if not SHA256_RE.match(sha):
        raise Rejected("invalid_value: sha256")


CHECKS = {
    "run.register": check_run_register,
    "run.heartbeat": check_run_heartbeat,
    "run.finish": check_run_finish,
    "metrics": check_metrics,
    "event": check_event,
    "hw.sample": check_hw_sample,
    "sys.snapshot": check_sys_snapshot,
    "asset.register": check_asset_register,
    "dataset.register": check_dataset_register,
}


def check(rec: dict) -> Tuple[bool, Optional[str]]:
    """返回 `(ok, reason)`；未知类型视为不合格（防止"悄悄加类型"绕过校验）。"""
    if not isinstance(rec, dict):
        return False, "invalid_type: record"
    fn = CHECKS.get(rec.get("type"))
    if fn is None:
        return False, "unknown_record_type: %s" % rec.get("type")
    try:
        fn(rec)
    except Rejected as exc:
        return False, exc.reason
    except Exception as exc:                                  # noqa: BLE001
        return False, "preflight_error: %s: %s" % (type(exc).__name__, exc)
    return True, None
