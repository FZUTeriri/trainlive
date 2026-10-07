"""tests/server 公共夹具。

**必须连真实 PostgreSQL**（docs/03 / task-6 红线）：SQLite 无法暴露
`ON CONFLICT ... WHERE`、JSONB、`FOR UPDATE SKIP LOCKED` 的方言差异。

默认 DSN 指向 cpu75 上的一次性容器（见 tests/server/README.md）：
    postgresql://trainlive:trainlive@127.0.0.1:15432/trainlive
可用 `TRAINLIVE_TEST_DSN` 覆盖。
"""
from __future__ import annotations

import os
import pathlib
import sys
import uuid

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SERVER_DIR = REPO_ROOT / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

DEFAULT_TEST_DSN = "postgresql://trainlive:trainlive@127.0.0.1:15432/trainlive"

os.environ.setdefault("TRAINLIVE_DB_DSN", os.environ.get("TRAINLIVE_TEST_DSN", DEFAULT_TEST_DSN))
os.environ.setdefault("TRAINLIVE_ADMIN_TOKEN", "test-admin-token")
os.environ.setdefault("TRAINLIVE_AUTO_MIGRATE", "1")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.db import migrate, pool  # noqa: E402
from app.main import app  # noqa: E402
from app.models import records as R  # noqa: E402

ADMIN = {"X-TL-Admin-Token": os.environ["TRAINLIVE_ADMIN_TOKEN"]}


@pytest.fixture(scope="session")
def dsn() -> str:
    return os.environ["TRAINLIVE_DB_DSN"]


@pytest.fixture(scope="session", autouse=True)
def _reset_schema(dsn: str):
    pool.close_pool()
    try:
        migrate.reset_schema(dsn)
    except Exception as exc:  # pragma: no cover - 环境问题要显式失败
        pytest.exit(
            f"cannot prepare test database at {dsn}: {exc}\n"
            "先启动一次性 PG 容器（见 tests/server/README.md）",
            returncode=2,
        )
    yield
    pool.close_pool()


@pytest.fixture()
def client(dsn: str):
    pool.close_pool()
    with TestClient(app) as test_client:
        yield test_client
    pool.close_pool()


# --------------------------------------------------------------------------- 工厂
def new_node(client: TestClient, *, prefix: str = "tn", dmi_serial: str | None = None,
             hostname: str | None = None) -> tuple[str, str]:
    node_id = f"{prefix}-{uuid.uuid4().hex[:8]}"
    body = {"node_id": node_id, "hostname": hostname or node_id, "dmi_serial": dmi_serial}
    response = client.post("/api/v1/nodes", json=body, headers=ADMIN)
    assert response.status_code == 200, response.text
    return node_id, response.json()["token"]


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def envelope(stream: str, records: list[dict], *, node_id: str, session_id: str | None = None,
             seq_lo: int | None = None, seq_hi: int | None = None, offset_ms: float = 0.0,
             is_replay: bool = False, batch_id: str | None = None, role: str = "sidecar",
             local_rank: int | None = None, schema_version: str = R.SCHEMA_VERSION) -> dict:
    seqs = [r["seq"] for r in records]
    now = R.now_ms()
    return {
        "schema_version": schema_version,
        "batch_id": batch_id or str(uuid.uuid4()),
        "session_id": session_id or f"s-{uuid.uuid4().hex[:10]}",
        "client": {
            "name": "trainlive", "version": "0.1.0", "python": "3.11.15",
            "pid": 40213, "hostname": "cp0-train-01", "node_id": node_id,
            "role": role, "local_rank": local_rank,
        },
        "sent_at": R.iso_from_ms(now),
        "sent_at_unix_ms": now,
        "mono_ns": 8_123_456_789,
        "clock": {"offset_ms": offset_ms, "rtt_ms": 3.2, "synced_at_unix_ms": now,
                  "skew_warn": abs(offset_ms) > 5000},
        "stream": stream,
        "seq_lo": seq_lo if seq_lo is not None else min(seqs),
        "seq_hi": seq_hi if seq_hi is not None else max(seqs),
        "is_replay": is_replay,
        "records": records,
    }


def register_run(client: TestClient, token: str, *, node_id: str, project: str | None = None,
                 run_name: str | None = None, client_run_id: str | None = None,
                 total_steps: int = 100, config: dict | None = None,
                 nodes: list[dict] | None = None) -> dict:
    project = project or f"proj-{uuid.uuid4().hex[:6]}"
    client_run_id = client_run_id or f"cr-{uuid.uuid4().hex[:8]}"
    body = {
        "type": "run.register",
        "record_id": str(uuid.uuid4()),
        "seq": 1,
        "ts": R.iso_from_ms(R.now_ms()),
        "ts_unix_ms": R.now_ms(),
        "mono_ns": 1,
        "client_run_id": client_run_id,
        "run_name": run_name or client_run_id,
        "project": project,
        "status": "running",
        "started_at": R.iso_from_ms(R.now_ms()),
        "started_at_unix_ms": R.now_ms(),
        "nodes": nodes or [{"node_id": node_id, "role": "trainer", "world_size": 8}],
        "launcher": {"script_path": "/home/finetune/MindSpeed-MM/finetune.sh", "command": "torchrun ..."},
        "framework": {"name": "MindSpeed-MM", "parallel": "FSDP"},
        "config": config or {"path": "cfg.yaml", "sha256": "a" * 64, "size_bytes": 100,
                             "key_params": {"lr": 1e-5, "train_iters": total_steps,
                                            "save_interval": 10}},
        "expected": {"total_steps": total_steps, "hw_interval_s": 15},
        "tags": {"user": "tester"},
    }
    response = client.post("/api/v1/runs", json=body, headers=auth(token))
    assert response.status_code in (200, 201), response.text
    return response.json()


