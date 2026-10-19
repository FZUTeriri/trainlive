"""与 `server-core` **真实返回形状**的对接测试。

背景：`server/app/db/queries.py`（server-core 实现）的实际键名与契约文档的"理想形态"有若干差异
（例如列表行用 `last_loss` 而不是 `latest_metrics`、容量在独立的 `store.archive_usage()`、
增量指标的 `metrics` 是 `[{stream, series:[...]}]`、系统快照按 `nodes` 分组并嵌在 `doc` 里）。
页面必须能吃下**真形状**，否则上线后会出现"字段全是 —"或"曲线不动"的静默故障。

这里的数据结构是照着 `queries.py` 的 `_run_brief / _asset_out / _dataset_out / _job_out /
get_stats / archive_usage / get_run_incremental / get_run_system / list_nodes / get_run_hw_latest`
逐个字段抄下来的。
"""

from __future__ import annotations

import json
import re

from fakes import T0, T_HW2, T_LAST_SEEN, T_STEP3, make_cards, make_dataset

CORE_STATS_TEMPLATE = {
    "window": "24h",
    "batches": 1440,
    "records": 288000,
    "records_applied": 287900,
    "records_rejected": 100,
    "replay_batches": 2,
    "duplicate_batch_ids": 6,
    "runs_started": 3,
    "runs_running": 2,
    "client_dropped_records": 0,
    "db_size_bytes": 1073741824,
    "series": [{"bucket_unix_ms": T_LAST_SEEN - 3600_000, "batches": 60, "records_applied": 12000}],
}


def core_stats() -> dict:
    """`get_stats()` 真形状 —— 窗口起点相对当前时刻，保证速率断言稳定。"""
    from fakes import now_ms

    return dict(CORE_STATS_TEMPLATE, since_unix_ms=now_ms() - 86400_000)

CORE_ARCHIVE_USAGE = {
    "root": "/share/users/liangzhu/trainlive-archive",
    "quota_bytes": 1099511627776,
    "fs_total_bytes": 6597069766656,
    "fs_free_bytes": 1539000000000,
    "fs_used_bytes": 5058069766656,
    "archived_bytes": 412000000000,
    "used_ratio": 0.3747,
    "fs_used_ratio": 0.7667,
}

CORE_RUN_ROW = {
    "run_id": "01J8ZQ7K3M9WQ2V0",
    "client_run_id": "qwen36-35b-verify-20261008-003101",
    "project": "qwen3.6-35b-verify",
    "run_name": "qwen36-35b-verify-20261008",
    "status": "running",
    "status_raw": "running",
    "provisional": False,
    "node_id": "cp0",
    "nodes": [{"node_id": "cp0", "role": "trainer", "hostname": "cp0-train-01", "world_size": 8}],
    "started_at": "2026-10-07T15:31:01Z",
    "started_at_unix_ms": T0,
    "finished_at": None,
    "finished_at_unix_ms": None,
    "last_heartbeat_unix_ms": T_LAST_SEEN,
    "duration_s": None,
    "last_step": 137,
    "total_steps": 5000,
    "last_loss": 0.8421,
    "best_val_loss": None,
    "tags": {"user": "liangzhu"},
    "counters": {
        "records_sent_total": 8123,
        "records_dropped_total": 0,
        "batches_replayed_total": 2,
        "parse_miss_total": 0,
        "npu_sample_fail_total": 0,
        "http_fail_total": 0,
        "last_http_ok_unix_ms": T_LAST_SEEN,
        "expected_missing": {"metrics": 7, "hw": 3},  # §2.10：缺口放在 counters 里
    },
    "progress_pct": None,  # server-core 的 brief 会算；置 None 验证我的兜底
}

