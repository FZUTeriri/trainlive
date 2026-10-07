#!/usr/bin/env python3
"""
mlflow_trace.py — MindSpeed-MM 训练实时跟踪 sidecar（零侵入，不改框架源码）

设计要点
--------
1. 本进程与训练进程**完全解耦**：训练进程只把 stdout tee 到日志文件，本进程去 tail 该文件。
   本进程崩溃/退出/网络不通，训练**不受任何影响**（AGENTS.md 红线 4）。
2. 指标来源两路：
   - 训练指标：解析 MindSpeed-MM 的 `iteration ... | loss: ... | grad norm: ...` 行
     （与 cpu75 scripts/log_training_run.py 的 METRIC_RE 保持同一套正则，便于对照）
   - NPU 指标：调 `npu-smi` 采集利用率/显存/温度/功耗（MLflow 3.16.1 内置 system-metrics
     无 NPU 采集器，必须自采）；支持 4 机 32 卡：`--npu-nodes` 一次采多台并**只报聚合**
3. 所有 MLflow 调用都走 Writer（重试 + 退避 + 待发队列），异常只打印告警，绝不抛出。

v2 加固（T-B，2026-10-06）—— 用户硬性要求 B：8/32 卡 loss 只显示为**一条** metric
--------------------------------------------------------------------------------
* 单序列保证：`--rank-filter 0` 只接受全局 Rank 0 的 metric 行 + 按 step 去重
  → `train/loss` 永远只有一条曲线，不存在 rank 维度分裂。
* NPU 只报聚合：`npu/avg/*` 等聚合 key 默认保留；逐卡 `npu/<id>/*` 默认**关闭**
  （`--npu-per-card` 才打开），避免"8 个 NPU 变 8 条曲线"。
* 4 机 32 卡：`--npu-nodes local,npu5=10.254.65.253,...` 一次采 4 台 32 卡，
  算子全部落在 `npu/avg/*` 上（32 卡合成一条曲线）。
* 健壮性：MLflow 写失败重试 + 指数退避 + 待发队列（断连不丢点）；SIGTERM 优雅收尾
  （summary/artifact/end_run 一定会执行）；修正空转 100% CPU（`--poll-interval` 原未生效）；
  修正 `npu/max/hbm_used_mb` 被 `npu/sum/*` 污染的聚合 bug。
* artifact：config / 启动脚本 / **训练日志（默认上传）** / 指标 CSV / checkpoint 清单+元数据。

用法
----
    python3 mlflow_trace.py \
        --log logs/train_20261005_031426.log \
        --config examples/qwen3_6/qwen3_6_35B_verify_config.yaml \
        --script finetune_qwen3_6_35B_verify.sh \
        --experiment cp0-qwen3.6-35b-verify \
        --run-name qwen36-35b-verify-20261005 \
        --npu-interval 15

离线回放（不连 MLflow、不占 NPU，供 replay_test.py 使用）：
    python3 mlflow_trace.py --log some.log --replay --dry-run --no-npu --json-out out.json

环境变量（必填）：
    MLFLOW_TRACKING_URI      https://172.16.12.75:15000
    MLFLOW_TRACKING_USERNAME liangzhu
    MLFLOW_TRACKING_PASSWORD <密码>

可选：
    MLFLOW_TRACKING_INSECURE_TLS=true   自签证书未进信任库时临时用（仅内网调试）
    MLFLOW_CA_BUNDLE=/path/ca.crt       导入 CA 后用它做严格校验（推荐）
    MLFLOW_TRACE_DEBUG=1                打印详细解析过程
    NPU_SSH_PASSWORD=<节点口令>          4 机 NPU 采集时用（**不落盘**，只经进程环境传递）
    MLFLOW_TRACE_NODE_RANK / NODE_RANK  非 0 时本进程拒绝建 Run（32 卡只允许一个 writer）
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# MLflow 是软依赖：导不进来也要能跑（只告警），保证 sidecar 不因环境问题崩掉
# ---------------------------------------------------------------------------
try:
    import mlflow
    MLFLOW_IMPORT_ERROR: str | None = None
except Exception as exc:  # pragma: no cover
    mlflow = None  # type: ignore[assignment]
    MLFLOW_IMPORT_ERROR = f"{type(exc).__name__}: {exc}"


# 与 cpu75 scripts/log_training_run.py 的 METRIC_RE 同源（宽松版，容忍空格差异）
METRIC_RE = re.compile(
    r"iteration\s+(?P<step>\d+)\s*/\s*(?P<total>\d+)\s*\|"
    r"\s*consumed samples:\s*(?P<samples>\d+)\s*\|"
    r"\s*elapsed time per iteration \(ms\):\s*(?P<elapsed>[0-9.]+)\s*\|"
    r"\s*learning rate:\s*(?P<lr>[0-9.Ee+-]+)\s*\|"
    r"\s*global batch size:\s*(?P<batch>\d+)\s*\|"
    r"\s*loss:\s*(?P<loss>[0-9.Ee+-]+)\s*\|"
    r"\s*grad norm:\s*(?P<grad>[0-9.Ee+-]+)"
)

# [Rank 0 | Local Rank 0] —— 用于 rank 过滤（只有全局 Rank 0 打印 metric 行）
RANK_RE = re.compile(r"\[Rank\s+(?P<rank>\d+)\s*\|\s*Local Rank\s+(?P<local>\d+)\]")

# 保存 checkpoint 的日志行。
# 实测 MindSpeed-MM 的真实落盘日志形如：
#   [Rank 0 | Local Rank 0] ... [mindspeed_mm.fsdp.checkpoint.dcp_checkpointer:48] => Saved checkpoint to /tmp/mltest/save_path/iter_0000003
# 故优先从 "iter_<n>" / "iteration <n>" 中提取；再兜底匹配 "Saving checkpoint at iteration N"。
SAVE_RE = re.compile(
    r"(?:Saved checkpoint to[^\n]{0,200}?iter[_ ]?(?P<iter1>\d+)"
    r"|Saving checkpoint at iteration[^\d]{0,10}(?P<iter2>\d+))",
    re.IGNORECASE,
)
VAL_RE = re.compile(r"validation after iteration\s+(?P<iter>\d+).*?validation loss:\s*(?P<loss>[0-9.Ee+-]+)")

# 训练进程结束标志（tee 之后 wrapper 打印 EXIT_CODE=）
TRAIN_END_RE = re.compile(r"^\s*EXIT_CODE=", re.MULTILINE)

DEBUG = os.environ.get("MLFLOW_TRACE_DEBUG") == "1"

# 训练指标 key（**必须**保持单序列：不含 rank 维度）
TRAIN_METRIC_SUFFIXES = (
    "loss", "learning_rate", "grad_norm", "iteration_time_s",
    "consumed_samples", "global_batch_size",
)


def log(msg: str) -> None:
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[mlflow_trace {ts}] {msg}", flush=True)


def dlog(msg: str) -> None:
    if DEBUG:
        log(f"DEBUG {msg}")


def protected(fn, *args, **kwargs):
    """执行一次 MLflow 调用；任何异常都吞掉并告警（绝不中断训练）。"""
    try:
        return fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - 故意宽catch
        log(f"WARN mlflow 调用失败（已忽略，不影响训练与跟踪进程存活）: {type(exc).__name__}: {exc}")
        return None


# ---------------------------------------------------------------------------
# MLflow Writer：重试 + 指数退避 + 待发队列（断连不丢点）
# ---------------------------------------------------------------------------
class MlflowWriter:
    """把 MLflow 写操作包成「带重试与待发队列」的对象。

    - 单次写失败：重试 max_retries 次（指数退避，封顶 10s）
    - 仍失败：把该 step 的指标放进 pending（按 step 合并，后来者覆盖同 step）
    - 每次成功写之后自动 drain pending
    """

    def __init__(self, mlflow_mod, run, max_retries: int = 3, base_sleep: float = 0.5,
                 pending_limit: int = 2000):
        self.mlflow = mlflow_mod
        self.run = run
        self.run_id = run.info.run_id if run is not None else None
        self.max_retries = max(0, int(max_retries))
        self.base_sleep = max(0.0, float(base_sleep))
        self.pending_limit = pending_limit
        self.pending: dict[int, dict[str, float]] = {}
        self.write_failures = 0
        self.write_ok = 0
        self.tags: dict[str, str] = {}
        self.artifacts: list[tuple[str, str, str]] = []   # (local, artifact_path, why)
        self.ended = False

    # --- 底层：带重试 ---
    def _try(self, what: str, fn) -> bool:
        delay = self.base_sleep
        for attempt in range(self.max_retries + 1):
            try:
                fn()
                self.write_ok += 1
                return True
            except Exception as exc:  # noqa: BLE001
                if attempt < self.max_retries:
                    dlog(f"{what} 第{attempt + 1}次失败（{type(exc).__name__}: {exc}），{delay:.1f}s 后重试")
                    time.sleep(delay)
                    delay = min(delay * 2, 10.0)
                else:
                    self.write_failures += 1
                    log(f"WARN {what} 连续 {self.max_retries + 1} 次失败（已入待发队列）: "
                        f"{type(exc).__name__}: {exc}")
        return False

    def log_metrics(self, metrics: dict[str, float], step: int) -> bool:
        if not metrics:
            return True
        metrics = {k: float(v) for k, v in metrics.items()}
        ok = self._try(f"log_metrics(step={step}, {len(metrics)} 项)",
                       lambda: self.mlflow.log_metrics(metrics, step=int(step)))
        if not ok:
            if len(self.pending) >= self.pending_limit:
                # 丢最老的，避免内存无限增长
                for k in sorted(self.pending)[: max(1, len(self.pending) // 10)]:
                    self.pending.pop(k, None)
            merged = self.pending.setdefault(int(step), {})
            merged.update(metrics)
        else:
            self._drain_pending()
        return ok

    def _drain_pending(self) -> None:
        if not self.pending:
            return
        drained = 0
        for step in sorted(self.pending):
            metrics = self.pending[step]
            try:
                self.mlflow.log_metrics(metrics, step=step)
                self.pending.pop(step, None)
                drained += 1
                self.write_ok += 1
            except Exception:  # noqa: BLE001
                break   # 还不行就留着，下次成功再补
        if drained:
            log(f"已补发 {drained} 个离线 step 的指标（待发队列剩余 {len(self.pending)}）")

    def set_tag(self, key: str, value) -> None:
        self.tags[key] = str(value)
        self._try(f"set_tag({key})", lambda: self.mlflow.set_tag(key, str(value)))

    def set_tags(self, tags: dict) -> None:
        if not tags:
            return
        self.tags.update({k: str(v) for k, v in tags.items()})
        self._try(f"set_tags({len(tags)} 项)", lambda: self.mlflow.set_tags({k: str(v) for k, v in tags.items()}))

    def log_artifact(self, local_path: str, artifact_path: str, why: str = "") -> bool:
        """上传 artifact。Run 已 end 时走 MlflowClient（对已结束 Run 仍可写 artifact）。"""
        if self.ended and self.run_id:
            try:
                from mlflow.tracking import MlflowClient
                MlflowClient().log_artifact(self.run_id, local_path, artifact_path)
                self.write_ok += 1
                self.artifacts.append((local_path, artifact_path, why))
                return True
            except Exception as exc:  # noqa: BLE001
                self.write_failures += 1
                log(f"WARN artifact 上传失败（已忽略）{local_path}: {type(exc).__name__}: {exc}")
                return False
        ok = self._try(f"log_artifact({Path(local_path).name})",
                       lambda: self.mlflow.log_artifact(local_path, artifact_path=artifact_path))
        if ok:
            self.artifacts.append((local_path, artifact_path, why))
        return ok

    def end_run(self, status: str = "FINISHED") -> None:
        if self.ended:
            return
        self.ended = True
        try:
            self.mlflow.end_run(status=status)
        except TypeError:
            protected(self.mlflow.end_run)
        except Exception as exc:  # noqa: BLE001
            log(f"WARN end_run 失败（已忽略）: {type(exc).__name__}: {exc}")


class DryRunWriter(MlflowWriter):
    """离线回放用：不连 MLflow，把每次写入按 NDJSON 记录下来（供 replay_test.py 断言）。"""

    def __init__(self, sink_path: Path | None = None):
        self.sink_path = sink_path
        self.events: list[dict] = []
        self.write_failures = 0
        self.write_ok = 0
        self.ended = False
        self.run_id = "dry-run"
        self.pending: dict[int, dict[str, float]] = {}
        self.tags = {}
        self.artifacts = []

    def _emit(self, kind: str, payload: dict) -> None:
        self.events.append({"kind": kind, "t": len(self.events), **payload})

    def log_metrics(self, metrics, step):
        self.write_ok += 1
        self._emit("metrics", {"step": int(step), "metrics": {k: float(v) for k, v in metrics.items()}})
        return True

    def set_tag(self, key, value):
        self.tags[key] = str(value)
        self._emit("tag", {"key": key, "value": str(value)})

    def set_tags(self, tags):
        for k, v in tags.items():
            self.set_tag(k, v)

    def log_artifact(self, local_path, artifact_path, why=""):
        self._emit("artifact", {"path": str(local_path), "artifact_path": artifact_path, "why": why})
        return True

    def end_run(self, status="FINISHED"):
        self.ended = True
        self._emit("end_run", {"status": status})

    def dump(self) -> None:
        if not self.sink_path:
            return
        try:
            self.sink_path.write_text(json.dumps(self.events, ensure_ascii=False, indent=1))
        except Exception as exc:  # noqa: BLE001
            log(f"WARN dry-run 结果写盘失败: {exc}")


# ---------------------------------------------------------------------------
# NPU 采集（单机 / 多机，只输出聚合指标）
# ---------------------------------------------------------------------------
ROW_A_RE = re.compile(
    r"\|\s*(?P<id>\d+)\s+(?P<name>\S+)\s*\|\s*(?P<health>\S+)\s*\|\s*"
    r"(?P<power>[0-9.]+)\s+(?P<temp>[0-9.]+)\s+(?P<huge>\d+)\s*/\s*(?P<huge_tot>\d+)\s*\|"
)
ROW_B_RE = re.compile(
    r"\|\s*(?P<chip>\d+)\s*\|\s*(?P<bus>[0-9A-Fa-f:.]+)\s*\|\s*"
    r"(?P<aicore>\d+)\s+(?P<ddr_used>\d+)\s*/\s*(?P<ddr_tot>\d+)\s+"
    r"(?P<hbm_used>\d+)\s*/\s*(?P<hbm_tot>\d+)\s*\|"
)

USAGE_FIELD_MAP = {
    "Aicore Usage Rate(%)": "aicore_usage_pct",
    "NPU Utilization(%)": "utilization_pct",
    "Aivector Usage Rate(%)": "aivector_usage_pct",
    "HBM Usage Rate(%)": "hbm_usage_rate_pct",
    "HBM Bandwidth Usage Rate(%)": "hbm_bw_usage_pct",
    "Ctrlcpu Usage Rate(%)": "ctrlcpu_usage_pct",
}

# 聚合口径：字段 -> 需要的聚合方式。`avg` 是用户要求保留的「集中显示」主力。
AGG_PLAN: list[tuple[str, str]] = [
    ("utilization_pct", "avg"), ("utilization_pct", "max"),
    ("aicore_usage_pct", "avg"), ("aicore_usage_pct", "max"),
    ("hbm_usage_rate_pct", "avg"),
    ("hbm_used_pct", "avg"), ("hbm_used_pct", "max"),
    ("temp_c", "avg"), ("temp_c", "max"),
    ("power_w", "avg"), ("power_w", "sum"), ("power_w", "max"),
    ("hbm_used_mb", "avg"), ("hbm_used_mb", "sum"), ("hbm_used_mb", "max"),
]

# 远程/本地探测脚本（在目标节点上执行，输出带标记的分节文本）
def _probe_script(card_count: int, label: str) -> str:
    """生成探测脚本。

    ⚠️ label 必须**内联**进脚本：ssh 会把命令行参数用空格拼接成一个字符串交给远端 shell，
    若把 label 作为单独 argv 传过去会变成 `... done label` 语法错误（实测踩过）。

    ⚠️ `npu-smi info -t usages` 必须带 `-i <card>`（实测不带 -i 直接报错要求 card id），
    因此 8 卡就是 8 次进程调用。实测串行 8 次 ≈ 6.0s、4 机串行 ≈ 25s，
    故这里**并行采集 + 先落临时文件再按序 cat**：
      - 并行：单机 6.0s → ~1.5s
      - 落文件后按序 cat：避免 8 路输出交错串台（不能用 `&` 直接并发打印）
    """
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", label) or "local"
    n = max(1, card_count)
    return (
        f'echo "@@MM_NPU_NODE {safe}"; '
        "npu-smi info; "
        'D=$(mktemp -d 2>/dev/null || echo /tmp/mm_npu_$$); mkdir -p "$D"; '
        f"i=0; while [ $i -lt {n} ]; do "
        '( { echo "@@MM_NPU_CARD $i"; npu-smi info -t usages -i "$i"; } > "$D/$i.txt" 2>&1 ) & '
        "i=$((i+1)); done; wait; "
        f"j=0; while [ $j -lt {n} ]; do cat \"$D/$j.txt\" 2>/dev/null; j=$((j+1)); done; "
        'rm -rf "$D"'
    )


def parse_npu_text(text: str) -> dict[str, dict[int, dict[str, float]]]:
    """把带 @@MM_NPU_NODE / @@MM_NPU_CARD 标记的探测输出解析成 {node: {card_id: metrics}}。"""
    out: dict[str, dict[int, dict[str, float]]] = {}
    node = "local"
    out[node] = {}
    section = "table"          # table | usages
    cur_card: int | None = None
    pending_cid: int | None = None   # 已见到「行A」但还没配到「行B」的 NPU_ID

    for line in text.splitlines():
        if line.startswith("@@MM_NPU_NODE"):
            parts = line.split(None, 1)
            node = parts[1].strip() if len(parts) > 1 else "local"
            out.setdefault(node, {})
            section, cur_card, pending_cid = "table", None, None
            continue
        if line.startswith("@@MM_NPU_CARD"):
            try:
                cur_card = int(line.split()[1])
            except (IndexError, ValueError):
                cur_card = None
            section = "usages"
            if cur_card is not None:
                out[node].setdefault(cur_card, {})
            continue

        if section == "table":
            ma = ROW_A_RE.search(line)
            if ma:
                # 行A: | <NPU_ID> <Name> | <Health> | <Power> <Temp> <Hugepages> |
                pending_cid = int(ma.group("id"))
                card = out[node].setdefault(pending_cid, {})
                card["power_w"] = float(ma.group("power"))
                card["temp_c"] = float(ma.group("temp"))
                continue
            mb = ROW_B_RE.search(line)
            if mb and pending_cid is not None:
                # 行B 第一列是 Chip ID（本机恒为 0），**不能**当作卡号；
                # 必须与紧邻上一行 A 的 NPU_ID 配对，否则 8 卡会全部塌缩到 npu/0/。
                card = out[node].setdefault(pending_cid, {})
                hbm_used = float(mb.group("hbm_used"))
                hbm_tot = float(mb.group("hbm_tot"))
                card["aicore_usage_pct_table"] = float(mb.group("aicore"))
                card["hbm_used_mb"] = hbm_used
                card["hbm_total_mb"] = hbm_tot
                if hbm_tot > 0:
                    card["hbm_used_pct"] = round(100.0 * hbm_used / hbm_tot, 2)
                pending_cid = None
                continue
        else:  # usages
            if cur_card is None or ":" not in line:
                continue
            key, _, val = line.partition(":")
            key = key.strip()
            if key == "NPU ID":
                m = re.search(r"-?\d+", val)
                if m:
                    out[node].setdefault(int(m.group(0)), {})
                continue
            field = USAGE_FIELD_MAP.get(key)
            if field:
                m = re.search(r"-?\d+", val)
                if m:
                    out[node].setdefault(cur_card, {})[field] = float(m.group(0))

    return out


class NpuCollector:
    """NPU 采集器：支持本机 + 多台远端（4 机 32 卡），只产出聚合指标。"""

    def __init__(self, nodes: list[str], card_count: int = 8, ssh_user: str = "root",
                 ssh_opts: str = "", password_env: str = "NPU_SSH_PASSWORD",
                 timeout: float = 25.0, cmd_template: str = ""):
        self.nodes = nodes or ["local"]
        self.card_count = card_count
        self.ssh_user = ssh_user
        self.ssh_opts = ssh_opts
        self.password_env = password_env
        self.timeout = timeout
        self.cmd_template = cmd_template
        self.last_node_status: dict[str, str] = {}
        # 复用线程池：collect() 每次调用都新建 ThreadPoolExecutor 会持续创建线程
        # （实测旧实现采样若干轮后进程内有 130+ 线程），这里建一次、长期复用。
        self._pool = ThreadPoolExecutor(
            max_workers=max(1, min(8, len(self.nodes))), thread_name_prefix="npu-probe")

    # --- 单节点探测 ---
    def _run(self, argv: list[str], env: dict | None = None) -> str:
        try:
            out = subprocess.run(argv, capture_output=True, text=True, timeout=self.timeout,
                                 errors="replace", env=env)
            return out.stdout or ""
        except Exception as exc:  # noqa: BLE001
            dlog(f"探测失败 {' '.join(argv[:4])}...: {exc}")
            return ""

    def _askpass_env(self) -> dict | None:
        """有 NPU_SSH_PASSWORD 时，用 SSH_ASKPASS 做非交互口令登录（口令只经环境变量，不落盘）。"""
        pwd = os.environ.get(self.password_env or "", "")
        if not pwd:
            return None
        try:
            fd, path = tempfile.mkstemp(prefix=".mm_askpass_", suffix=".sh")
            with os.fdopen(fd, "w") as fh:
                fh.write('#!/bin/sh\nprintf \'%s\\n\' "$NPU_SSH_PASSWORD"\n')
            os.chmod(path, 0o700)
        except Exception:  # noqa: BLE001
            return None
        env = dict(os.environ)
        env.update({
            "SSH_ASKPASS": path,
            "SSH_ASKPASS_REQUIRE": "force",
            "DISPLAY": env.get("DISPLAY", ":0"),
            "NPU_SSH_PASSWORD": pwd,
            "_MM_ASKPASS_TMP": path,
        })
        return env

    def probe_node(self, node: str) -> str:
        label = "local" if node in ("local", "", "self") else node
        host = node
        if "=" in node:                     # name=host 形式
            name, host = node.split("=", 1)
            label = name.strip() or "local"
        is_local = (node in ("local", "", "self")) or label == "local"

        if self.cmd_template:
            argv = ["bash", "-lc", self.cmd_template.replace("{host}", host).replace("{label}", label)]
            return self._run(argv)

        script = _probe_script(self.card_count, label)

        if is_local:
            return self._run(["bash", "-c", script])

        env = self._askpass_env()
        ssh = shutil.which("ssh") or "ssh"
        argv = [ssh]
        if self.ssh_opts:
            argv += self.ssh_opts.split()
        argv += ["-o", "BatchMode=" + ("no" if env else "yes"),
                 "-o", "StrictHostKeyChecking=no",
                 "-o", "UserKnownHostsFile=/dev/null",
                 "-o", f"ConnectTimeout={int(min(self.timeout, 10))}",
                 "-o", "LogLevel=ERROR"]
        if env:
            argv += ["-o", "PreferredAuthentications=password", "-o", "PubkeyAuthentication=no",
                     "-o", "NumberOfPasswordPrompts=1"]
        argv += [f"{self.ssh_user}@{host}", script]
        text = self._run(argv, env=env)
        if env:
            try:
                os.unlink(env["_MM_ASKPASS_TMP"])
            except OSError:
                pass
        return text

    # --- 采集 + 聚合 ---
    def collect(self, per_card: bool = False) -> dict[str, float]:
        texts: dict[str, str] = {}
        futs = {self._pool.submit(self.probe_node, n): n for n in self.nodes}
        for fut, n in futs.items():
            try:
                texts[n] = fut.result(timeout=self.timeout * (len(self.nodes) + 2))
            except Exception as exc:  # noqa: BLE001
                dlog(f"节点 {n} 探测异常: {exc}")
                texts[n] = ""

        parsed: dict[str, dict[int, dict[str, float]]] = {}
        for n, text in texts.items():
            if not text.strip():
                self.last_node_status[n] = "unreachable"
                log(f"WARN NPU 节点 {n} 采集为空（已跳过，其余节点继续）")
                continue
            sub = parse_npu_text(text)
            got = {k: v for k, v in sub.items() if v}
            if not got:
                self.last_node_status[n] = "no-cards"
                log(f"WARN NPU 节点 {n} 输出无法解析出卡（已跳过）")
                continue
            self.last_node_status[n] = "ok"
            for k, v in got.items():
                parsed.setdefault(k, {}).update(v)

        metrics: dict[str, float] = {}
        all_cards: list[dict[str, float]] = []
        for node_name, cards in parsed.items():
            for cid in sorted(cards):
                card = cards[cid]
                if not card:
                    continue
                all_cards.append(card)
                if per_card:
                    prefix = f"npu/{cid}" if node_name == "local" else f"npu/{node_name}/{cid}"
                    for field, val in card.items():
                        metrics[f"{prefix}/{field}"] = float(val)

        if not all_cards:
            return {}

        for field, how in AGG_PLAN:
            vals = [c[field] for c in all_cards if field in c]
            if not vals:
                continue
            if how == "avg":
                metrics[f"npu/avg/{field}"] = round(sum(vals) / len(vals), 3)
            elif how == "max":
                metrics[f"npu/max/{field}"] = round(max(vals), 3)
            elif how == "sum":
                metrics[f"npu/sum/{field}"] = round(sum(vals), 3)

        metrics["npu/card_count"] = float(len(all_cards))
        metrics["npu/node_count"] = float(len(parsed))
        return metrics

    def close(self) -> None:
        try:
            self._pool.shutdown(wait=False, cancel_futures=True)
        except Exception:  # noqa: BLE001
            pass


class NpuSampler(threading.Thread):
    """后台 NPU 采样线程。

    为什么必须放后台：4 机 32 卡一次采集实测 ~11s（4 路 ssh + npu-smi），
    若在主循环里同步采集，日志摄取会被阻塞 —— replay 回放时每读一行就卡一次，
    成为事实上的死循环；真实训练中也会延迟 loss 行的解析。
    采样结果进有界队列，主循环非阻塞取走。
    """

    def __init__(self, collector: NpuCollector, interval: float, per_card: bool = False,
                 maxsize: int = 4):
        super().__init__(daemon=True, name="npu-sampler")
        self.collector = collector
        self.interval = max(0.5, float(interval))
        self.per_card = per_card
        self.q: queue.Queue = queue.Queue(maxsize=maxsize)
        self._stop_evt = threading.Event()
        self.error: str | None = None
        self.samples_taken = 0

    def run(self) -> None:  # pragma: no cover - 线程体
        while not self._stop_evt.is_set():
            t0 = time.time()
            try:
                m = self.collector.collect(per_card=self.per_card)
            except Exception as exc:  # noqa: BLE001
                self.error = f"{type(exc).__name__}: {exc}"
                m = {}
            if m:
                self.samples_taken += 1
                try:
                    self.q.put_nowait(m)
                except queue.Full:
                    try:                      # 丢最旧，保最新
                        self.q.get_nowait()
                        self.q.put_nowait(m)
                    except queue.Empty:
                        pass
            self._stop_evt.wait(max(0.2, self.interval - (time.time() - t0)))

    def drain(self, block_sec: float = 0.0) -> list[dict]:
        """取走待处理的采样（block_sec>0 时最多等待这么久拿第一个）。"""
        out: list[dict] = []
        deadline = time.time() + max(0.0, block_sec)
        while True:
            try:
                out.append(self.q.get_nowait())
                continue
            except queue.Empty:
                pass
            if time.time() >= deadline:
                return out
            time.sleep(0.1)

    def stop(self) -> None:
        self._stop_evt.set()


# ---------------------------------------------------------------------------
# 训练日志解析
# ---------------------------------------------------------------------------
def parse_rank(line: str) -> int | None:
    m = RANK_RE.search(line)
    return int(m.group("rank")) if m else None


def parse_metric_line(line: str) -> dict | None:
    m = METRIC_RE.search(line)
    if not m:
        return None
    g = m.groupdict()
    row = {
        "step": int(g["step"]),
        "total": int(g["total"]),
        "consumed_samples": int(g["samples"]),
        "iteration_time_ms": float(g["elapsed"]),
        "learning_rate": float(g["lr"]),
        "global_batch_size": int(g["batch"]),
        "loss": float(g["loss"]),
        "grad_norm": float(g["grad"]),
    }
    row["iteration_time_s"] = round(row["iteration_time_ms"] / 1000.0, 2)
    return row


def train_metric_payload(row: dict, prefix: str = "train/") -> dict[str, float]:
    """**单序列**训练指标：key 里没有 rank 维度，step = iteration。"""
    return {
        f"{prefix}loss": row["loss"],
        f"{prefix}learning_rate": row["learning_rate"],
        f"{prefix}grad_norm": row["grad_norm"],
        f"{prefix}iteration_time_s": row["iteration_time_s"],
        f"{prefix}consumed_samples": float(row["consumed_samples"]),
        f"{prefix}global_batch_size": float(row["global_batch_size"]),
    }


# ---------------------------------------------------------------------------
# 参数
# ---------------------------------------------------------------------------
def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="MindSpeed-MM -> MLflow sidecar tracer (T-B hardened)")
    p.add_argument("--log", required=True, type=Path, help="训练日志文件（tee 产物）")
    p.add_argument("--config", type=Path, help="训练 YAML，作为 artifact 上传")
    p.add_argument("--script", type=Path, help="启动脚本，作为 artifact 上传")
    p.add_argument("--experiment", default="cp0-qwen3.6-35b-verify")
    p.add_argument("--run-name", default=None)
    p.add_argument("--metric-prefix", default="train/", help="训练指标 key 前缀（默认 train/）")
    p.add_argument("--npu-interval", type=float, default=15.0,
                   help="NPU 采样间隔秒（npu-smi 有开销，不建议 <5s）")
    p.add_argument("--poll-interval", type=float, default=1.0,
                   help="日志 tail 轮询间隔秒（v2 起真正生效，避免空转吃满一个 CPU 核）")
    p.add_argument("--idle-timeout", type=float, default=0.0,
                   help="日志静默超过该秒数且无新行则退出；0=不退出（常驻到收到 SIGTERM）")
    p.add_argument("--finish-grace", type=float, default=600.0,
                   help="达到 train_iters 后，继续 tail 等待 checkpoint 落盘与收尾的最长秒数")
    p.add_argument("--finish-idle-gap", type=float, default=300.0,
                   help="收尾期日志静默超过该秒数即判定训练已结束并退出"
                        "（默认 300s，需覆盖 131GB checkpoint 保存耗时）")
    p.add_argument("--checkpoint-root", type=Path,
                   help="checkpoint 目录，落盘事件时记录 size/文件数")
    p.add_argument("--graceful-shutdown-sec", type=float, default=2.5,
                   help="收到 SIGTERM 后的收尾预算秒数（wrapper 3s 后会 KILL）")

    # --- 日志/artifact ---
    p.add_argument("--upload-logs", action="store_true",
                   help="（兼容保留，默认即上传）显式要求上传训练日志")
    p.add_argument("--no-upload-logs", action="store_true", help="不上传训练日志")
    p.add_argument("--log-max-mb", type=float, default=50.0,
                   help="训练日志超过该大小则 gzip 后上传（默认 50MB 以内直接传）")
    p.add_argument("--log-gzip-max-mb", type=float, default=800.0,
                   help="gzip 后仍超过该大小则跳过日志上传（默认 800MB）")
    p.add_argument("--checkpoint-meta-max-mb", type=float, default=32.0,
                   help="checkpoint 目录内小元数据文件（*.json/*.txt/*.yaml）上传总量上限；"
                        "131GB 权重本体绝不上传")

    # --- 单序列保证 ---
    p.add_argument("--rank-filter", type=int, default=0,
                   help="只接受该全局 Rank 的 metric 行（默认 0；-1=不过滤）")
    p.add_argument("--duplicate-policy", choices=["keep-first", "keep-last"], default="keep-first",
                   help="同一 iteration 重复出现时的取舍（默认 keep-first）")

    # --- NPU ---
    p.add_argument("--npu-per-card", action="store_true",
                   help="额外上报逐卡 npu/<id>/*（默认关闭，避免 8/32 卡变 8/32 条曲线）")
    p.add_argument("--no-npu", action="store_true", help="完全关闭 NPU 采集")
    p.add_argument("--npu-nodes", default="local",
                   help="NPU 节点列表：local 或 name=host 逗号分隔，例如 "
                        "'local,npu5=10.254.65.253,npu6=10.254.74.105,npu1=10.254.140.52'")
    p.add_argument("--npu-card-count", type=int, default=8, help="每节点卡数（用于 usages 遍历）")
    p.add_argument("--npu-ssh-user", default="root")
    p.add_argument("--npu-ssh-opts", default="", help="追加给 ssh 的选项字符串")
    p.add_argument("--npu-password-env", default="NPU_SSH_PASSWORD",
                   help="存放节点口令的环境变量名（口令不落盘；未设置则走 BatchMode 免密）")
    p.add_argument("--npu-timeout", type=float, default=25.0, help="单节点 NPU 探测超时秒")
    p.add_argument("--npu-step-mode", choices=["align", "sample"], default="align",
                   help="NPU 指标 step 轴：align=对齐训练 iteration（默认，UI 上可与 loss 同看）；"
                        "sample=用采样序号（不丢点）")
    p.add_argument("--npu-first-sample-timeout", type=float, default=60.0,
                   help="replay 回放结束时，为验证聚合指标最多等待首次 NPU 采样的秒数")

    # --- 可靠性 ---
    p.add_argument("--max-retries", type=int, default=3, help="MLflow 写失败重试次数")
    p.add_argument("--retry-base-sleep", type=float, default=0.5, help="重试退避基数秒")
    p.add_argument("--require-master", type=int, default=1, choices=[0, 1],
                   help="1=节点 rank 非 0 时拒绝创建 Run（32 卡只有一个 writer，默认开）")
    p.add_argument("--node-rank", type=int, default=None,
                   help="本节点 rank（默认读 MLFLOW_TRACE_NODE_RANK / NODE_RANK）")
    p.add_argument("--exit-on-parent-exit", type=int, default=1, choices=[0, 1],
                   help="1=父进程（训练 wrapper）退出后收尾退出（默认开）")
    p.add_argument("--parent-exit-grace", type=float, default=30.0,
                   help="检测到 wrapper 退出后，再等该秒数收尾（留给最后 checkpoint 落盘）")

    # --- 离线回放/自检 ---
    p.add_argument("--replay", action="store_true",
                   help="离线回放模式：从头读日志，EOF 即结束（不 tail、不等待）")
    p.add_argument("--dry-run", action="store_true",
                   help="不连 MLflow，把写入事件记录到 --json-out（配合 --replay 做回归测试）")
    p.add_argument("--json-out", type=Path, default=None, help="dry-run 事件 JSON 输出路径")
    return p.parse_args(argv)


# ---------------------------------------------------------------------------
# 收尾辅助
# ---------------------------------------------------------------------------
def _dir_stats(root: Path) -> tuple[int, int]:
    n = b = 0
    for p in root.rglob("*"):
        if p.is_file():
            n += 1
            try:
                b += p.stat().st_size
            except OSError:
                pass
    return n, b


def upload_checkpoint_artifacts(writer: MlflowWriter, ckpt_root: Path, max_meta_mb: float,
                                deadline: float | None = None) -> None:
    """上传 checkpoint 清单 + 小元数据文件。

    131GB 的 DCP 权重**不可能**作为 artifact 上传；这里上传可复现的清单与元数据，
    权重本体以 tag/参数形式登记路径。
    """
    if not ckpt_root or not ckpt_root.exists():
        return
    try:
        rows, total_b, cnt = [], 0, 0
        for p in sorted(ckpt_root.rglob("*")):
            if p.is_file():
                try:
                    sz = p.stat().st_size
                except OSError:
                    continue
                total_b += sz
                cnt += 1
                rows.append(f"{sz}\t{p.relative_to(ckpt_root)}")

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            manifest = td_p / "checkpoint-manifest.tsv"
            manifest.write_text("\n".join(rows) + "\n")
            writer.log_artifact(str(manifest), "checkpoints", "checkpoint 文件清单")

            layout = {
                "checkpoint_root": str(ckpt_root),
                "file_count": cnt,
                "total_bytes": total_b,
                "total_gb": round(total_b / (1024 ** 3), 3),
                "subdirs": sorted({p.name for p in ckpt_root.iterdir() if p.is_dir()}),
                "note": "DCP 权重本体（约 131GB/个）不上传，仅上传清单与元数据",
            }
            lp = td_p / "checkpoint-layout.json"
            lp.write_text(json.dumps(layout, ensure_ascii=False, indent=2))
            writer.log_artifact(str(lp), "checkpoints", "checkpoint 目录布局")

            # 小元数据文件（*.json/*.txt/*.yaml/*.yml），有总量上限
            budget = max_meta_mb * 1024 * 1024
            used = 0
            meta_dir = td_p / "meta"
            for p in sorted(ckpt_root.rglob("*")):
                if deadline is not None and time.time() > deadline:
                    log("WARN 收尾时间预算用尽，跳过剩余 checkpoint 元数据上传")
                    break
                if not p.is_file() or p.suffix.lower() not in (".json", ".txt", ".yaml", ".yml"):
                    continue
                try:
                    sz = p.stat().st_size
                except OSError:
                    continue
                if sz <= 0 or used + sz > budget:
                    continue
                rel = p.relative_to(ckpt_root)
                dest = meta_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, dest)
                used += sz
            if meta_dir.exists():
                writer.log_artifact(str(meta_dir), "checkpoints", "checkpoint 小元数据")
    except Exception as exc:  # noqa: BLE001
        log(f"WARN checkpoint artifact 生成失败（已忽略）: {exc}")


def upload_log_artifact(writer: MlflowWriter, log_path: Path, max_mb: float,
                        gzip_max_mb: float, deadline: float | None = None) -> None:
    if not log_path or not log_path.exists():
        return
    try:
        sz = log_path.stat().st_size
        if sz <= max_mb * 1024 * 1024:
            writer.log_artifact(str(log_path), "logs", "训练日志")
            return
        if deadline is not None and time.time() > deadline:
            log(f"WARN 收尾预算不足，跳过日志 gzip 上传（{sz / 1e6:.1f}MB）")
            return
        import gzip
        with tempfile.TemporaryDirectory() as td:
            gz = Path(td) / (log_path.name + ".gz")
            with open(log_path, "rb") as fin, gzip.open(gz, "wb", compresslevel=6) as fout:
                shutil.copyfileobj(fin, fout, length=8 * 1024 * 1024)
            gsz = gz.stat().st_size
            if gsz > gzip_max_mb * 1024 * 1024:
                log(f"WARN 日志 gzip 后仍 {gsz / 1e6:.1f}MB > {gzip_max_mb}MB，跳过上传")
                return
            writer.log_artifact(str(gz), "logs", "训练日志(gzip)")
    except Exception as exc:  # noqa: BLE001
        log(f"WARN 日志 artifact 上传失败（已忽略）: {exc}")


def write_metrics_csv(rows: list[dict], out_path: Path) -> bool:
    try:
        header = ["step", "total", "consumed_samples", "iteration_time_s",
                  "learning_rate", "global_batch_size", "loss", "grad_norm"]
        lines = ["\t".join(header)]
        for r in rows:
            lines.append("\t".join(str(r[h]) for h in header))
        out_path.write_text("\n".join(lines) + "\n")
        return True
    except Exception as exc:  # noqa: BLE001
        log(f"WARN 指标 CSV 写盘失败: {exc}")
        return False


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
class StopFlag:
    def __init__(self):
        self.stop = False
        self.reason = ""

    def request(self, reason: str) -> None:
        if not self.stop:
            self.stop = True
            self.reason = reason
            log(f"收到停止请求（{reason}），进入收尾")


def main(argv=None) -> int:
    args = parse_args(argv)
    STOP = StopFlag()

    def _sig(signum, _frame):
        name = {signal.SIGTERM: "SIGTERM", signal.SIGINT: "SIGINT"}.get(signum, str(signum))
        STOP.request(name)

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _sig)
        except Exception:  # noqa: BLE001
            pass

    # --- 单 writer 保证：非 master 节点绝不建 Run（32 卡只出一条 loss 曲线）---
    node_rank = args.node_rank
    if node_rank is None:
        for env_key in ("MLFLOW_TRACE_NODE_RANK", "NODE_RANK"):
            v = os.environ.get(env_key)
            if v not in (None, ""):
                try:
                    node_rank = int(v)
                except ValueError:
                    pass
                break
    if node_rank is None:
        node_rank = 0
    if args.require_master and node_rank != 0:
        log(f"本节点 node_rank={node_rank}（非 0），按 --require-master=1 不创建 Run。"
            f"训练不受影响；32 卡只允许 rank0 侧 sidecar 上报，保证 loss 单序列。")
        return 0

    # --- 日志文件就绪 ---
    log(f"等待训练日志出现: {args.log}")
    waited = 0.0
    while not args.log.exists():
        if args.replay:
            log(f"FATAL replay 模式日志不存在: {args.log}")
            return 2
        if waited > 600:
            log("FATAL 等待日志文件超时（600s）")
            return 2
        time.sleep(2.0)
        waited += 2.0
    if waited:
        log(f"日志文件就绪（等待 {waited:.0f}s）")

    # --- Writer ---
    writer: MlflowWriter
    if args.dry_run:
        writer = DryRunWriter(args.json_out)
        log("DRY-RUN 模式：不连 MLflow，仅记录写入事件")
    else:
        if mlflow is None:
            log(f"FATAL 无法 import mlflow（{MLFLOW_IMPORT_ERROR}）；请先安装 mlflow==3.16.1")
            log("      跟踪进程退出，但训练进程不受影响。")
            return 2
        tracking_uri = os.environ.get("MLFLOW_TRACKING_URI")
        if not tracking_uri:
            log("FATAL 未设置 MLFLOW_TRACKING_URI")
            return 2
        mlflow.set_tracking_uri(tracking_uri)
        log(f"MLflow tracking URI = {tracking_uri}")
        run_name = args.run_name or f"qwen36-35b-verify-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        protected(mlflow.set_experiment, args.experiment)
        run = protected(mlflow.start_run, run_name=run_name)
        if run is None:
            log("FATAL 无法创建 MLflow Run（认证/网络/证书问题？）；跟踪退出，训练不受影响。")
            return 2
        writer = MlflowWriter(mlflow, run, max_retries=args.max_retries,
                              base_sleep=args.retry_base_sleep)
        log(f"MLflow Run 已创建: run_id={writer.run_id} experiment={args.experiment}")

    npu_nodes = [n.strip() for n in (args.npu_nodes or "local").split(",") if n.strip()]
    multi = len(npu_nodes) > 1

    writer.set_tags({
        "training_host": os.uname().nodename,
        "accelerator": f"Ascend 910B4 x{args.npu_card_count * len(npu_nodes)}",
        "framework": "MindSpeed-MM/FSDP",
        "ingestion_mode": "sidecar-realtime-from-training-log",
        "source_log": str(args.log),
        "source_script": str(args.script) if args.script else "n/a",
        "started_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tracer_pid": os.getpid(),
        "tracer_version": "v2-tb-hardened",
        "node_rank": node_rank,
        "loss_series_policy": "single-series(global-rank0, dedup-by-iteration)",
        "npu_metrics_policy": ("aggregate-only(npu/avg,*)"
                               + (";per-card=on" if args.npu_per_card else ";per-card=off")),
        "npu_scope": f"{len(npu_nodes)} node(s) x {args.npu_card_count} cards",
    })
    if args.config and args.config.exists():
        writer.log_artifact(str(args.config), "inputs", "训练配置")
    if args.script and args.script.exists():
        writer.log_artifact(str(args.script), "inputs", "启动脚本")

    # --- 打开日志 ---
    fh = open(args.log, "r", errors="replace")
    if args.replay:
        fh.seek(0)
    else:
        fh.seek(0, os.SEEK_END)   # 只跟踪启动后的新增内容

    collector = None
    sampler: NpuSampler | None = None
    if not args.no_npu:
        collector = NpuCollector(nodes=npu_nodes, card_count=args.npu_card_count,
                                 ssh_user=args.npu_ssh_user, ssh_opts=args.npu_ssh_opts,
                                 password_env=args.npu_password_env, timeout=args.npu_timeout)
        sampler = NpuSampler(collector, interval=args.npu_interval, per_card=args.npu_per_card)
        sampler.start()

    # --- 循环状态 ---
    last_step = 0
    last_total = None
    last_data_ts = time.time()
    npu_samples = 0
    npu_step_counter = 0
    seen_saves: set[int] = set()
    finishing = False
    finish_deadline = 0.0
    metric_rows: list[dict] = []
    seen_steps: dict[int, bool] = {}
    duplicate_steps: list[int] = []
    skipped_rank_lines = 0
    loss_keys_seen: set[str] = set()
    train_end_seen = False
    parent_gone_since: float | None = None

    log(f"开始实时跟踪（Ctrl-C / SIGTERM 可安全退出）"
        f"{' [replay]' if args.replay else ''}"
        f"{'' if args.no_npu else f'，NPU 节点={npu_nodes}'}")

    def _sleep(dur: float) -> None:
        end = time.time() + max(0.0, dur)
        while time.time() < end and not STOP.stop:
            time.sleep(min(0.2, max(0.0, end - time.time())))

    def _drain_npu(block_sec: float = 0.0) -> None:
        """把后台采样结果写进 MLflow（非阻塞；采样本身在 NpuSampler 线程里）。"""
        nonlocal npu_samples, npu_step_counter
        if sampler is None:
            return
        for npu in sampler.drain(block_sec):
            npu_samples += 1
            npu_step_counter += 1
            step_for_npu = (max(last_step, 1) if args.npu_step_mode == "align"
                            else npu_step_counter)
            writer.log_metrics(npu, step=step_for_npu)
            dlog(f"NPU 采样#{npu_samples}: {len(npu)} 项(全聚合) step={step_for_npu} "
                 f"avg_util={npu.get('npu/avg/utilization_pct')} "
                 f"max_temp={npu.get('npu/max/temp_c')}")

    try:
        while not STOP.stop:
            # 1) 取走后台 NPU 采样结果（不阻塞日志摄取）
            _drain_npu()

            # 2) 读日志
            line = fh.readline()
            if not line:
                if args.replay:
                    # 回放是有限日志，等一次 NPU 采样以便一并验证聚合指标
                    if sampler is not None and npu_samples == 0:
                        _drain_npu(block_sec=args.npu_first_sample_timeout)
                    break
                now = time.time()
                if args.idle_timeout > 0 and (now - last_data_ts) > args.idle_timeout:
                    log(f"日志静默超过 {args.idle_timeout}s，退出跟踪")
                    break

                # 训练结束判定
                if last_total and last_step >= last_total and not finishing:
                    log(f"已达到总迭代数 {last_step}/{last_total}，继续 tail 等待 checkpoint 落盘与收尾"
                        f"（最长 {args.finish_grace:.0f}s）")
                    finishing = True
                    finish_deadline = time.time() + args.finish_grace

                if finishing:
                    now_f = time.time()
                    if now_f > finish_deadline:
                        log(f"收尾宽限 {args.finish_grace:.0f}s 到，退出跟踪")
                        break
                    if args.checkpoint_root:
                        want = args.checkpoint_root / f"iter_{last_step:07d}"
                        alt = [p for p in args.checkpoint_root.glob(f"*{last_step}*") if p.is_dir()]
                        if want.exists() or alt:
                            log(f"最终 checkpoint 已落盘（iter {last_step}），退出跟踪")
                            break
                    if time.time() - last_data_ts > args.finish_idle_gap:
                        log(f"收尾期日志静默 {args.finish_idle_gap:.0f}s，判定训练已结束，退出跟踪")
                        break

                # wrapper（父进程）退出 → 训练进程已结束，不再无限空等
                # （实测：训练崩在第 5/30 步时，原实现会永久常驻，Run 永远 RUNNING）
                if args.exit_on_parent_exit and not args.replay:
                    if os.getppid() == 1 or train_end_seen:
                        if parent_gone_since is None:
                            parent_gone_since = time.time()
                            log(f"检测到训练 wrapper 已退出（父进程消失/EXIT_CODE 出现），"
                                f"{args.parent_exit_grace:.0f}s 后收尾退出")
                        elif time.time() - parent_gone_since > args.parent_exit_grace:
                            log("训练已结束，收尾退出")
                            break

                _sleep(args.poll_interval)
                continue

            last_data_ts = time.time()

            if TRAIN_END_RE.search(line):
                train_end_seen = True

            # --- rank 过滤：只有全局 rank0 的 metric 行被接受 ---
            rank = parse_rank(line)
            if args.rank_filter >= 0 and rank is not None and rank != args.rank_filter:
                if METRIC_RE.search(line):
                    skipped_rank_lines += 1
                    dlog(f"跳过 Rank {rank} 的 metric 行（--rank-filter {args.rank_filter}）")
                continue

            row = parse_metric_line(line)
            if row:
                step = row["step"]
                dup = step in seen_steps
                if dup:
                    duplicate_steps.append(step)
                    if args.duplicate_policy == "keep-first":
                        dlog(f"step {step} 重复出现，keep-first 已忽略")
                        continue
                seen_steps[step] = True

                last_step = step
                last_total = row["total"]
                payload = train_metric_payload(row, args.metric_prefix)
                loss_keys_seen.update(k for k in payload if k.endswith("loss"))
                if len(loss_keys_seen) > 1:
                    log(f"WARN 检测到多条 loss 序列 {sorted(loss_keys_seen)}——违反单指标要求！")
                writer.log_metrics(payload, step=step)
                metric_rows.append(row)
                dlog(f"step {step}/{row['total']} loss={row['loss']:.6g} "
                     f"lr={row['learning_rate']:.3g} grad={row['grad_norm']:.4g}")
                log(f"step {step:>4}/{row['total']}  loss={row['loss']:.6g}  "
                    f"lr={row['learning_rate']:.3g}  grad_norm={row['grad_norm']:.4g}  "
                    f"{row['iteration_time_s']}s")

            vm = VAL_RE.search(line)
            if vm:
                vi, vl = int(vm.group("iter")), float(vm.group("loss"))
                writer.log_metrics({"val/loss": vl}, step=vi)
                log(f"validation @ {vi}: val_loss={vl:.6g}")

            sm = SAVE_RE.search(line)
            if sm:
                it = int(sm.group("iter1") or sm.group("iter2"))
                if it not in seen_saves:
                    seen_saves.add(it)
                    info: dict[str, float] = {"checkpoint/saved_iteration": float(it)}
                    if args.checkpoint_root and args.checkpoint_root.exists():
                        d = args.checkpoint_root / f"iter_{it:07d}"
                        if not d.exists():
                            cands = [p for p in args.checkpoint_root.glob(f"*{it}*") if p.is_dir()]
                            d = cands[0] if cands else d
                        if d.exists():
                            try:
                                n, b = _dir_stats(d)
                                info["checkpoint/file_count"] = float(n)
                                info["checkpoint/total_bytes"] = float(b)
                                info["checkpoint/total_gb"] = round(b / (1024 ** 3), 3)
                            except Exception as exc:  # noqa: BLE001
                                dlog(f"checkpoint 目录统计失败: {exc}")
                    writer.log_metrics(info, step=it)
                    log(f"检测到 checkpoint 保存事件 @ iter {it}: {info}")
            continue

    except KeyboardInterrupt:
        STOP.request("KeyboardInterrupt")

    stop_reason = STOP.reason or "EOF/normal-exit"
    log(f"跟踪循环结束（原因：{stop_reason}）")
    if sampler is not None:
        sampler.stop()
    _drain_npu(block_sec=0.0)   # 把最后一次采样收进来
    if collector is not None:
        collector.close()

    # --- 收尾 ---
    # 预算：SIGTERM 路径下 wrapper 3s 后会 KILL，必须先把 end_run 做掉。
    signal_path = stop_reason in ("SIGTERM", "SIGINT", "KeyboardInterrupt")
    deadline = (time.time() + max(0.5, args.graceful_shutdown_sec)) if signal_path else None

    steps_sorted = sorted(seen_steps)
    gaps = [s for s in range(1, (last_step or 0) + 1) if s not in seen_steps]
    train_completed = bool(last_total) and last_step >= last_total
    writer.log_metrics({
        "summary/final_step": float(last_step),
        "summary/total_iterations": float(last_total or 0),
        "summary/npu_samples": float(npu_samples),
        "summary/loss_points": float(len(metric_rows)),
        "summary/loss_duplicate_steps": float(len(set(duplicate_steps))),
        "summary/skipped_non_rank0_lines": float(skipped_rank_lines),
        "summary/metric_write_failures": float(writer.write_failures),
        "summary/train_completed": 1.0 if train_completed else 0.0,
    }, step=max(last_step, 1))
    writer.set_tag("stop_reason", stop_reason)
    writer.set_tag("finished_at_utc", datetime.now(timezone.utc).isoformat(timespec="seconds"))
    writer.set_tag("loss_series_count", 1)
    writer.set_tag("train_completed", train_completed)
    if collector is not None:
        ok = [n for n, s in collector.last_node_status.items() if s == "ok"]
        writer.set_tag("npu_nodes_ok", f"{len(ok)}/{len(npu_nodes)}")
        writer.set_tag("npu_node_status",
                       ";".join(f"{n}={s}" for n, s in collector.last_node_status.items()))
        if sampler is not None and sampler.error:
            writer.set_tag("npu_sampler_error", sampler.error[:200])
    if gaps:
        writer.set_tag("loss_step_gaps", ",".join(map(str, gaps[:50])))
        log(f"WARN loss 序列存在 step 空洞: {gaps[:20]}{'...' if len(gaps) > 20 else ''}")
    if duplicate_steps:
        writer.set_tag("loss_duplicate_steps", ",".join(map(str, sorted(set(duplicate_steps))[:50])))

    if metric_rows:
        csv_path = Path(tempfile.gettempdir()) / f"train-metrics-{writer.run_id or 'dryrun'}.tsv"
        if write_metrics_csv(metric_rows, csv_path):
            writer.log_artifact(str(csv_path), "metrics", "训练指标序列（与 MLflow 同源）")

    if args.checkpoint_root and args.checkpoint_root.exists():
        try:
            n, b = _dir_stats(args.checkpoint_root)
            writer.log_metrics({
                "summary/checkpoint_file_count": float(n),
                "summary/checkpoint_total_gb": round(b / (1024 ** 3), 3),
            }, step=max(last_step, 1))
            writer.set_tag("checkpoint_root", str(args.checkpoint_root))
            writer.set_tag("checkpoint_total_gb", round(b / (1024 ** 3), 3))
        except Exception as exc:  # noqa: BLE001
            log(f"WARN checkpoint 总量统计失败（已忽略）: {exc}")
        upload_checkpoint_artifacts(writer, args.checkpoint_root, args.checkpoint_meta_max_mb,
                                    deadline=deadline)

    if not args.no_upload_logs:
        upload_log_artifact(writer, args.log, args.log_max_mb, args.log_gzip_max_mb, deadline=deadline)

    # 最关键的收尾：end_run 必须执行，否则 Run 永远停在 RUNNING
    # 状态由**数据本身**决定（与 replay/dry-run 无关），这样离线回放也能验证该语义
    end_status = "FINISHED"
    if not metric_rows:
        end_status = "FAILED"
        writer.set_tag("failure_note", "未解析到任何 iteration metric 行")
    elif last_total and not train_completed:
        end_status = "FAILED"
        writer.set_tag("failure_note",
                       f"训练未跑完：final_step={last_step} < total={last_total}")
    writer.end_run(end_status)

    # end_run 之后仍可补 artifact（走 MlflowClient）
    if deadline is None or time.time() < deadline:
        if args.checkpoint_root and args.checkpoint_root.exists():
            upload_checkpoint_artifacts(writer, args.checkpoint_root, args.checkpoint_meta_max_mb)

    if isinstance(writer, DryRunWriter):
        writer.dump()

    log(f"跟踪结束。run_id={writer.run_id} 最终 step={last_step} "
        f"loss 点数={len(metric_rows)} NPU采样={npu_samples}次 "
        f"写失败={writer.write_failures} 停止原因={stop_reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
