"""web-ui 测试用的假数据与假 store。

设计要点：
* **假 store 记录被访问的函数名** —— 用来断言 `pages.py` 只调用契约 §3 冻结的函数；
* 所有假数据都按契约文档里的真实字段命名（Q1–Q15 / 记录 schema），
  因此"模板能渲染"等价于"契约形状能渲染"；
* 需要覆盖的边界（4 卡 / 8 卡、val_interval=0、null 字段、缺口）都做成参数。
"""

from __future__ import annotations

import time
import types
from typing import Any, Callable


def now_ms() -> int:
    """当前 UTC 毫秒（与 pages.now_ms 语义一致，供"新鲜度"类断言使用）。"""
    return int(time.time() * 1000)

# 真实量级的时间戳（2026-10-08 前后）
T0 = 1791387061000
T_STEP1 = T0 + 1000
T_STEP2 = T0 + 46200
T_STEP3 = T0 + 91400
T_STEP4 = T0 + 136600
T_HW1 = T0 + 2000
T_HW2 = T0 + 7000
T_LAST_SEEN = T0 + 300000


class FakeStore(types.ModuleType):
    """可编程的假 store：只有显式注册过的函数才存在（其余走"未实现"降级路径）。"""

    def __init__(self) -> None:
        super().__init__("app.store")
        self.calls: list[str] = []  # 记录每一次属性访问（= 页面用到的函数名）
        self._funcs: dict[str, Callable[..., Any]] = {}

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        # 注意：只有"查不到"的属性才会走到这里，因此记录的就是业务函数访问
        self.calls.append(name)
        funcs = self.__dict__.get("_funcs") or {}
        if name not in funcs:
            raise AttributeError(f"fake store 未实现 {name}")
        return funcs[name]

    # ---------------------------------------------------------------- 注册
    def returns(self, name: str, value: Any) -> "FakeStore":
        self._funcs[name] = lambda *a, **k: value
        return self

    def func(self, name: str, fn: Callable[..., Any]) -> "FakeStore":
        self._funcs[name] = fn
        return self

    def raises(self, name: str, exc: Exception) -> "FakeStore":
        def boom(*a: Any, **k: Any) -> Any:
            raise exc

        self._funcs[name] = boom
        return self

    # ---------------------------------------------------------------- 便捷写入
    def seed_all(self, **overrides: Any) -> "FakeStore":
        data = seed_data()
        data.update(overrides)
        for name, value in data.items():
            if callable(value):
                self.func(name, value)
            else:
                self.returns(name, value)
        return self

    def used_functions(self) -> set[str]:
        return set(self.calls)


# --------------------------------------------------------------------------- #
# 假数据构造器
# --------------------------------------------------------------------------- #


def make_cards(count: int, *, null_fields: bool = False) -> list[dict]:
    """逐卡采样。`count` 可变 —— QWEN6 是 4 卡，CP0 是 8 卡（F2：不得硬编码 8）。"""
    cards = []
    for index in range(count):
        card = {
            "card_id": index,
            "npu_id": index,
            "chip_id": 0,
            "health": "OK",
            "bus_id": f"0000:{0x80 + index:02x}:00.0",
            "util_pct": 90 - index,
            "aicore_pct": 88 - index,
            "aivector_pct": 12,
            "hbm_bw_pct": 61 - index,
            "ctrlcpu_pct": 7,
            "hbm_used_mb": 28750.0,
            "hbm_total_mb": 32768.0,
            "hbm_used_pct": 87.7 - index,
            "temp_celsius": 63.0 + index,
            "power_watts": 392.4 - index * 3,
            "freq_mhz": None,
        }
        if null_fields:
            # 采集不到的字段是 null（T3 长尾字段本轮未刷新），**不是 0**
            card["aivector_pct"] = None
            card["ctrlcpu_pct"] = None
            card["power_watts"] = None
        cards.append(card)
    return cards