CORE_GET_RUN = dict(
    CORE_RUN_ROW,
    launcher={"script_path": "/x/finetune.sh", "log_path": "logs/train.log", "command": "torchrun ..."},
    framework={"name": "MindSpeed-MM", "parallel": "FSDP"},
    config={
        "path": "examples/qwen3_6/qwen3_6_35B_verify_config.yaml",
        "sha256": "1ab3c4d5e6f7",
        "key_params": {"lr": 1e-5, "train_iters": 5000, "val_interval": 0},
    },
    expected={"total_steps": 5000},
    final={},
    summary={},
    latest_hw={"nodes": {"cp0": {"node_id": "cp0", "ts_unix_ms": T_HW2, "age_s": 4.2, "interval_s": 5.0,
                                 "partial": False, "card_count": 8, "cards": make_cards(8),
                                 "host": {"cpu_util_pct": 41.2}, "avg_util_pct": 86.5}}},
    asset_summary={"count": 1, "total_bytes": 140445001728, "archived_count": 0},
    dataset_refs=[],
    eta_s=98400.0,
    finish_count=0,
)

CORE_METRICS = {
    "run_id": "01J8ZQ7K3M9WQ2V0",
    "streams": {
        "train": [
            {"metric": "train/grad_norm", "unit": "", "points": [[1, 2.31, T0 + 1000]], "n_total": 1},
            {"metric": "train/loss", "unit": "", "points": [[1, 1.141715, T0 + 1000], [2, 0.965545, T0 + 46200]], "n_total": 2},
        ]
    },
    "decimation": {"mode": "minmax", "bucket": 1, "returned": 3, "total": 3},
}

CORE_INCREMENTAL = {
    "next_seq": 4211,
    "server_ts_unix_ms": T_LAST_SEEN,
    "metrics": [
        {
            "stream": "train",
            "series": [
                {"metric": "train/loss", "unit": "", "points": [[138, 0.8341, T_LAST_SEEN]]},
                {"metric": "train/lr", "unit": "", "points": [[138, 9.1e-06, T_LAST_SEEN]]},
            ],
        }
    ],
    "metrics_seq_max": 4211,
    "events": [],
    "hw_latest": {"nodes": {"cp0": {"node_id": "cp0", "ts_unix_ms": T_HW2, "age_s": 3.0,
                                    "interval_s": 5.0, "partial": False, "card_count": 8,
                                    "cards": make_cards(8), "host": {}, "avg_util_pct": 85.0}}},
    "run": {"status": "running", "last_step": 138, "total_steps": 5000, "counters": {"records_sent_total": 8130},
            "last_heartbeat_unix_ms": T_LAST_SEEN, "finished_at_unix_ms": None},
}

CORE_SYSTEM = {
    "run_id": "01J8ZQ7K3M9WQ2V0",
    "nodes": {
        "cp0": {
            "node_id": "cp0",
            "snapshot_id": "snap-1",
            "ts": "2026-10-07T15:31:02Z",
            "ts_unix_ms": T0 + 1500,
            "doc": {
                "host": {"hostname": "cp0-train-01", "os": "openEuler 24.03", "cpu_model": "Kunpeng-920",
                         "cpu_cores": 128, "mem_total_mb": 524288, "timezone": "UTC", "containerized": True},
                "accelerator": {"vendor": "Huawei", "model": "Ascend 910B4", "count": 8, "hbm_total_mb_per_card": 32768},
                "software": {"driver_version": "24.1.rc3", "cann_version": "9.1.0", "python": "3.11.15", "torch": "2.7.1"},
                "nics": [{"name": "eth0", "mtu": 1500, "ipv4": ["10.254.83.235/32"], "role": "data"}],
                "mounts": [{"path": "/home", "fstype": "overlay", "size_bytes": 4398046511104, "free_bytes": 2199023255552}],
                "topology": {"nodes": 1, "cards_per_node": 8, "rank_map": []},
                "collection": {"duration_ms": 312, "warnings": ["npu-smi info -t board 超时(2s)，driver_version 置 null"]},
            },
        }
    },
}

CORE_NODES = [
    {
        "node_id": "cp0",
        "hostname": "cp0-train-01",
        "pod_ip": "10.254.83.235",
        "online": True,
        "last_seen_ms": T_LAST_SEEN,
        "npu_model": "Ascend 910B4",
        "npu_count": 8,
        "driver_version": "24.1.rc3",
        "cann_version": "9.1.0",
        "host": {"hostname": "cp0-train-01"},
        "hw_samples": 645,
        "tags": {},
        "sys_snapshot": {"mounts": [{"path": "/home", "fstype": "overlay", "size_bytes": 4398046511104,
                                     "free_bytes": 2199023255552}]},
    }
]