def metric_record(step: int, seq: int, values: dict | None = None, stream: str = "train",
                  ts_ms: int | None = None) -> dict:
    ts_ms = ts_ms or R.now_ms()
    return {
        "type": "metrics", "record_id": str(uuid.uuid4()), "seq": seq,
        "ts": R.iso_from_ms(ts_ms), "ts_unix_ms": ts_ms, "mono_ns": seq * 1000,
        "stream": stream, "step": step,
        "values": values or {"train/loss": 1.0 - step * 0.01, "train/lr": 1e-5,
                             "train/grad_norm": 1.5},
    }


def hw_record(sample_seq: int, seq: int, *, node_id: str, card_count: int = 8,
              ts_ms: int | None = None, util: float = 90.0, partial: bool = False,
              interval_s: float = 15.0) -> dict:
    ts_ms = ts_ms or R.now_ms()
    cards = []
    for i in range(card_count):
        cards.append({
            "card_id": i, "npu_id": i, "chip_id": 0, "health": "OK",
            "bus_id": f"0000:{0x81 + i:02x}:00.0",
            "util_pct": util + i, "aicore_pct": util - 2 + i, "aivector_pct": 12,
            "hbm_bw_pct": 61, "ctrlcpu_pct": 7,
            "hbm_used_mb": 28750.0 + i, "hbm_total_mb": 32768.0,
            "hbm_used_pct": round(100 * (28750.0 + i) / 32768.0, 2),
            "temp_celsius": 60.0 + i, "power_watts": 390.0 + i, "freq_mhz": None,
        })
    return {
        "type": "hw.sample", "record_id": str(uuid.uuid4()), "seq": seq,
        "ts": R.iso_from_ms(ts_ms), "ts_unix_ms": ts_ms, "mono_ns": seq * 1000,
        "stream": "hw", "node_id": node_id, "sample_seq": sample_seq,
        "interval_s": interval_s, "sample_duration_ms": 842.0, "partial": partial,
        "cards": cards,
        "host": {"cpu_util_pct": 41.2, "mem_used_mb": 183500.0, "mem_total_mb": 524288.0,
                 "load1": 34.7, "buffer_dir_free_bytes": 536870912},
    }


def event_record(seq: int, kind: str = "checkpoint.saved", *, step: int = 10,
                 severity: str = "info", payload: dict | None = None) -> dict:
    return {
        "type": "event", "record_id": str(uuid.uuid4()), "seq": seq,
        "ts": R.iso_from_ms(R.now_ms()), "ts_unix_ms": R.now_ms(), "mono_ns": seq * 1000,
        "stream": "events", "event_id": str(uuid.uuid4()), "kind": kind,
        "severity": severity, "step": step,
        "message": "Saved checkpoint to /tmp/save_path/iter_0000010",
        "payload": payload or {"path": "/tmp/save_path/iter_0000010", "file_count": 137,
                               "total_bytes": 140445001728},
    }


def asset_record(*, node_id: str, path: str, seq: int = 1, size_bytes: int = 140445001728,
                 step: int = 10, kind: str = "checkpoint.dcp", file_count: int = 137,
                 manifest: dict | None = None, completeness: dict | None = None) -> dict:
    manifest = manifest if manifest is not None else {
        "file_count": file_count, "total_bytes": size_bytes, "manifest_sha256": "b" * 64}
    return {
        "type": "asset.register", "record_id": str(uuid.uuid4()), "seq": seq,
        "ts": R.iso_from_ms(R.now_ms()), "ts_unix_ms": R.now_ms(), "mono_ns": seq * 1000,
        "stream": "asset", "asset_id": str(uuid.uuid4()), "kind": kind,
        "name": f"iter_{step:07d}", "step": step, "path": path,
        "location": {"node_id": node_id, "storage": "container-local-disk", "fstype": "overlay"},
        "size_bytes": size_bytes, "unique_bytes": size_bytes, "dedup_ratio": 0.0,
        "file_count": file_count, "largest_file_bytes": 287000000,
        "manifest_sha256": "b" * 64, "format": "dcp", "keep": True,
        "manifest": manifest,
        "completeness": completeness,
        "model_ref": {"family": "Qwen3.6-35B-A3B", "params_b": 35.0},
        "tags": {"milestone": "true"},
    }


def send_batch(client: TestClient, token: str, run_id: str, env: dict):
    return client.post(f"/api/v1/runs/{run_id}/batches", json=env, headers=auth(token))