def make_hw_latest(card_count: int = 8, *, partial: bool = False, null_fields: bool = False) -> dict:
    return {
        "cp0": {
            "node_id": "cp0",
            "hostname": "cp0-train-01",
            "age_s": 4.2,
            "ts_unix_ms": T_HW2,
            "interval_s": 5.0,
            "partial": partial,
            "cards": make_cards(card_count, null_fields=null_fields),
            "host": {
                "cpu_util_pct": 41.2,
                "mem_used_mb": 183500.0,
                "mem_total_mb": 524288.0,
                "mem_used_pct": 35.0,
                "load1": 34.7,
                "local_disk_free_bytes": 2199023255552,
                "local_disk_total_bytes": 4398046511104,
                "buffer_dir_free_bytes": 536870912,
            },
        }
    }


def make_run(*, run_id: str = "01J8ZQ7K3M9WQ2V0", val_interval: Any = 0, status: str = "running", **overrides: Any) -> dict:
    run = {
        "run_id": run_id,
        "run_name": "qwen36-35b-verify-20261008",
        "client_run_id": "qwen36-35b-verify-20261008-003101",
        "project": "qwen3.6-35b-verify",
        "status": status,
        "started_at_unix_ms": T0,
        "last_step": 137,
        "total_steps": 5000,
        "eta_s": 98400.0,
        "nodes": [
            {
                "node_id": "cp0",
                "role": "trainer",
                "hostname": "cp0-train-01",
                "ip": "10.254.83.235",
                "world_size": 8,
                "rank_offset": 0,
            }
        ],
        "counters": {
            "records_sent_total": 8123,
            "records_dropped_total": 0,
            "batches_replayed_total": 2,
            "buffer_backlog_batches": 0,
            "buffer_backlog_bytes": 0,
            "parse_miss_total": 0,
            "npu_sample_fail_total": 0,
            "http_fail_total": 0,
            "last_http_ok_unix_ms": T_LAST_SEEN,
        },
        "expected_missing": {"metrics": 0, "hw": 0},
        "latest_metrics": {"train/loss": 0.8421},
        "config": {
            "path": "examples/qwen3_6/qwen3_6_35B_verify_config.yaml",
            "sha256": "1ab3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d5e6f708192a3b4c5d6e7f8091",
            "size_bytes": 8213,
            "key_params": {
                "lr": 1.0e-05,
                "lr_decay_style": "cosine",
                "train_iters": 5000,
                "val_interval": val_interval,
                "micro_batch_size": 1,
                "save_path": "./save_path",
                "load": "./ckpt/hf_path/Qwen3.6-35B-A3B",
            },
        },
        "expected": {"total_steps": 5000, "hw_interval_s": 5},
        "tags": {"user": "liangzhu", "purpose": "verify"},
        "launcher": {
            "script_path": "/home/finetune_qwen3_6_35B/MindSpeed-MM/finetune.sh",
            "log_path": "logs/train_20261008_003101.log",
            "command": "torchrun --nproc_per_node 8 trainer.py --config examples/qwen3_6/qwen3_6_35B_verify_config.yaml",
            "cwd": "/home/finetune_qwen3_6_35B/MindSpeed-MM",
            "env_redacted": {"WORLD_SIZE": "8", "RANK": "0"},
        },
        "framework": {"name": "MindSpeed-MM", "parallel": "FSDP", "optimizer": "adamw_swap", "save_format": "dcp"},
        "latest_hw": {"avg_util_pct": 86.5, "max_temp_celsius": 70.0},
    }
    run.update(overrides)
    return run