CORE_ASSET = {
    "asset_id": "2a3b4c5d6e7f48099a1b2c3d4e5f6a7b",
    "run_id": "01J8ZQ7K3M9WQ2V0",
    "node_id": "cp0",
    "kind": "checkpoint.dcp",
    "name": "iter_0000010",
    "step": 10,
    "path": "/home/finetune_qwen3_6_35B/MindSpeed-MM/save_path/iter_0000010",
    "location": {"node_id": "cp0", "storage": "container-local-disk"},
    "size_bytes": 140445001728,
    "unique_bytes": 40000000000,
    "dedup_ratio": 0.71,
    "file_count": 137,
    "largest_file_bytes": 2147483648,
    "manifest_sha256": "77aa1b2c3d4e",
    "manifest_ref": "blob:9c8d",
    "manifest": None,
    "completeness": {"complete": True, "checkpointed_iteration": 10, "shards": 128},
    "incomplete": False,
    "format": "dcp",
    "keep": True,
    "archive": {"state": "none", "target_path": None, "job_id": None},
    "model_ref": {"family": "Qwen3.6-35B-A3B", "params_b": 35.0},
    "tags": {"milestone": "true"},
    "created_at": "2026-10-07T15:32:32Z",
    "created_at_unix_ms": T_STEP3,
    "updated_at_unix_ms": T_STEP3,
}

CORE_JOB = {
    "job_id": "aj-01J8ZQ",
    "asset_id": "2a3b4c5d6e7f48099a1b2c3d4e5f6a7b",
    "asset_name": "iter_0000010",
    "state": "running",
    "method": "push-upload",
    "source_path": "/home/.../iter_0000010",
    "target_root": "/share/users/liangzhu/trainlive-archive/artifacts",
    "target_path": "/share/.../iter_0000010",
    "delete_source": False,
    "verify_mode": "manifest",
    "bytes_total": 140445001728,
    "bytes_done": 30000000000,
    "unique_bytes": 40000000000,
    "files_total": 137,
    "files_done": 32,
    "rate_bps": 52428800.0,
    "eta_s": 2100.0,
    "dedup_ratio": 0.71,
    "precheck": {"ok": True, "target_free_bytes": 1539000000000, "needed_bytes": 140445001728},
    "error": None,
    "log_tail": ["chunk 32 ok"],
    "cancel_requested": False,
    "created_at": "2026-10-07T15:33:00Z",
    "created_at_unix_ms": T_STEP3,
    "progress_pct": 21.36,
}


def core_seed() -> dict:
    """server-core `queries.py` 的真实返回形状。"""
    ds = make_dataset()
    ds["tags"] = {"mock": True, "verify": "yes"}  # DB 的 JSONB 列是 dict
    ds["run_refs"] = ["01J8ZQ7K3M9WQ2V0"]
    return {
        "list_projects": [{"project": "qwen3.6-35b-verify", "run_count": 3, "last_activity_unix_ms": T_LAST_SEEN,
                           "last_activity": "2026-10-07T15:36:01Z"}],
        "list_runs": {"runs": [CORE_RUN_ROW], "next_cursor": None, "total_estimate": 1},
        "get_run": CORE_GET_RUN,
        "get_run_metrics": CORE_METRICS,
        "get_run_events": {"events": [], "next_cursor": None},
        "get_run_hw_latest": CORE_GET_RUN["latest_hw"],
        "get_run_hw": {
            "run_id": "01J8ZQ7K3M9WQ2V0",
            "bucket_s": "raw",
            "interval_s": 5.0,
            "cards": [0, 1, 2, 3, 4, 5, 6, 7],
            "nodes": {
                "cp0": {
                    "node_id": "cp0",
                    "interval_s": 5.0,
                    "cards": [0, 1],
                    "series": [
                        {"card": 0, "metric": "util_pct", "points": [[T_HW2 - 5000, 88], [T_HW2, 90]]},
                        {"card": 1, "metric": "util_pct", "points": [[T_HW2 - 5000, 87], [T_HW2, 89]]},
                    ],
                    "aggregate": [{"metric": "avg/util_pct", "points": [[T_HW2, 89.5]]}],
                }
            },
            "gaps": [{"node_id": "cp0", "from_ts": "2026-10-07T15:31:23Z", "from_ts_unix_ms": T_HW2 - 60000,
                      "to_ts": "2026-10-07T15:32:23Z", "to_ts_unix_ms": T_HW2, "missing_samples": 12}],
        },
        "get_run_system": CORE_SYSTEM,
        "get_run_config_raw": "train_iters: 5000\nval_interval: 0\n",
        "get_run_assets": [CORE_ASSET],
        "get_run_incremental": CORE_INCREMENTAL,
        "list_nodes": CORE_NODES,
        "list_nodes_hw_latest": CORE_GET_RUN["latest_hw"],
        "list_assets": {"assets": [CORE_ASSET], "next_cursor": None},
        "list_datasets": {"datasets": [ds], "next_cursor": None},
        "get_dataset": ds,
        "list_archive_jobs": {"jobs": [CORE_JOB], "next_cursor": None, "usage": CORE_ARCHIVE_USAGE},
        "get_archive_job": CORE_JOB,
        "get_stats": core_stats(),
        "archive_usage": CORE_ARCHIVE_USAGE,
        "create_archive_job": dict(CORE_JOB, state="queued", bytes_done=0, files_done=0),
    }


def install(seeded, **overrides):
    data = core_seed()
    data.update(overrides)
    return seeded(**data)


# --------------------------------------------------------------------------- #
# 断言：真形状必须被正确渲染
# --------------------------------------------------------------------------- #

import pytest  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture()
def core_client(seeded):
    """装配 server-core 真实形状的假 store 的页面 app。"""
    import app.pages as pages

    seeded(**core_seed())
    app = FastAPI()
    app.include_router(pages.router)
    with TestClient(app) as client:
        yield client
    pages._ENV = None


def test_run_list_shows_real_loss_and_gap_counters(core_client):
    html = core_client.get("/runs").text
    assert "0.8421" in html, "列表页必须显示 `last_loss`（server-core 的列名）"
    # counters.expected_missing = {metrics:7, hw:3} ⇒ 缺口 10 点，必须体现在采集健康里
    assert "缺口 10 点" in html, "行内 tooltip 必须显示缺口数"
    assert "（缺 10）" in html
    assert "有轻微丢点" in html  # 10/8133 < 1% ⇒ 黄


def test_stats_shape_converted_to_rates_and_usage(core_client):
    html = core_client.get("/").text
    # 1440 批 / 24h ⇒ 1.0 批/分钟；288000 记录 / 86400 s ⇒ 3.3 条/s
    assert "1.0" in html and "批/分钟" in html
    assert "3.3" in html
    # 容量水位来自 store.archive_usage()：archived/quota = 37.47% ⇒ 37.5%
    assert "37.5%" in html
    assert "383.70 GB" in html  # 412000000000 B
    assert "1.00 TB" in html


def test_incremental_series_shape_is_flattened(core_client):
    body = core_client.get("/fragments/runs/01J8ZQ7K3M9WQ2V0/incremental").json()
    assert body["next_seq"] == 4211
    got = {(m["stream"], m["metric"], m["step"], m["value"]) for m in body["metrics"]}
    assert ("train", "train/loss", 138, 0.8341) in got, f"增量指标未被展开：{got}"
    assert ("train", "train/lr", 138, 9.1e-06) in got
    assert body["run"]["last_step"] == 138
    # 逐卡数据要原样带给前端（卡数变长）
    assert len(body["hw_latest"]["nodes"][0]["cards"]) == 8