def make_metrics(*, with_val: bool = False, with_gap: bool = True) -> dict:
    train_loss = [
        [1, 1.141715, T_STEP1],
        [2, 0.965545, T_STEP2],
        [3, None if with_gap else 0.72, T_STEP3],  # None ⇒ 缺口（前端必须断线，不插值、不当 0）
        [4, 0.584178, T_STEP4],
    ]
    payload = {
        "streams": {
            "train": [
                {"metric": "train/loss", "unit": "", "points": train_loss},
                {"metric": "train/lr", "unit": "", "points": [[1, 9.5e-06, T_STEP1], [2, 9.4e-06, T_STEP2], [3, 9.3e-06, T_STEP3], [4, 9.2e-06, T_STEP4]]},
                {"metric": "train/grad_norm", "unit": "", "points": [[1, 2.31, T_STEP1], [2, 1.87, T_STEP2], [3, 1.42, T_STEP3], [4, 1.11, T_STEP4]]},
            ]
        },
        "decimation": {"mode": "minmax", "bucket": 1, "returned": 12, "total": 12},
    }
    if with_val:
        payload["streams"]["val"] = [
            {"metric": "val/loss", "unit": "", "points": [[30, 0.0248, T_STEP4 + 1000]]}
        ]
    return payload


def make_hw_series(*, card_count: int = 8, with_gap: bool = True) -> dict:
    series = []
    for index in range(card_count):
        series.append(
            {
                "card": index,
                "metric": "util_pct",
                "points": [[T_HW1, 90 - index], [T_HW2, 92 - index]],
            }
        )
    for index in range(card_count):
        series.append(
            {
                "card": index,
                "metric": "temp_celsius",
                "points": [[T_HW1, 61.0 + index], [T_HW2, 63.0 + index]],
            }
        )
    gaps = (
        [{"from_ts": T_HW1 + 20000, "to_ts": T_HW1 + 80000, "missing_samples": 12, "node_id": "cp0"}]
        if with_gap
        else []
    )
    return {
        "nodes": {
            "cp0": {
                "node_id": "cp0",
                "interval_s": 5.0,
                "partial": False,
                "series": series,
                "aggregate": [
                    {"metric": "avg/util_pct", "points": [[T_HW1, 86.5], [T_HW2, 88.5]]},
                ],
                "gaps": gaps,
            }
        },
        "gaps": gaps,
        "bucket_s": "raw",
    }


def make_events() -> dict:
    return {
        "events": [
            {
                "event_id": "c1d2e3f4",
                "kind": "checkpoint.saved",
                "severity": "info",
                "step": 10,
                "ts_unix_ms": T_STEP3,
                "message": "Saved checkpoint to /home/finetune_qwen3_6_35B/MindSpeed-MM/save_path/iter_0000010",
                "payload": {"path": "/home/.../iter_0000010", "format": "dcp", "file_count": 137, "total_bytes": 140445001728},
            },
            {
                "event_id": "a9b8c7d6",
                "kind": "client.buffer_dropped",
                "severity": "warn",
                "step": None,
                "ts_unix_ms": T_STEP4,
                "message": "缓冲配额触发丢弃",
                "payload": {"stream": "hw", "count": 3, "reason": "quota"},
            },
        ]
    }


def make_system(*, card_count: int = 8) -> dict:
    return {
        "latest": {
            "node_id": "cp0",
            "ts_unix_ms": T0 + 1500,
            "host": {
                "hostname": "cp0-train-01",
                "os": "openEuler 24.03 LTS-SP3",
                "kernel": "5.10.0-216",
                "arch": "aarch64",
                "cpu_model": "Kunpeng-920",
                "cpu_cores": 128,
                "mem_total_mb": 524288,
                "timezone": "UTC",
                "containerized": True,
                "container_id_short": "9f3c2a1b",
            },
            "accelerator": {
                "vendor": "Huawei",
                "model": "Ascend 910B4",
                "soc": "ascend910b",
                "count": card_count,
                "hbm_total_mb_per_card": 32768,
            },
            "software": {
                "driver_version": "24.1.rc3",
                "firmware_version": "7.5.0.1.220",
                "cann_version": "9.1.0",
                "python": "3.11.15",
                "torch": "2.7.1",
                "torch_npu": "2.7.1.post8",
                "mindspeed_mm_commit": None,
            },
            "nics": [{"name": "eth0", "mtu": 1500, "ipv4": ["10.254.83.235/32"], "role": "data"}],
            "mounts": [
                {"path": "/home", "fstype": "overlay", "size_bytes": 4398046511104, "free_bytes": 2199023255552},
            ],
            "topology": {"nodes": 1, "cards_per_node": card_count, "rank_map": [], "parallel": {"ulysses_parallel_size": 1}},
            "collection": {"duration_ms": 312, "warnings": []},
        },
        "history": [],
    }


def make_asset(asset_id: str = "2a3b4c5d6e7f48099a1b2c3d4e5f6a7b", **overrides: Any) -> dict:
    asset = {
        "asset_id": asset_id,
        "kind": "checkpoint.dcp",
        "name": "iter_0000010",
        "step": 10,
        "path": "/home/finetune_qwen3_6_35B/MindSpeed-MM/save_path/iter_0000010",
        "location": {"node_id": "cp0", "storage": "container-local-disk", "fstype": "overlay", "mount_point": "/home"},
        "size_bytes": 140445001728,
        "file_count": 137,
        "largest_file_bytes": 2147483648,
        "manifest_sha256": "77aa1b2c3d4e5f60718293a4b5c6d7e8f9012345678",
        "format": "dcp",
        "created_at_unix_ms": T_STEP3,
        "keep": True,
        "model_ref": {"family": "Qwen3.6-35B-A3B", "params_b": 35.0},
        "archive": {"state": "none", "target_path": None, "job_id": None},
        "tags": {"milestone": "true", "role": "final"},
    }
    asset.update(overrides)
    return asset


def make_archive_job(job_id: str = "aj-01J8ZQ", **overrides: Any) -> dict:
    job = {
        "job_id": job_id,
        "asset_id": "2a3b4c5d6e7f48099a1b2c3d4e5f6a7b",
        "asset_name": "iter_0000010",
        "run_id": "01J8ZQ7K3M9WQ2V0",
        "run_name": "qwen36-35b-verify-20261008",
        "state": "running",
        "bytes_done": 30000000000,
        "bytes_total": 140445001728,
        "rate_bps": 52428800.0,
        "eta_s": 2100.0,
        "files_done": 32,
        "files_total": 137,
        "current_file": "iter_0000010/__32_0.distcp",
        "error": None,
        "target_path": "/share/users/liangzhu/trainlive-archive/artifacts/qwen3.6-35b-verify/iter_0000010",
        "log_tail": ["chunk 32 ok", "chunk 33 start"],
        "created_at_unix_ms": T_STEP4,
        "updated_at_unix_ms": T_LAST_SEEN,
        "precheck": {"target_free_bytes": 1539000000000, "needed_bytes": 140445001728, "ok": True},
    }
    job.update(overrides)
    return job


def make_dataset(dataset_id: str = "3b4c5d6e7f80491a9b2c3d4e5f6a7b8c", **overrides: Any) -> dict:
    ds = {
        "dataset_id": dataset_id,
        "name": "mock_vl_tiny_train",
        "role": "train",
        "format": "json",
        "path": "/home/finetune_qwen3_6_35B/MindSpeed-MM/data/mocked_vl_data_tiny/mock_data_pic_num_1_textlen_64.json",
        "location": {"node_id": "cp0", "storage": "container-local-disk"},
        "file_count": 1,
        "size_bytes": 483120,
        "sha256": "5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b",
        "num_samples": 64,
        "num_tokens": None,
        "schema": {
            "format": "mllm-chat-jsonl-in-json",
            "fields": [
                {"name": "images", "type": "array<string>", "desc": "图片相对路径列表"},
                {"name": "messages", "type": "array<object>", "desc": "[{role, content}]"},
            ],
        },
        "meta": {"split": "train", "language": "zh", "license": None, "source": "generated-mock", "cutoff_len": 512},
        "tags": ["mock", "verify"],
        "previewable": True,
        "run_refs": ["01J8ZQ7K3M9WQ2V0"],
    }
    ds.update(overrides)
    return ds