def test_system_snapshot_grouped_by_nodes_renders(core_client):
    html = core_client.get("/runs/01J8ZQ7K3M9WQ2V0").text
    assert "Ascend 910B4" in html, "系统快照（嵌在 nodes[*].doc 里）未被识别"
    assert "9.1.0" in html  # CANN
    assert "npu-smi info -t board 超时" in html  # 采集告警
    assert "暂无系统快照" not in html


def test_asset_and_job_shapes_render(core_client):
    run_html = core_client.get("/runs/01J8ZQ7K3M9WQ2V0").text
    models_html = core_client.get("/models").text
    assert "130.80 GB" in run_html
    assert "21.4%" in models_html  # 进度条百分比（bytes_done/bytes_total）
    assert "传输中" in models_html


def test_asset_completeness_is_visible_when_incomplete(core_client, seeded):
    """F13：`completeness.complete == false` 的资产必须显式标注（否则可能搬走半个 checkpoint）。"""
    asset = dict(CORE_ASSET)
    asset["completeness"] = {"complete": False, "reason": "分片缺失 12/128"}
    asset["incomplete"] = True
    data = core_seed()
    data["get_run_assets"] = [asset]
    data["list_assets"] = {"assets": [asset], "next_cursor": None}
    seeded(**data)
    import app.pages as pages

    app = FastAPI()
    app.include_router(pages.router)
    with TestClient(app) as client:
        html = client.get("/runs/01J8ZQ7K3M9WQ2V0").text
    pages._ENV = None
    assert "未写完 · 不可归档" in html, "F13：未写完的 checkpoint 必须显式禁止归档"


def test_dataset_dict_tags_render(core_client):
    html = core_client.get("/datasets").text
    assert "mock" in html
    assert "verify=yes" in html, "JSONB 是 dict 的 tags 也要能显示"


def test_json_embedded_payload_parses_with_core_shapes(core_client):
    html = core_client.get("/runs/01J8ZQ7K3M9WQ2V0").text
    start = html.index('id="tl-metrics-init"')
    start = html.index(">", start) + 1
    end = html.index("</script>", start)
    payload = json.loads(html[start:end])
    metrics = payload["metrics"] if "metrics" in payload else payload
    names = [s["metric"] for s in metrics["streams"]["train"]]
    assert names == ["train/loss", "train/grad_norm"], f"曲线顺序应为固定优先级：{names}"


# --------------------------------------------------------------------------- #
# Lead 裁决 ①：列表页"卡利用率"列（`latest_util_pct`）
#   - 有值 ⇒ 显示真实百分比
#   - 为 null（采集不到 / 服务端尚未追加）⇒ 显示 `—`，**绝不显示 0.0%**
# --------------------------------------------------------------------------- #