def make_node(node_id: str = "cp0", *, card_count: int = 8, online: bool = True) -> dict:
    return {
        "node_id": node_id,
        "hostname": f"{node_id}-train-01",
        "ip": "10.254.83.235",
        "online": online,
        "last_seen_ms": T_LAST_SEEN,
        "npu": {"model": "Ascend 910B4", "count": card_count},
        "driver_version": "24.1.rc3",
        "cann_version": "9.1.0",
        "disk": {"path": "/", "free_bytes": 2199023255552, "total_bytes": 4398046511104},
        "hw_interval_s": 5.0,
        "expected_missing": {"hw": 0},
    }


def seed_data(**overrides: Any) -> dict:
    """默认的"一切正常"数据集；测试按需覆盖其中几项。"""
    data: dict[str, Any] = {
        "list_projects": [{"project": "qwen3.6-35b-verify", "run_count": 3, "last_activity_unix_ms": T_LAST_SEEN}],
        "list_runs": {
            "runs": [make_run()],
            "next_cursor": None,
            "total_estimate": 1,
        },
        "get_run": make_run(),
        "get_run_metrics": make_metrics(),
        "get_run_events": make_events(),
        "get_run_hw_latest": make_hw_latest(8),
        "get_run_hw": make_hw_series(card_count=8),
        "get_run_system": make_system(),
        "get_run_config_raw": "train_iters: 5000\nlr: 1.0e-05\nval_interval: 0\nsave_interval: 10\n",
        "get_run_assets": {"assets": [make_asset()]},
        "get_run_incremental": {
            "next_seq": 412,
            "server_ts_unix_ms": T_LAST_SEEN,
            "run": {"status": "running", "last_step": 138, "total_steps": 5000, "eta_s": 98000.0, "counters": {"records_sent_total": 8130}},
            "metrics": [
                {"stream": "train", "metric": "train/loss", "step": 138, "value": 0.8341, "ts_ms": T_LAST_SEEN},
                {"stream": "train", "metric": "train/lr", "step": 138, "value": 9.1e-06, "ts_ms": T_LAST_SEEN},
            ],
            "events": [],
            "hw_latest": make_hw_latest(8),
            "assets": [],
        },
        "list_nodes": [make_node("cp0", card_count=8)],
        "list_nodes_hw_latest": make_hw_latest(8),
        "list_assets": {"assets": [make_asset()]},
        "list_datasets": {"datasets": [make_dataset()], "next_cursor": None},
        "get_dataset": make_dataset(),
        "list_archive_jobs": {"jobs": [make_archive_job()]},
        "get_archive_job": make_archive_job(),
        "get_stats": {
            "window": "24h",
            "runs_running": 2,
            "batches_per_min": 41.2,
            "records_per_s": 320.5,
            "bytes_per_s": 128000.0,
            "duplicate_ratio": 0.002,
            "db_size_bytes": 1073741824,
            "http_4xx": 3,
            "http_5xx": 0,
            "buffer_dropped": 0,
            "share": {
                "path": "/share/users/liangzhu/trainlive-archive",
                "used_bytes": 412000000000,
                "total_bytes": 1099511627776,
                "free_bytes": 687511627776,
                "quota_bytes": 1099511627776,
            },
        },
        "create_archive_job": {"job_id": "aj-new", "state": "queued", "asset_id": "2a3b4c5d6e7f48099a1b2c3d4e5f6a7b", "bytes_done": 0, "bytes_total": 140445001728, "files_done": 0, "files_total": 137},
    }
    data.update(overrides)
    return data