def _client_with(seeded, **overrides):
    """用给定的 store 返回装配一个页面 client（with 语句使用）。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import app.pages as pages

    data = core_seed()
    data.update(overrides)
    seeded(**data)
    app = FastAPI()
    app.include_router(pages.router)
    return TestClient(app)


_HW_CELL = re.compile(r'<span class="hw-avg num"[^>]*>\s*([^<]*?)\s*</span>')


def test_list_card_utilization_shows_real_value(seeded):
    row = dict(CORE_RUN_ROW, latest_util_pct=86.5)
    with _client_with(seeded, list_runs={"runs": [row], "next_cursor": None, "total_estimate": 1}) as client:
        html = client.get("/runs").text
    cell = _HW_CELL.search(html)
    assert cell, "列表页缺少卡利用率单元格"
    assert cell.group(1) == "86.5%", f"卡利用率应显示真实值，实际 {cell.group(1)!r}"


def test_list_card_utilization_null_shows_dash_not_zero(seeded):
    """采集不到时（`latest_util_pct: null`）必须显示 `—` —— 0% 是假数据。"""
    row = dict(CORE_RUN_ROW, latest_util_pct=None)
    with _client_with(seeded, list_runs={"runs": [row], "next_cursor": None, "total_estimate": 1}) as client:
        html = client.get("/runs").text
    cell = _HW_CELL.search(html)
    assert cell, "列表页缺少卡利用率单元格"
    assert cell.group(1) == "—", f"null 必须显示 —，实际 {cell.group(1)!r}"
    assert "0.0%" not in cell.group(1)


def test_list_card_utilization_falls_back_to_latest_hw_aggregate(seeded):
    """服务端尚未追加 `latest_util_pct` 时，退回 `latest_hw.avg_util_pct`（get_run 的形态）。"""
    row = dict(CORE_RUN_ROW)
    row.pop("latest_util_pct", None)
    row["latest_hw"] = {"nodes": {"cp0": {"node_id": "cp0", "cards": make_cards(8), "age_s": 4.2, "interval_s": 5.0}}}
    with _client_with(seeded, list_runs={"runs": [row], "next_cursor": None, "total_estimate": 1}) as client:
        html = client.get("/runs").text
    cell = _HW_CELL.search(html)
    assert cell and cell.group(1).endswith("%"), f"应能从 latest_hw 聚合出利用率，实际 {cell.group(1)!r}"


# --------------------------------------------------------------------------- #
# record-design 2026-10-08 的"形状已稳定"实测样本（Q1/Q2/Q9/Q10/Q12/Q13/M2-M9）
#   —— 这些字段现在**恒存在**，页面用它们时可以放心消费；
#      但仍为 null 的字段（latest_util_pct / last_step / disk.free_bytes …）必须显示 —
# --------------------------------------------------------------------------- #

STABLE_RUN_ROW = {
    "run_id": "stable-0001",
    "run_name": "stable-smoke",
    "project": "default",
    "status": "running",
    "duration_s": 0.013,
    "eta_s": 0.0,
    "latest_util_pct": None,
    "last_step": 1,
    "total_steps": 30,
    "last_loss": 1.141715,
    "best_val_loss": None,
    "nodes": [{"node_id": "cp0", "world_size": 8, "role": "trainer"}],
    "counters": {
        "batches_total": 1,
        "records_applied": 1,
        "expected_missing": {},
        "missing_total": 0,
        "dropped_total": 0,
        "parse_miss_total": 0,
    },
    "health": {"label": "ok", "missing_total": 0, "dropped_total": 0, "parse_miss_total": 0, "lost": 0, "loss_ratio": 0.0},
}

STABLE_ASSET = {
    "asset_id": "stable-asset-1",
    "run_id": "stable-0001",
    "kind": "checkpoint.dcp",
    "name": "iter_0000010",
    "step": 10,
    "path": "/home/finetune_qwen3_6_35B/MindSpeed-MM/save_path/iter_0000010",
    "size_bytes": 140445001728,
    "unique_bytes": 40000000000,
    "file_count": 137,
    "largest_file_bytes": 2147483648,
    "shard_count": 128,
    "shard_expected": 128,
    "checkpointed_iteration": 10,
    "complete": True,
    "format": "dcp",
    "keep": True,
    "archive": {"state": "none"},
    "model_ref": {"family": "Qwen3.6-35B-A3B"},
    "created_at_unix_ms": T_STEP3,
}

STABLE_NODE_NO_HW = {
    "node_id": "cp0",
    "hostname": "cp0-train-01",
    "online": True,
    "last_seen_ms": T_LAST_SEEN,
    "npu_model": "Ascend 910B4",
    "npu_count": 8,
    "driver_version": "24.1.rc3",
    "cann_version": "9.1.0",
    "has_hw": False,
    "avg_util_pct": 0,          # ⚠️ 没采样时服务端给 0，但 has_hw=false ⇒ 必须显示 —
    "avg_hbm_pct": 0,
    "disk": {"free_bytes": None, "total_bytes": None},
    "host": {"cpu_util_pct": None, "mem_used_pct": None},
}

STABLE_JOB = {
    "job_id": "aj-stable",
    "asset_id": "stable-asset-1",
    "asset_name": "iter_0000010",
    "state": "running",
    "bytes_done": 0,
    "bytes_total": 140445001728,
    "rate_bps": 0.0,
    "eta_s": 0,
    "files_done": 0,
    "files_total": 137,
    "unique_bytes": 0,
    "pct": 0.0,
    "dedup_ratio": 0.0,
    "current_file": "iter_0000010/__0_0.distcp",
    "log_tail": [],
}


def stable_seed() -> dict:
    data = core_seed()
    data.update(
        {
            "list_runs": {"runs": [STABLE_RUN_ROW], "next_cursor": None, "total_estimate": 1},
            "get_run": dict(STABLE_RUN_ROW, config={"key_params": {"val_interval": 0, "train_iters": 30}}),
            "get_run_assets": [STABLE_ASSET],
            "list_assets": {"assets": [STABLE_ASSET], "next_cursor": None},
            "list_nodes": [STABLE_NODE_NO_HW],
            "list_nodes_hw_latest": {},
            "get_run_hw_latest": None,
            "list_archive_jobs": {"jobs": [STABLE_JOB], "next_cursor": None, "usage": CORE_ARCHIVE_USAGE},
            "get_archive_job": STABLE_JOB,
            "get_run_incremental": {
                "next_seq": 5,
                "server_ts_unix_ms": T_LAST_SEEN,
                "metrics": [{"stream": "train", "series": [{"metric": "train/loss", "unit": "", "points": [[2, 0.96, T_LAST_SEEN]]}]}],
                "events": [],
                "hw_latest": {},
                "assets": [],
                "run": {
                    "status": "running",
                    "last_step": 2,
                    "total_steps": 30,
                    "counters": {"batches_total": 2, "records_applied": 2, "expected_missing": {},
                                 "missing_total": 0, "dropped_total": 0, "parse_miss_total": 0},
                },
            },
        }
    )
    return data


@pytest.fixture()
def stable_client(seeded):
    import app.pages as pages

    seeded(**stable_seed())
    app = FastAPI()
    app.include_router(pages.router)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client
    pages._ENV = None


def test_stable_server_health_object_is_authoritative(stable_client):
    """服务端 health{label:ok} 优先于本地推算（两条口径不许打架）。"""
    html = stable_client.get("/runs").text
    assert "采集正常" in html
    assert "无采集计数" not in html


def test_stable_server_health_warn_and_bad_mapping(seeded):
    for label, expect in (("warn", "有轻微丢点"), ("bad", "采集异常")):
        row = dict(STABLE_RUN_ROW, health={"label": label, "missing_total": 12, "lost": 12, "loss_ratio": 0.02})
        data = stable_seed()
        data["list_runs"] = {"runs": [row], "next_cursor": None, "total_estimate": 1}
        seeded(**data)
        import app.pages as pages

        app = FastAPI()
        app.include_router(pages.router)
        with TestClient(app, raise_server_exceptions=False) as client:
            html = client.get("/runs").text
        pages._ENV = None
        assert expect in html, f"health.label={label} 应显示「{expect}」"
        assert "缺口 12 点" in html


def test_stable_latest_util_pct_null_shows_dash(stable_client):
    """无 hw ⇒ latest_util_pct=null ⇒ 显示 —（不是 0.0%）。"""
    html = stable_client.get("/runs").text
    cell = _HW_CELL.search(html)
    assert cell and cell.group(1) == "—", f"实际 {cell.group(1) if cell else None!r}"


def test_stable_asset_flattened_completeness_renders(stable_client):
    """Q10 展平字段（complete/shard_count/shard_expected/checkpointed_iteration）不再 Undefined。"""
    html = stable_client.get("/runs/stable-0001").text
    assert "已写完" in html
    assert "128 分片" in html
    assert "175aa" not in html  # 没有 Undefined 泄漏


def test_stable_asset_flattened_incomplete_blocks_archive(seeded):
    asset = dict(STABLE_ASSET, complete=False, shard_count=116, shard_expected=128)
    data = stable_seed()
    data["get_run_assets"] = [asset]
    data["list_assets"] = {"assets": [asset], "next_cursor": None}
    seeded(**data)
    import app.pages as pages

    app = FastAPI()
    app.include_router(pages.router)
    with TestClient(app, raise_server_exceptions=False) as client:
        html = client.get("/models").text
    pages._ENV = None
    assert "未写完 · 不可归档" in html


def test_stable_node_has_hw_false_never_shows_zero_util(stable_client):
    """`has_hw=false` + `avg_util_pct=0` ⇒ 不显示 0%（0% 是假数据）。

    断言原先打在已移除的 `/hardware` 整页上；卡矩阵模板本身仍在
    （run_detail 内嵌用它），故改测 `/fragments/hw-matrix`，覆盖不丢。
    """
    html = stable_client.get("/fragments/hw-matrix").text
    assert "暂无硬件采样数据" in html
    assert "0.0%" not in html, "没有采样时不得显示 0.0%"


def test_stable_node_has_hw_true_shows_value(seeded):
    """有采样 ⇒ 卡矩阵显示真实数值（而不是空态）。

    原断言打在已移除的 `/hardware` 整页上。注意两者的**取数口径不同**：
    旧页读 `list_nodes` 里的 `avg_util_pct`；卡矩阵片段读 `hw_latest` 的**逐卡**数据
    并自行求均值（`norm_hw_latest` 里 `avg_util_pct = _avg(cards.util_pct)`）。
    所以这里改成喂逐卡数据，断言的仍是同一件事：**有数据就显示数值，不显示空态**。
    """
    node = dict(STABLE_NODE_NO_HW, has_hw=True, avg_util_pct=86.5, avg_hbm_pct=84.2)
    cards = [
        {"card_id": i, "util_pct": 86.5, "hbm_used_pct": 84.2,
         "temp_celsius": 47.0, "power_watts": 150.0}
        for i in range(8)
    ]
    data = stable_seed()
    data["list_nodes"] = [node]
    data["list_nodes_hw_latest"] = {
        "cp0": {"node_id": "cp0", "age_s": 1.0, "interval_s": 5.0, "cards": cards, "host": {}}
    }
    seeded(**data)
    import app.pages as pages

    app = FastAPI()
    app.include_router(pages.router)
    with TestClient(app, raise_server_exceptions=False) as client:
        html = client.get("/fragments/hw-matrix").text
    pages._ENV = None
    assert "暂无硬件采样数据" not in html, "有采样时不应显示空态"
    assert "86.5%" in html and "84.2%" in html


def test_stable_counters_aliases_reduce_gap_count(seeded):
    """`dropped_total`（服务端归一后的名字）与旧名 `records_dropped_total` 都要认。"""
    row = dict(STABLE_RUN_ROW)
    row.pop("health")
    row["counters"] = {"batches_total": 1, "records_applied": 1, "dropped_total": 5, "parse_miss_total": 0}
    data = stable_seed()
    data["list_runs"] = {"runs": [row], "next_cursor": None, "total_estimate": 1}
    seeded(**data)
    import app.pages as pages

    app = FastAPI()
    app.include_router(pages.router)
    with TestClient(app, raise_server_exceptions=False) as client:
        html = client.get("/runs").text
    pages._ENV = None
    assert "丢 5" in html or "丢弃 5" in html, "dropped_total 未被计入"


def test_stable_incremental_counters_normalized(seeded):
    """Q9 的 run.counters 走同一份归一（此前是原始 JSONB，同样会缺键）。"""
    data = stable_seed()
    seeded(**data)
    import app.pages as pages

    app = FastAPI()
    app.include_router(pages.router)
    with TestClient(app, raise_server_exceptions=False) as client:
        body = client.get("/fragments/runs/stable-0001/incremental?since_seq=0").json()
    pages._ENV = None
    counters = body["run"]["counters"]
    for key in ("records_sent_total", "records_dropped_total", "parse_miss_total", "http_fail_total", "last_http_ok_unix_ms"):
        assert key in counters, f"增量里的 counters 缺少归一键 {key}"
    assert body["run"]["health"]["label"] == "采集正常"


def test_stable_zone_all_pages_render(stable_client):
    for path in ("/", "/runs", "/runs/stable-0001", "/models", "/datasets"):
        response = stable_client.get(path)
        assert response.status_code == 200, f"{path} ⇒ {response.status_code}"
