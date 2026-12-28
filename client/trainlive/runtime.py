"""运行时：把「队列 → WAL → 发送」「NPU 分层采集」「日志 tail」「心跳」「收尾」装起来。

**不阻塞训练的三条结构保证**：
1. `import trainlive; trainlive.init()` 之后的任何 `log_*` 调用只做
   「构造 dict + `queue.put_nowait`」，绝不触碰 socket / 磁盘 / 子进程；
2. 所有 IO 都在本模块创建的 **daemon 线程**（writer / sender / hw / heartbeat / tail）里；
3. 任何异常都被吞掉并计数，线程崩溃只停该线程（不重启、不起风暴）；
   `atexit` 与 `finish()` 都有 2 s 级别的硬上限，超时即放弃（数据留在磁盘下次回放）。
"""

from __future__ import annotations

import atexit
import gzip
import json
import os
import queue as _queue
import random
import threading
import time
from typing import Any, Mapping, Optional, Sequence

from . import records as R
from .assets import register_checkpoint_fields
from .buffer import WalBuffer
from .collector_npu import NpuCollector
from .config import Config
from .node_identity import NodeIdentity, resolve as resolve_identity
from .parser import (LogParser, LogTailer, extract_config_summary, json_dumps_strict,
                     sha256_file, wait_for_file)
from .pipeline import P0, P1, P2, P3, Counters, Pipeline, priority_for
from .snapshot import collect_snapshot
from .transport import DryRunTransport, Transport
from .util import Logger, new_id, new_session_id, read_text, safe_float, ts_triplet

VERSION = "0.1.1"


class HwLeaderLock:
    """节点级 hw 采集者锁（docs/02 §3.7）。

    `flock` **必须在本地盘**（NFS 上 lockd 语义不可靠）。F16：iteration 行 30/30 全来自
    Rank0，所以不做多 rank 去重，但保留 flock 以防「多个 sidecar 被误启动」。
    """

    def __init__(self, path: str, logger: Any = None):
        self.path = path
        self.logger = logger
        self.held = False
        self._fh = None

    def acquire(self) -> bool:
        try:
            import fcntl
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            self._fh = open(self.path, "a+")
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.held = True
            try:
                self._fh.seek(0)
                self._fh.truncate()
                self._fh.write("%d\n" % os.getpid())
                self._fh.flush()
            except Exception:
                pass
        except Exception as exc:                          # noqa: BLE001
            self.held = False
            if self.logger:
                self.logger.warn("hw 采集锁未取得（%s）：本进程不采 NPU，"
                                 "可能已有另一个 sidecar 在跑" % type(exc).__name__)
        return self.held

    def release(self) -> None:
        try:
            if self._fh is not None:
                import fcntl
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
                self._fh.close()
        except Exception:
            pass
        self._fh = None
        self.held = False


class Runtime:
    """一次 run 的运行时（sidecar 进程或训练进程内单例）。"""

    def __init__(self, cfg: Config, *, role: str = "sidecar",
                 local_rank: Optional[int] = None, global_rank: Optional[int] = None,
                 identity: Optional[NodeIdentity] = None,
                 config_text: Optional[str] = None,
                 started_at_ms: Optional[int] = None,
                 logger: Optional[Logger] = None):
        self.cfg = cfg
        self.role = role
        self.local_rank = local_rank
        self.global_rank = global_rank
        self.logger = logger or Logger("trainlive", cfg.log_level, cfg.log_file)
        self.identity = identity or resolve_identity(cfg.node_id, env=os.environ)
        self.cfg.node_id = self.identity.node_id
        self.node_id = self.identity.node_id
        self.session_id = new_session_id()
        self._state_client_run_id: Optional[str] = None
        self._state_finished = False
        self.client_run_id = cfg.client_run_id or _client_run_id(cfg, self.node_id)
        self.run_name = cfg.run_name or self.client_run_id
        self.project = cfg.project or "default"
        self.started_at_ms = started_at_ms or int(time.time() * 1000)

        self.counters = Counters()
        for k, v in R.empty_counters().items():
            self.counters.set(k, v)
        self.state_dir = os.path.join(cfg.buffer_dir, "state")
        self.run_id: Optional[str] = None
        self._load_state()
        if not cfg.client_run_id and self._state_client_run_id:
            self.client_run_id = self._state_client_run_id
            self.logger.debug("复用上次的 client_run_id=%s（同一训练日志 + 上次未正常收尾 → 断网重放同一 run）"
                              % self.client_run_id)
        elif not cfg.client_run_id:
            self.logger.debug("新建 client_run_id=%s（无可用状态 / 换了训练日志 / 上次已干净收尾）"
                              % self.client_run_id)

        self.wal = WalBuffer(cfg.buffer_dir, max_bytes=cfg.buffer_max_mb * 1024 * 1024,
                             warn_pct=cfg.buffer_warn_pct,
                             drop_to_pct=cfg.buffer_drop_to_pct,
                             logger=self.logger, counters=self.counters)
        self.wal.init_dirs()
        self.transport = Transport(cfg, self.logger, self.counters)
        if cfg.dry_run:
            # F17 dry-run：不联网，请求落盘（docs/02 §7.4）——真实 Transport 被
            # 包在里层但永远不会发起连接；目录默认放在 buffer_dir/dry-run
            dry_dir = cfg.dry_run_dir or os.path.join(cfg.buffer_dir, "dry-run")
            self.logger.info("dry-run 模式：不联网，所有请求落盘到 %s" % dry_dir)
            self.transport = DryRunTransport(self.transport, dry_dir, self.logger)
        self.pipeline = Pipeline(
            wal=self.wal, counters=self.counters, logger=self.logger,
            session_id=self.session_id, node_id=self.node_id,
            clock_provider=lambda: dict(self.transport.clock),
            replay_provider=lambda: self._replay_mode,
            metric_max_records=cfg.metric_max_records,
            metric_max_wait_s=cfg.metric_max_wait_s,
            hw_max_records=cfg.hw_max_records, hw_max_wait_s=cfg.hw_max_wait_s,
            role=role, local_rank=local_rank, hostname=self.identity.hostname,
            client_version=VERSION,
        )
        self.collector: Optional[NpuCollector] = None
        if cfg.hw_enabled:
            self.collector = NpuCollector(
                smi_path=cfg.npu_smi_path, card_count=cfg.hw_card_count,
                fast_interval_s=cfg.hw_interval_s,
                watch_interval_s=cfg.hw_watch_interval_s,
                usages_interval_s=cfg.hw_usages_interval_s,
                usages_cards_per_tick=cfg.hw_usages_cards_per_tick,
                watch_enabled=cfg.hw_watch_enabled,
                buffer_dir=cfg.buffer_dir, logger=self.logger,
                counters=self.counters)
        self.hw_lock = HwLeaderLock(os.path.join(cfg.buffer_dir, "hw.lock"), self.logger)

        if config_text is None and cfg.config_path:
            # 训练 YAML：只做白名单键值抽取（不引 PyYAML），CLI 与 import 两种用法一致
            config_text = read_text(cfg.config_path, limit=1 << 20)
        self.config_summary = extract_config_summary(config_text)
        self.config_text = config_text
        self.config_path = cfg.config_path
        self.script_path = cfg.script_path
        self.log_path = cfg.log_path
        self.checkpoint_root = cfg.checkpoint_root

        # 运行状态（心跳/结束判定用）
        self.last_step: Optional[int] = None
        self.total_steps: Optional[int] = None
        self.consumed_samples: Optional[int] = None
        self.best_loss: Optional[float] = None
        self.hw_sample_seq = 0
        # T1 采样间隔的三个来源：用户配置 / 服务端 hint / 自测建议 → 取最大
        self._hw_user_interval = float(cfg.hw_interval_s)
        self._hw_hint_interval = None
        self._hw_suggested_interval = None
        self.started_monotonic = time.monotonic()
        self._replay_mode = False
        self._finished = False
        self.metrics_enabled = True              # rank_gate 决定（F16：只有 rank0 上报指标）
        self._stopped = threading.Event()        # 采样/tail/心跳停止
        self._sender_stop = threading.Event()    # 发送线程停止（收尾时要等它排空）
        self._threads: list = []
        self._tailer: Optional[LogTailer] = None
        self._atexit_registered = False
        self.failure_excerpt: Optional[str] = None
        self.checkpoint_saved_monotonic: Optional[float] = None
        self.last_data_monotonic: Optional[float] = time.monotonic()
        self._state_dirty = False
        self._drop_event_count = 0
        self._last_drop_event_ts = 0.0
        # client.clock_skew（docs/02 §2.4/§2.11）：P0 事件，|offset| > 5s 时上报
        self._skew_reported_offset: Optional[float] = None
        self._skew_reported_at: float = 0.0

    # ------------------------------------------------------------------
    # 状态持久化（<buffer_dir>/state/session.json）
    # ------------------------------------------------------------------
    def _state_path(self) -> str:
        return os.path.join(self.state_dir, "session.json")

    def _load_state(self) -> None:
        try:
            with open(self._state_path(), "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                self.run_id = data.get("run_id") or None
                self._state_finished = bool(data.get("finished"))
                prev_log = data.get("log_path")
                # 断网重放：**只有同一份训练日志**才复用 client_run_id，否则补发数据会落到另一个 run。
                # 另加一道闸：上次若是干净收尾（finished=True），也必须新建 run ——
                # 否则「上一次训练」会把新训练的指标吸走（真机已踩：新训练挂到 1.5 天前的旧 run 上）。
                same_log = bool(prev_log and self.cfg.log_path and prev_log == self.cfg.log_path)
                if data.get("client_run_id") and same_log and not self._state_finished:
                    self._state_client_run_id = data.get("client_run_id") or None
        except Exception:
            self.run_id = None

    def _save_state(self) -> None:
        try:
            os.makedirs(self.state_dir, exist_ok=True)
            tmp = self._state_path() + ".tmp"
            data = {
                "run_id": self.run_id,
                "client_run_id": self.client_run_id,
                "node_id": self.node_id,
                "session_id": self.session_id,
                "log_path": self.cfg.log_path,
                "finished": self._state_finished,
                "seq": self.pipeline.seq_watermark(),
                "saved_at_unix_ms": int(time.time() * 1000),
            }
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
            os.replace(tmp, self._state_path())
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 启动
    # ------------------------------------------------------------------
    def start(self) -> "Runtime":
        if not self.cfg.enabled:
            self.logger.info("trainlive 已禁用（TRAINLIVE_DISABLE=1）：所有 API 为空操作")
            return self
        self.wal.recover()
        self.wal.purge_dead()
        backlog = self.wal.backlog()
        if backlog["batches"]:
            # 上次没发完的批次：本次以 is_replay=true 回放（服务端单独计数）
            self._replay_mode = True
            self.logger.info("发现 %d 个待发批次（%.1f KB），进入回放模式"
                             % (backlog["batches"], backlog["bytes"] / 1024.0))
        self.pipeline.start()
        self._start_thread(self._sender_loop, "trainlive-sender")
        self._start_thread(self._heartbeat_loop, "trainlive-heartbeat")
        if self.collector is not None and self.hw_lock.acquire():
            self._start_thread(self._hw_loop, "trainlive-hw")
        elif self.collector is not None:
            self.logger.warn("未取得 hw 锁：本进程不上报 NPU 采样（可能已有 sidecar 在跑）")
        if self.log_path:
            self._start_thread(self._tail_loop, "trainlive-tail")
        if not self._atexit_registered:
            atexit.register(_atexit_shutdown)
            self._atexit_registered = True
        if self not in _RUNTIMES:
            _RUNTIMES.append(self)
        self._submit_register()
        self._submit_snapshot()
        if self.cfg.upload_config and self.cfg.config_path:
            self.register_asset("config.yaml", self.cfg.config_path, name="train config")
        if self.cfg.upload_script and self.cfg.script_path:
            self.register_asset("script.sh", self.cfg.script_path, name="launch script")
        self.logger.info("trainlive 启动：%s" % self.cfg.describe())
        return self

    def _start_thread(self, target, name: str) -> None:
        t = threading.Thread(target=self._guard(target, name), name=name, daemon=True)
        t.start()
        self._threads.append(t)

    def _guard(self, target, name: str):
        """线程体兜底：任何异常都被吞掉并计数（不重启，宁可停采也不起风暴）。"""
        def _run():
            try:
                target()
            except Exception as exc:                      # noqa: BLE001
                self.counters.inc("thread_crash_total")
                self.logger.error("线程 %s 异常退出（已忽略，不影响训练）: %s: %s"
                                  % (name, type(exc).__name__, exc))
        return _run

    # ------------------------------------------------------------------
    # 注册 / 快照 / 心跳
    # ------------------------------------------------------------------
    def _submit_register(self) -> None:
        launcher = {
            "script_path": os.path.abspath(self.script_path) if self.script_path else None,
            "script_sha256": sha256_file(self.script_path) if self.script_path else None,
            "log_path": self.log_path,
            "command": _read_cmdline(),
            "cwd": os.getcwd(),
            "env_redacted": _env_redacted(),
        }
        config_block: dict = {"path": self.config_path, "sha256": None,
                              "size_bytes": None, "key_params": self.config_summary}
        if self.config_path:
            try:
                config_block["size_bytes"] = os.path.getsize(self.config_path)
                config_block["sha256"] = sha256_file(self.config_path)
            except Exception:
                pass
        world_size = _world_size()
        rec = R.run_register(
            seq=self.pipeline.next_seq("run"),
            client_run_id=self.client_run_id,
            run_name=self.run_name,
            project=self.project,
            node_id=self.node_id,
            identity=self.identity.evidence(),
            launcher=launcher,
            framework={"name": "MindSpeed-MM", "version": None,
                       "parallel": "FSDP", "optimizer": None,
                       "save_format": self.config_summary.get("save_format")},
            config=config_block,
            expected={"total_steps": self.config_summary.get("train_iters"),
                      "hw_interval_s": self.cfg.hw_interval_s,
                      "metric_keys": list(_metric_keys(self.config_summary))},
            tags=dict(self.cfg.tags),
            started_at_ms=self.started_at_ms,
            world_size=world_size,
        )
        self.pipeline.submit(rec, P0)

    def _submit_snapshot(self) -> None:
        try:
            snap = collect_snapshot(node_id=self.node_id, identity=self.identity,
                                    collector=self.collector,
                                    config_summary=self.config_summary,
                                    hostname=self.identity.hostname,
                                    pod_ip=self.identity.pod_ip)
            rec = R.sys_snapshot(seq=self.pipeline.next_seq("sys"), node_id=self.node_id,
                                 **snap)
            self.pipeline.submit(rec, P1)
        except Exception as exc:                          # noqa: BLE001
            self.logger.warn("sys.snapshot 采集失败（已忽略）: %s: %s"
                             % (type(exc).__name__, exc))

    def _heartbeat_record(self) -> dict:
        st = self.collector.status() if self.collector is not None else {}
        backlog = self.wal.backlog() if self.wal.enabled else {"batches": 0, "bytes": 0}
        snap = self.counters.snapshot()
        snap["buffer_backlog_batches"] = backlog["batches"]
        snap["buffer_backlog_bytes"] = backlog["bytes"]
        snap["batches_replayed_total"] = snap.get("batches_replayed_total", 0)
        return R.run_heartbeat(
            seq=self.pipeline.next_seq("run"),
            status="running",
            last_step=self.last_step,
            total_steps=self.total_steps,
            consumed_samples=self.consumed_samples,
            counters=snap,
            client_state={
                "hw_interval_s": self.cfg.hw_interval_s,
                "hw_watch_interval_s": self.cfg.hw_watch_interval_s,
                "hw_usages_interval_s": self.cfg.hw_usages_interval_s,
                "buffer_enabled": bool(self.wal.enabled),
                "buffer_dir_free_bytes": _free_bytes(self.cfg.buffer_dir),
                "npu": st,
                "run_id_known": self.run_id is not None,
            },
        )

    def _heartbeat_loop(self) -> None:
        last_snap = time.monotonic()
        last_clock = 0.0
        while not self._stopped.is_set():
            try:
                self.pipeline.submit(self._heartbeat_record(), P1)
                self._save_state()
            except Exception:
                self.counters.inc("heartbeat_errors_total")
            now = time.monotonic()
            if now - last_clock > 300.0:
                last_clock = now
                try:
                    self.transport.sync_clock()
                except Exception:
                    pass
                self._check_clock_skew()
            if now - last_snap > self.cfg.sys_snapshot_interval_s:
                last_snap = now
                self._submit_snapshot()
            self._stopped.wait(max(1.0, self.cfg.heartbeat_interval_s))

    # ------------------------------------------------------------------
    # NPU 采样（daemon 线程）
    # ------------------------------------------------------------------
    def _hw_loop(self) -> None:
        assert self.collector is not None
        # 启动自测（耗时/卡数/权限）：只做一次，结果进 sys.snapshot 与心跳
        try:
            status = self.collector.selftest()
            self.npu_status = status
            self._hw_suggested_interval = status.get("suggested_interval_s")
            self._refresh_hw_interval("自测 npu-smi info=%sms"
                                      % status.get("timings", {}).get("info_ms"))
            self.logger.info("NPU 采集自测：%s" % json.dumps(status, ensure_ascii=False))
            self._submit_snapshot()
        except Exception as exc:                                # noqa: BLE001
            self.logger.warn("NPU 自测失败（继续降级采集）: %s: %s"
                             % (type(exc).__name__, exc))
        while not self._stopped.is_set():
            t0 = time.monotonic()
            try:
                snap = self.collector.collect()
                if not snap.get("cards"):
                    # npu-smi 不可用/无卡：空 cards 的 hw.sample 会被服务端拒（empty: cards），
                    # 也会掩盖"采不到"的事实 → 直接不发，只计数。
                    self.counters.inc("hw_skipped_no_cards_total")
                    self.logger.debug("本次 NPU 采样无卡，跳过 hw.sample（npu-smi 不可用？）")
                    elapsed = time.monotonic() - t0
                    self._stopped.wait(max(0.5, self.cfg.hw_interval_s - elapsed))
                    continue
                self.hw_sample_seq += 1
                rec = R.hw_sample(
                    seq=self.pipeline.next_seq("hw"),
                    node_id=self.node_id,
                    sample_seq=self.hw_sample_seq,
                    interval_s=self.cfg.hw_interval_s,
                    sample_duration_ms=snap.get("sample_duration_ms"),
                    partial=bool(snap.get("partial")),
                    cards=snap.get("cards") or [],
                    host=snap.get("host") or {},
                )
                self.pipeline.submit(rec, P2)
            except Exception as exc:                            # noqa: BLE001
                self.counters.inc("npu_collect_errors_total")
                self.logger.warn("NPU 采样异常（已忽略）: %s: %s"
                                 % (type(exc).__name__, exc))
            elapsed = time.monotonic() - t0
            self._stopped.wait(max(0.5, self.cfg.hw_interval_s - elapsed))

    # ------------------------------------------------------------------
    # 日志 tail（daemon 线程）
    # ------------------------------------------------------------------
    def _tail_loop(self) -> None:
        assert self.log_path
        if not wait_for_file(self.log_path, timeout_s=60.0):
            self.logger.warn("日志文件 60s 内未出现：%s（继续等待）" % self.log_path)
        parser = LogParser()
        tailer = LogTailer(self.log_path, from_start=self.cfg.from_start,
                           poll_interval_s=self.cfg.poll_interval_s, logger=self.logger)
        self._tailer = tailer
        self.logger.info("开始跟踪训练日志：%s（from_start=%s）"
                         % (self.log_path, self.cfg.from_start))

        def on_line(line: str) -> None:
            self.last_data_monotonic = time.monotonic()
            for item in parser.feed(line):
                self._handle_item(item)

        while not self._stopped.is_set():
            try:
                tailer.follow(self._stopped, on_line)
            except Exception as exc:                            # noqa: BLE001
                self.counters.inc("tail_errors_total")
                self.logger.warn("tail 异常（2s 后重试）: %s: %s" % (type(exc).__name__, exc))
                self._stopped.wait(2.0)
        try:
            tailer.close()
        except Exception:
            pass

    def _handle_item(self, item: dict) -> None:
        kind = item.get("kind")
        try:
            if kind == "metric":
                row = item["row"]
                self.last_step = row["step"]
                self.total_steps = row["total"]
                self.consumed_samples = row["consumed_samples"]
                loss = safe_float(row.get("loss"))
                if loss is not None and (self.best_loss is None or loss < self.best_loss):
                    self.best_loss = loss
                rec = R.metrics(seq=self.pipeline.next_seq("train"), stream="train",
                                step=row["step"], values=_metric_values(row))
                self.pipeline.submit(rec, P1)
                self.logger.debug("解析到训练点 step=%s/%s loss=%s lr=%s grad_norm=%s "
                                  "iter_ms=%s samples=%s"
                                  % (row["step"], row["total"], row["loss"],
                                     row["learning_rate"], row["grad_norm"],
                                     row["iteration_time_ms"],
                                     row["consumed_samples"]))
            elif kind == "val":
                rec = R.metrics(seq=self.pipeline.next_seq("val"), stream="val",
                                step=item["step"], values={"val/loss": item["loss"]})
                self.pipeline.submit(rec, P1)
                self.logger.debug("解析到验证点 step=%s val/loss=%s steps=%s"
                                  % (item["step"], item["loss"], item.get("steps")))
            elif kind == "checkpoint":
                self.checkpoint_saved_monotonic = time.monotonic()
                payload = {"path": None, "save_root": self.checkpoint_root}
                fields = None
                if self.checkpoint_root:
                    try:
                        fields = register_checkpoint_fields(
                            self.checkpoint_root, int(item["step"]),
                            expected_shards=_expected_shards(),
                            node_id=self.node_id)
                        payload.update({k: fields.get(k) for k in
                                        ("path", "size_bytes", "file_count",
                                         "manifest_sha256", "ready")})
                        payload["save_root"] = self.checkpoint_root
                    except Exception:
                        fields = None
                ev = R.event(seq=self.pipeline.next_seq("events"),
                             kind="checkpoint.saved", severity="info",
                             step=item["step"], message=item.get("message"),
                             payload=payload)
                self.pipeline.submit(ev, P1)
                self.logger.debug("解析到 checkpoint 事件 step=%s path=%s ready=%s"
                                  % (item["step"], payload.get("path"),
                                     payload.get("ready")))
                if (fields and fields.get("path") and fields.get("ready")
                        and self.cfg.register_assets):
                    self._register_asset_from_fields(fields)      # 关键 checkpoint 事件
            elif kind == "failure":
                self.failure_excerpt = item.get("excerpt")
                ev = R.event(seq=self.pipeline.next_seq("events"), kind="run.failed",
                             severity="error", message=item.get("excerpt"),
                             payload={"error_excerpt": item.get("excerpt")})
                self.pipeline.submit(ev, P0)
            elif kind == "oom":
                ev = R.event(seq=self.pipeline.next_seq("events"), kind="train.oom",
                             severity="error", message=item.get("excerpt"),
                             payload={"excerpt": item.get("excerpt")})
                self.pipeline.submit(ev, P0)
            elif kind == "nan_loss":
                ev = R.event(seq=self.pipeline.next_seq("events"), kind="train.nan_loss",
                             severity="warn", step=self.last_step,
                             payload={"raw_token": item.get("token")})
                self.pipeline.submit(ev, P1)
            elif kind == "parse_miss":
                self.counters.inc("parse_miss_total")
                ev = R.event(seq=self.pipeline.next_seq("events"),
                             kind="client.parser_miss", severity="warn",
                             payload={"sample_line": item.get("sample"),
                                      "miss_count": item.get("miss_count")})
                self.pipeline.submit(ev, P3)
            elif kind == "step_regression":
                ev = R.event(seq=self.pipeline.next_seq("events"),
                             kind="client.parser_miss", severity="warn",
                             payload={"reason": "step_regression",
                                      "step": item.get("step"),
                                      "last_step": item.get("last_step")})
                self.pipeline.submit(ev, P1)
            elif kind == "train_end":
                self.logger.info("日志中出现 EXIT_CODE=（wrapper 结束标志）")
        except Exception as exc:                                # noqa: BLE001
            self.counters.inc("handle_item_errors_total")
            self.logger.warn("解析事件处理失败（已忽略）: %s: %s"
                             % (type(exc).__name__, exc))

    def _register_asset_from_fields(self, fields: dict) -> None:
        rec = R.asset_register(
            seq=self.pipeline.next_seq("asset"), asset_id=None, kind="checkpoint.dcp",
            name=fields.get("name") or "checkpoint", path=fields.get("path") or "",
            location=fields.get("location") or {}, size_bytes=fields.get("size_bytes"),
            file_count=fields.get("file_count"),
            largest_file_bytes=fields.get("largest_file_bytes"),
            manifest_sha256=fields.get("manifest_sha256"), step=fields.get("step"),
            format="dcp", keep=True,
            tags={"readiness": "ok" if fields.get("ready") else "incomplete"},
            created_at_ms=int(time.time() * 1000))
        self.pipeline.submit(rec, P0)
        self.logger.info("登记 checkpoint 资产：%s（%.1f GB / %s 文件）"
                         % (rec["path"], (rec.get("size_bytes") or 0) / 1e9,
                            rec.get("file_count")))

    # ------------------------------------------------------------------
    # 发送线程
    # ------------------------------------------------------------------
    def _sender_loop(self) -> None:
        backoff_until = 0.0
        while not self._sender_stop.is_set():
            now = time.monotonic()
            if now < backoff_until:
                self._sender_stop.wait(min(1.0, backoff_until - now))
                continue
            paths = self.wal.pending_paths() if self.wal.enabled else []
            if not paths:
                if self.wal.enabled and self.wal.inflight_count() == 0 and self._replay_mode:
                    self._replay_mode = False
                    self.logger.info("WAL 已清空，退出回放模式")
                self._sender_stop.wait(0.1)
                continue
            path = paths[0]
            info = self.wal.parse_name(path)
            leased = self.wal.lease(path)
            if not leased:
                continue
            try:
                blob = self.wal.read_batch(leased)
                if blob is None:
                    self.wal.bury(leased, "unreadable")
                    continue
                env = _decode_envelope(blob)
                if env is None:
                    self.wal.bury(leased, "invalid_json")
                    self.counters.inc("invalid_batch_total")
                    continue
                attempts = int(info.get("attempts", 0))
                if self.logger:
                    self.logger.debug("发送批次 %s（stream=%s records=%d 第%d次尝试）"
                                      % (env.get("batch_id"), env.get("stream"),
                                         len(env.get("records") or []), attempts + 1))
                resp, done = self._send_envelope(env, blob, attempts)
                if done:
                    self.wal.ack(leased)
                    if self.logger:
                        self.logger.debug("批次 %s 已确认（status=%s duplicate=%s）"
                                          % (env.get("batch_id"), resp.status,
                                             resp.body.get("duplicate")))
                    continue
                # --- 失败处理 ---
                kind = resp.kind
                if kind == "too_large":
                    if self._split_batch(env, leased):
                        continue
                    self.wal.bury(leased, "payload_too_large")
                    continue
                if kind in ("http4xx",):
                    self.wal.bury(leased, "http_4xx:%s" % (resp.error or ""))
                    self._drop_event_count += len(env.get("records") or [])
                    self._emit_drop_event_throttled(resp.error)
                    continue
                attempts += 1
                if attempts >= self.cfg.max_attempts:
                    self.wal.bury(leased, "max_attempts:%s" % kind)
                    continue
                self.wal.nack(leased, attempts)
                self._replay_mode = True
                delay = self._backoff_delay(attempts, resp)
                backoff_until = time.monotonic() + delay
                if self.logger:
                    self.logger.warn("批次发送失败（第 %d 次，%s），%.1fs 后重试: %s"
                                     % (attempts, kind, delay, resp.error))
            except Exception as exc:                            # noqa: BLE001
                self.counters.inc("sender_errors_total")
                self.logger.warn("sender 异常（已忽略该批）: %s: %s"
                                 % (type(exc).__name__, exc))
                try:
                    self.wal.nack(leased, int(info.get("attempts", 0)) + 1)
                except Exception:
                    pass
                backoff_until = time.monotonic() + 1.0
        self.transport.close()

    def _backoff_delay(self, attempts: int, resp: Any) -> float:
        if getattr(resp, "retry_after_s", None):
            return min(float(resp.retry_after_s), self.cfg.backoff_cap_s)
        base = self.cfg.backoff_base_s * (2 ** min(attempts, 8))
        jitter = 0.5 + random.random()
        return min(self.cfg.backoff_cap_s, base * jitter)

    def _throttle_replay(self, nbytes: int) -> None:
        rate = max(1, int(self.cfg.replay_rate_max_bps))
        if self._replay_mode and nbytes > 0:
            delay = min(2.0, nbytes / float(rate))
            if delay > 0.01:
                time.sleep(delay)

    def _send_envelope(self, env: dict, blob: bytes, attempts: int) -> tuple:
        """发送一个批次。返回 (Response, done)。done=True 表示已终结（ack/bury）。"""
        recs = env.get("records") or []
        types = [r.get("type") for r in recs]
        is_replay = bool(env.get("is_replay"))
        if self._replay_mode and not is_replay:
            # 崩溃/断网残留批次：发送时补正 is_replay（信封与 X-TL-Replay 头保持一致）
            is_replay = True
            env = dict(env)
            env["is_replay"] = True
            try:
                blob = gzip.compress(json_dumps_strict(env), 6)
            except Exception:
                pass
        self._throttle_replay(len(blob))

        if "run.register" in types:
            reg = next(r for r in recs if r.get("type") == "run.register")
            resp = self.transport.post_register(reg)
            if resp.ok:
                rid = resp.body.get("run_id")
                if rid:
                    self.run_id = str(rid)
                    self._save_state()
                self.logger.info("run 注册成功：run_id=%s client_run_id=%s created=%s"
                                 % (self.run_id, self.client_run_id,
                                    resp.body.get("created")))
                return resp, True
            return resp, False

        if "run.finish" in types and self.run_id:
            fin = next(r for r in recs if r.get("type") == "run.finish")
            resp = self.transport.post_finish(self.run_id, fin)
            if resp.ok:
                self.logger.info("run.finish 已送达（status=%s）" % fin.get("status"))
                return resp, True
            return resp, False

        if "run.heartbeat" in types and self.run_id and len(recs) == 1:
            resp = self.transport.post_heartbeat(self.run_id, recs[0])
            if resp.ok:
                return resp, True
            return resp, False

        resp = self.transport.post_batch(blob, run_id=self.run_id,
                                         client_run_id=self.client_run_id,
                                         is_replay=is_replay,
                                         session_id=self.session_id)
        if resp.ok:
            rid = resp.body.get("run_id")
            if rid and not self.run_id:
                self.run_id = str(rid)
                self._save_state()
            self._apply_hints(resp.body.get("hints"))
            applied = resp.body.get("applied") or {}
            n = sum(int(v) for v in applied.values()) if isinstance(applied, dict) else 0
            self.counters.inc("records_sent_total", n or len(recs))
            rejected = resp.body.get("rejected") or []
            if rejected:
                self.counters.inc("rejected_records_total", len(rejected))
                self.logger.warn("服务端拒绝了 %d 条记录（已计入 rejected_records_total）"
                                 % len(rejected))
            if is_replay or resp.body.get("duplicate"):
                if resp.body.get("duplicate"):
                    self.counters.inc("duplicate_batches_total")
                if is_replay:
                    self.counters.inc("batches_replayed_total")
            return resp, True
        return resp, False

    SKEW_WARN_MS = 5000.0          # docs/02 §2.4：|offset| > 5 s ⇒ client.clock_skew(warn)
    SKEW_ERROR_MS = 300000.0       # docs/03 §3.8：> 5 min ⇒ severity=error
    SKEW_REREPORT_MS = 2000.0      # 偏移变化超过该值才重复上报
    SKEW_REREPORT_S = 6 * 3600.0   # 或每 6 小时提醒一次

    def _check_clock_skew(self) -> Optional[dict]:
        """时钟偏移超阈值 → 发 P0 事件 `client.clock_skew`（docs/02 §2.4/§2.11）。

        为什么必须有：CP0 实测比 cpu75 慢 **7.3 s**（容器无 CAP_SYS_TIME、无 chrony，
        改不了钟）。契约要求把"时间轴怪"变成**可解释状态**（UI 黄色角标），
        而不是让人怀疑数据造假；客户端只报告事实 + 已上报的 offset，**不改节点时间**。
        """
        try:
            clock = dict(self.transport.clock or {})
            off = clock.get("offset_ms")
            if not isinstance(off, (int, float)):
                return None
            off = float(off)
            if abs(off) <= self.SKEW_WARN_MS:
                return None
            now = time.monotonic()
            prev = self._skew_reported_offset
            if prev is not None and abs(off - prev) <= self.SKEW_REREPORT_MS and \
                    (now - self._skew_reported_at) < self.SKEW_REREPORT_S:
                return None                      # 去重：偏移没明显变化就不刷事件
            severity = "error" if abs(off) > self.SKEW_ERROR_MS else "warn"
            self._skew_reported_offset = off
            self._skew_reported_at = now
            ev = R.event(
                seq=self.pipeline.next_seq("events"), kind="client.clock_skew",
                severity=severity,
                payload={"offset_ms": round(off, 3),
                         "action": "reported_only",
                         "rtt_ms": clock.get("rtt_ms"),
                         "threshold_ms": self.SKEW_WARN_MS,
                         "node_clock": "ahead" if off < 0 else "behind",
                         "note": "节点时钟与服务器存在固定偏置；数据用 offset 校正，"
                                 "客户端不修改节点时间（容器无 CAP_SYS_TIME）"},
                message="节点时钟与服务器相差 %.1f s（>%.0f s 阈值），已如实上报 offset"
                        % (off / 1000.0, self.SKEW_WARN_MS / 1000.0))
            self.pipeline.submit(ev, P0)
            self.logger.warn("时钟偏移 %.1f s 超阈值，已上报 client.clock_skew（%s）"
                             % (off / 1000.0, severity))
            return ev
        except Exception as exc:                              # noqa: BLE001
            self.logger.debug("时钟偏移检查失败（已忽略）: %s" % type(exc).__name__)
            return None

    def hw_interval_effective(self) -> float:
        """生效的 T1 间隔 = max(用户配置, 服务端 hint, 自测建议)。

        理由：`npu-smi info` 单次 1.14–1.35 s，5 s 间隔就是 ~27% 的常驻开销，
        训练节点上不该这么打。取 max 保证任何一方认为"太密"时都会放宽。
        """
        vals = [self._hw_user_interval]
        if self._hw_hint_interval:
            vals.append(float(self._hw_hint_interval))
        if self._hw_suggested_interval:
            vals.append(float(self._hw_suggested_interval))
        return max(vals)

    def _decider(self) -> str:
        best = self.hw_interval_effective()
        if self._hw_suggested_interval and abs(best - self._hw_suggested_interval) < 1e-9:
            return "selftest"
        if self._hw_hint_interval and abs(best - self._hw_hint_interval) < 1e-9:
            return "server_hint"
        return "user_config"

    def _refresh_hw_interval(self, why: str) -> None:
        eff = self.hw_interval_effective()
        if abs(eff - self.cfg.hw_interval_s) > 1e-9:
            self.cfg.hw_interval_s = eff
            if self.collector is not None:
                self.collector.fast_interval_s = eff
            self.logger.info(
                "T1 采样间隔生效值 %.1fs（user=%.1fs hint=%s selftest=%s，由 %s 决定；%s）"
                % (eff, self._hw_user_interval,
                   ("%.1fs" % self._hw_hint_interval) if self._hw_hint_interval else "无",
                   ("%.1fs" % self._hw_suggested_interval)
                   if self._hw_suggested_interval else "无",
                   self._decider(), why))

    def _apply_hints(self, hints: Any) -> None:
        """服务端 hints（docs/02 §2.1）：允许运行中调整采样间隔。"""
        if not isinstance(hints, dict):
            return
        try:
            v = safe_float(hints.get("hw_interval_s"))
            if v and v >= 1.0 and v != self._hw_hint_interval:
                prev = self.cfg.hw_interval_s
                self._hw_hint_interval = float(v)
                self._refresh_hw_interval("服务端 hints=%s" % v)
                if abs(self.cfg.hw_interval_s - prev) < 1e-9:
                    self.logger.info("服务端 hint=%ss 低于当前生效值，保持不变" % v)
        except Exception:
            pass
        ra = hints.get("retry_after_ms")
        if isinstance(ra, (int, float)) and ra > 0:
            time.sleep(min(5.0, float(ra) / 1000.0))

    def _split_batch(self, env: dict, leased: str) -> bool:
        """413：把批次一分为二重新入队（不算失败，docs/02 §6.6）。"""
        recs = env.get("records") or []
        if len(recs) < 2:
            return False
        mid = len(recs) // 2
        ok = True
        for part in (recs[:mid], recs[mid:]):
            try:
                sub = dict(env)
                sub["records"] = part
                sub["batch_id"] = new_id()
                sub["seq_lo"] = min(int(r.get("seq", 0)) for r in part)
                sub["seq_hi"] = max(int(r.get("seq", 0)) for r in part)
                blob = json_dumps_strict(sub)
                self.wal.write_batch(sub.get("stream") or "mixed", sub["seq_lo"],
                                     sub["batch_id"], gzip.compress(blob, 6))
            except Exception:
                ok = False
        if ok:
            self.wal.ack(leased)
            self.counters.inc("batches_split_total")
        return ok

    def _emit_drop_event_throttled(self, error: Optional[str]) -> None:
        """4xx 丢弃事件限速：最多每 30 s 一条（否则 404 风暴会自我放大）。"""
        now = time.monotonic()
        if now - self._last_drop_event_ts < 30.0:
            return
        count, self._drop_event_count = self._drop_event_count, 0
        self._last_drop_event_ts = now
        self._emit_local_event("client.buffer_dropped", severity="warn",
                               payload={"reason": "http_4xx", "count": count,
                                        "error": error})

    def _emit_local_event(self, kind: str, *, severity: str = "warn",
                          payload: Optional[dict] = None, step: Optional[int] = None) -> None:
        try:
            self.pipeline.submit(R.event(seq=self.pipeline.next_seq("events"), kind=kind,
                                         severity=severity, step=step, payload=payload))
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 对外 API（调用方路径）
    # ------------------------------------------------------------------
    def submit_metrics(self, step: int, values: Mapping, *, stream: str = "train") -> bool:
        if not self.cfg.enabled or self._finished or not self.metrics_enabled:
            return False
        try:
            rec = R.metrics(seq=self.pipeline.next_seq(stream), stream=stream,
                            step=int(step), values=values)
            if not rec.get("values"):
                return False
            return self.pipeline.submit(rec, P1)
        except Exception:
            self.counters.inc("api_errors_total")
            return False

    def submit_event(self, kind: str, *, step: Optional[int] = None,
                     severity: str = "info", message: Optional[str] = None,
                     payload: Optional[Mapping] = None) -> bool:
        if not self.cfg.enabled or self._finished:
            return False
        try:
            rec = R.event(seq=self.pipeline.next_seq("events"), kind=kind,
                          severity=severity, step=step, message=message,
                          payload=payload)
            return self.pipeline.submit(rec)
        except Exception:
            self.counters.inc("api_errors_total")
            return False

    def register_asset(self, kind: str, path: str, *, step: Optional[int] = None,
                       name: Optional[str] = None, keep: bool = False,
                       compute_manifest: bool = True,
                       model_ref: Optional[Mapping] = None) -> Optional[str]:
        """登记资产。目录清单（可能几十万文件）**在后台 daemon 线程算**，
        调用方只生成 asset_id 并立即返回（docs/02 §4.5-8）。"""
        if not self.cfg.enabled or self._finished:
            return None
        asset_id = new_id()
        try:
            is_dir = os.path.isdir(str(path))
        except Exception:
            is_dir = False
        if not os.path.exists(str(path)):
            self.counters.inc("asset_skipped_missing_path_total")
            self.logger.warn("跳过资产登记（路径不存在）：%s" % path)
            return None
        if compute_manifest and is_dir:
            t = threading.Thread(
                target=self._guard(self._asset_worker),
                args=(asset_id, kind, str(path), step, name, keep, model_ref),
                name="trainlive-asset", daemon=True)
            t.start()
            self._threads.append(t)
            return asset_id
        try:
            from .assets import classify_storage, file_sha256
            size = None
            largest = None
            manifest_sha = None
            fcount = None
            try:
                if os.path.exists(str(path)):
                    size = os.path.getsize(str(path))
                    largest = size
                    fcount = 1
                    if compute_manifest:
                        manifest_sha = file_sha256(str(path))
            except Exception:
                pass
            rec = R.asset_register(
                seq=self.pipeline.next_seq("asset"), asset_id=asset_id, kind=kind,
                name=name or os.path.basename(str(path).rstrip("/")), path=str(path),
                location=classify_storage(str(path), node_id=self.node_id),
                size_bytes=size, file_count=fcount,
                largest_file_bytes=largest, manifest_sha256=manifest_sha, step=step,
                format=(kind.split(".")[-1] if kind.startswith("checkpoint.") else None),
                keep=keep, model_ref=model_ref,
                created_at_ms=int(time.time() * 1000))
            self.pipeline.submit(rec, P0)
            return asset_id
        except Exception:
            self.counters.inc("api_errors_total")
            return None

    def _asset_worker(self, asset_id: str, kind: str, path: str,
                      step: Optional[int], name: Optional[str], keep: bool,
                      model_ref: Optional[Mapping]) -> None:
        from .assets import classify_storage, dir_manifest
        man = dir_manifest(path, timeout_s=60.0)
        rec = R.asset_register(
            seq=self.pipeline.next_seq("asset"), asset_id=asset_id, kind=kind,
            name=name or os.path.basename(path.rstrip("/")), path=os.path.realpath(path),
            location=classify_storage(path, node_id=self.node_id),
            size_bytes=man.get("size_bytes"),
            file_count=man.get("file_count"),
            largest_file_bytes=man.get("largest_file_bytes"),
            manifest_sha256=man.get("manifest_sha256"), step=step,
            format=(kind.split(".")[-1] if kind.startswith("checkpoint.") else None),
            keep=keep, model_ref=model_ref,
            created_at_ms=int(time.time() * 1000),
            extra={"manifest_partial": bool(man.get("partial")),
                   "manifest_elapsed_ms": man.get("elapsed_ms")})
        self.pipeline.submit(rec, P0)

    def register_dataset(self, name: str, path: str, *, role: str,
                         fmt: Optional[str] = None, meta: Optional[Mapping] = None,
                         tags: Optional[Sequence[str]] = None,
                         scan_lines: int = 100) -> Optional[str]:
        if not self.cfg.enabled or self._finished:
            return None
        try:
            from .datasets import describe_dataset
            info = describe_dataset(path, fmt=fmt, scan_lines=scan_lines,
                                    node_id=self.node_id)
            if not info.get("sha256"):
                # 服务端 dataset.register 要求 sha256（64 hex）；缺了会整批 400。
                # 宁可本地不登记 + 明确告警，也不要把毒丸记录塞进批次。
                self.counters.inc("dataset_skipped_no_sha256_total")
                self.logger.warn("跳过数据集登记（算不出 sha256，可能是超大文件）：%s"
                                 % path)
                return None
            rec = R.dataset_register(
                seq=self.pipeline.next_seq("dataset"), dataset_id=new_id(), name=name,
                role=role, fmt=info.get("format") or fmt or "other", path=str(path),
                location=info.get("location") or {}, file_count=info.get("file_count"),
                size_bytes=info.get("size_bytes"), sha256=info.get("sha256"),
                num_samples=info.get("num_samples"), schema=info.get("schema"),
                meta=meta, tags=tags)
            self.pipeline.submit(rec, P1)
            return rec["dataset_id"]
        except Exception:
            self.counters.inc("api_errors_total")
            return None

    def heartbeat(self) -> None:
        if not self.cfg.enabled:
            return
        try:
            self.pipeline.submit(self._heartbeat_record(), P1)
        except Exception:
            pass

    def log_system_snapshot(self, force: bool = False) -> None:
        if not self.cfg.enabled:
            return
        self._submit_snapshot()

    # ------------------------------------------------------------------
    # 结束判定（F8）与收尾
    # ------------------------------------------------------------------
    def finish_conditions(self, *, idle_s: Optional[float] = None) -> dict:
        """F8 结束判定：达到 total_iters + checkpoint 落盘 + 日志静默 三条件组合。"""
        idle = time.monotonic() - (self.last_data_monotonic or time.monotonic())
        idle_s = self.cfg.finish_idle_gap_s if idle_s is None else idle_s
        reached = bool(self.total_steps) and self.last_step is not None and \
            self.last_step >= self.total_steps
        ckpt_saved = self.checkpoint_saved_monotonic is not None
        silent = idle >= idle_s
        return {"reached_total": reached, "checkpoint_saved": ckpt_saved,
                "log_silent": silent, "idle_s": round(idle, 1),
                "last_step": self.last_step, "total_steps": self.total_steps,
                "done": bool(reached and ckpt_saved and silent)}

    def finish(self, status: str = "finished", *, exit_code: Optional[int] = None,
               summary: Optional[Mapping] = None, drain_s: float = 0.0) -> None:
        """收尾：flush 内存队列 → 发 run.finish → （可选）等 WAL 排空 → 停线程。

        **永不抛异常；等待有硬上限**（导入模式 `drain_s=0`：只保证数据落盘，
        剩余批次留给下次启动回放；sidecar 模式给几十秒把数据真正发出去）。
        """
        if self._finished:
            return
        self._finished = True
        try:
            self._stopped.set()                     # 停采样/tail/心跳
            for t in list(self._threads):
                if t.name in ("trainlive-hw", "trainlive-tail", "trainlive-heartbeat"):
                    t.join(timeout=0.5)
            self.pipeline.flush(timeout_s=self.cfg.flush_timeout_s)     # ≤2s
            counters = self.counters.snapshot()
            try:
                backlog = self.wal.backlog()
                counters["buffer_backlog_batches"] = backlog["batches"]
                counters["buffer_backlog_bytes"] = backlog["bytes"]
            except Exception:
                pass
            fin = R.run_finish(
                seq=self.pipeline.next_seq("run"), status=status, exit_code=exit_code,
                started_at_ms=self.started_at_ms, last_step=self.last_step,
                total_steps=self.total_steps,
                best_metric=({"name": "train/loss", "value": self.best_loss,
                              "step": self.last_step} if self.best_loss is not None
                             else None),
                summary=dict(summary or {}), counters=counters,
                finished_at_ms=int(time.time() * 1000))
            self.pipeline.submit(fin, P0)
            self.pipeline.flush(timeout_s=self.cfg.flush_timeout_s)
            # 标记「干净收尾」：下次启动不复用本次 client_run_id，必须新建 run
            self._state_finished = True
            self._save_state()
            # 等待把收尾批次真正发出去：预算 = max(drain_s, flush_timeout_s)，
            # 导入模式下默认 2 s（docs/02 §4.3 契约 3：finish 的等待上限 = flush(2.0)）
            self._wait_drain(drain_s if drain_s > 0 else self.cfg.flush_timeout_s)
            self.pipeline.stop(timeout_s=min(2.0, self.cfg.flush_timeout_s))
            self._sender_stop.set()
            for t in list(self._threads):
                if t.name == "trainlive-sender":
                    t.join(timeout=2.0)
            if self._tailer is not None:
                self._tailer.close()
            self.hw_lock.release()
            self.logger.info("trainlive 收尾完成（status=%s，WAL 剩余 %s 批）"
                             % (status, self.wal.backlog()["batches"]))
        except Exception as exc:                            # noqa: BLE001
            try:
                self.logger.warn("收尾异常（已忽略）: %s: %s" % (type(exc).__name__, exc))
            except Exception:
                pass

    def _wait_drain(self, timeout_s: float) -> bool:
        deadline = time.monotonic() + max(0.0, timeout_s)
        while time.monotonic() < deadline:
            try:
                if self.wal.backlog()["batches"] == 0:
                    return True
            except Exception:
                return False
            time.sleep(0.1)
        return False

    def close(self, budget_s: float = 0.5) -> None:
        """硬关闭：停线程、关连接、释放锁（测试清理与异常收尾用）。永不抛异常。"""
        try:
            self._stopped.set()
            self._sender_stop.set()
            self.pipeline._stop.set()                          # noqa: SLF001
            self.pipeline._wake.set()                          # noqa: SLF001
        except Exception:
            pass
        for t in list(self._threads):
            try:
                t.join(timeout=max(0.0, budget_s))
            except Exception:
                pass
        try:
            self.transport.close()
        except Exception:
            pass
        try:
            self.wal.close() if hasattr(self.wal, "close") else None
        except Exception:
            pass
        try:
            self.hw_lock.release()
        except Exception:
            pass
        try:
            if self in _RUNTIMES:
                _RUNTIMES.remove(self)
        except Exception:
            pass

    def shutdown_quick(self, budget_s: float = 2.0) -> None:
        """atexit 用：最多 `budget_s` 秒，把内存数据落盘后直接返回。"""
        if self._finished:
            return
        deadline = time.monotonic() + max(0.0, budget_s)
        try:
            self._stopped.set()
            remain = max(0.1, deadline - time.monotonic())
            self.pipeline.flush(timeout_s=remain)
        except Exception:
            pass
        try:
            remain = max(0.1, deadline - time.monotonic())
            self.pipeline.stop(timeout_s=remain)
        except Exception:
            pass
        try:
            self._sender_stop.set()
        except Exception:
            pass
        try:
            self.hw_lock.release()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 全局单例（import 模式）
# ---------------------------------------------------------------------------

_RUNTIMES: list = []
_CURRENT: Optional[Runtime] = None
_LOCK = threading.Lock()


def set_current(rt: Optional[Runtime]) -> None:
    global _CURRENT
    _CURRENT = rt


def current_runtime() -> Optional[Runtime]:
    return _CURRENT


def _atexit_shutdown() -> None:
    """atexit：总预算 2 s（docs/02 §4.5-3），超时即放弃；未发数据留在磁盘。"""
    deadline = time.monotonic() + 2.0
    for rt in list(_RUNTIMES):
        try:
            remain = max(0.05, deadline - time.monotonic())
            rt.shutdown_quick(budget_s=remain)
        except Exception:
            pass
    _RUNTIMES.clear()


class _NullPipeline:
    def flush(self, timeout_s: float = 2.0) -> bool:
        return True

    def stop(self, timeout_s: float = 2.0) -> bool:
        return True


class NullRuntime:
    """`enabled=False` 或初始化失败时的空操作替身（所有 API 安全、无 IO）。"""

    def __init__(self, cfg: Optional[Config] = None, node_id: str = "unknown",
                 client_run_id: str = "disabled"):
        self.cfg = cfg or Config(enabled=False)
        self.run_id: Optional[str] = None
        self.client_run_id = client_run_id
        self.session_id = "disabled"
        self.node_id = node_id
        self.metrics_enabled = False
        self.pipeline = _NullPipeline()
        self.counters = Counters()
        self.wal = None
        self.logger = Logger("trainlive")

    def submit_metrics(self, *a, **kw) -> bool:
        return False

    def submit_event(self, *a, **kw) -> bool:
        return False

    def register_asset(self, *a, **kw) -> Optional[str]:
        return None

    def register_dataset(self, *a, **kw) -> Optional[str]:
        return None

    def heartbeat(self) -> None:
        return None

    def log_system_snapshot(self, force: bool = False) -> None:
        return None

    def finish(self, *a, **kw) -> None:
        return None

    def start(self) -> "NullRuntime":
        return self


class RunHandle:
    """`trainlive.init()` 返回的句柄；也是上下文管理器。"""
    def __init__(self, runtime: Runtime):
        self._rt = runtime

    # --- 属性 ---
    @property
    def run_id(self) -> Optional[str]:
        return self._rt.run_id

    @property
    def client_run_id(self) -> str:
        return self._rt.client_run_id

    @property
    def session_id(self) -> str:
        return self._rt.session_id

    @property
    def node_id(self) -> str:
        return self._rt.node_id

    # --- metrics / events ---
    def log_metrics(self, *args, **kw) -> bool:
        step, values, stream = _resolve_metrics_args(args, kw)
        if step is None or values is None:
            return False
        return self._rt.submit_metrics(step, values, stream=stream)

    def log_loss(self, step: int, loss: float, *, stream: str = "train") -> bool:
        return self._rt.submit_metrics(step, {_loss_key(stream): loss}, stream=stream)

    def log_grad_norm(self, step: int, grad_norm: float) -> bool:
        return self._rt.submit_metrics(step, {"train/grad_norm": grad_norm})

    def log_event(self, kind: str, **kw) -> bool:
        return self._rt.submit_event(kind, step=kw.get("step"),
                                     severity=kw.get("severity", "info"),
                                     message=kw.get("message"),
                                     payload=kw.get("payload"))

    def note(self, text: str, *, step: Optional[int] = None) -> bool:
        return self._rt.submit_event("note", step=step, message=text)

    def register_asset(self, kind: str, path: str, **kw) -> Optional[str]:
        return self._rt.register_asset(kind, path, **kw)

    def register_dataset(self, name: str, path: str, **kw) -> Optional[str]:
        return self._rt.register_dataset(name, path, **kw)

    def heartbeat(self) -> None:
        self._rt.heartbeat()

    def log_system_snapshot(self, force: bool = False) -> None:
        self._rt.log_system_snapshot(force=force)

    def flush(self, timeout_s: float = 2.0) -> bool:
        return self._rt.pipeline.flush(timeout_s=timeout_s)

    def finish(self, status: str = "finished", *, exit_code: Optional[int] = None,
               summary: Optional[Mapping] = None) -> None:
        self._rt.finish(status, exit_code=exit_code, summary=summary)

    # --- 上下文管理器 ---
    def __enter__(self) -> "RunHandle":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        try:
            if exc_type is not None:
                self._rt.submit_event("run.failed", severity="error",
                                      message="%s: %s" % (exc_type.__name__, exc))
                self._rt.finish("failed", exit_code=1)
            else:
                self._rt.finish("finished", exit_code=0)
        except Exception:
            pass
        return False        # 绝不吞训练异常


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------

def _decode_envelope(blob: bytes) -> Optional[dict]:
    """WAL 里存的是 gzip JSON；容忍未压缩（测试/兼容）。"""
    try:
        try:
            raw = gzip.decompress(blob)
        except Exception:
            raw = blob
        data = json.loads(raw.decode("utf-8", errors="replace"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _metric_values(row: dict) -> dict:
    from .parser import metric_values
    return metric_values(row)


def _loss_key(stream: str) -> str:
    return "val/loss" if stream == "val" else "train/loss"


def _metric_keys(config_summary: Mapping) -> tuple:
    keys = ["train/loss", "train/lr", "train/grad_norm", "train/iteration_time_ms",
            "train/consumed_samples", "train/global_batch_size"]
    vi = config_summary.get("val_interval")
    try:
        if vi is not None and float(vi) > 0:
            keys.append("val/loss")
    except (TypeError, ValueError):
        pass
    return tuple(keys)


def _expected_shards() -> int:
    try:
        v = int(os.environ.get("TRAINLIVE_EXPECTED_SHARDS", "128"))
        return v
    except Exception:
        return 128


def _client_run_id(cfg: Config, node_id: str) -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    base = cfg.run_name or ("%s-%s" % (cfg.project, stamp))
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in str(base))
    return "%s-%s" % (safe[:80], node_id)


def _env_redacted() -> dict:
    allow = ["NON_MEGATRON", "PYTORCH_NPU_ALLOC_CONF", "TASK_QUEUE_ENABLE",
             "WORLD_SIZE", "RANK", "LOCAL_RANK", "MASTER_ADDR", "MASTER_PORT",
             "ASCEND_RT_VISIBLE_DEVICES", "HCCL_IF_IP", "GLOO_SOCKET_IFNAME"]
    from .util import redact_env
    return redact_env(os.environ, allow)


def _read_cmdline() -> Optional[str]:
    try:
        with open("/proc/self/cmdline", "rb") as fh:
            parts = fh.read(8192).split(b"\0")
        return " ".join(p.decode("utf-8", errors="replace") for p in parts if p)[:2000]
    except Exception:
        return None


def _world_size() -> Optional[int]:
    for key in ("WORLD_SIZE", "TRAINLIVE_WORLD_SIZE"):
        v = os.environ.get(key)
        if v:
            try:
                return int(v)
            except ValueError:
                pass
    return None


def _free_bytes(path: str) -> Optional[int]:
    try:
        st = os.statvfs(path)
        return st.f_bavail * st.f_frsize
    except Exception:
        return None


def _resolve_metrics_args(args: tuple, kw: dict) -> tuple:
    """同时支持两种调用风格（task-7 与 docs/02 §4.3）：

    - `log_metrics({...}, step=5)`      （RunHandle 风格）
    - `log_metrics(5, {...})`           （docs/02 风格）
    - `log_metrics(step=5, values={...})`
    """
    step = kw.get("step")
    values = kw.get("values")
    stream = kw.get("stream", "train")
    positional = list(args)
    for a in positional:
        if isinstance(a, Mapping):
            if values is None:
                values = a
            elif step is None:
                step = a
        elif isinstance(a, (int, float)) and step is None:
            step = int(a)
        elif a is None:
            continue
    return step, values, stream


def log_metrics(*args, **kw) -> bool:
    rt = current_runtime()
    if rt is None or not rt.cfg.enabled:
        return False
    step, values, stream = _resolve_metrics_args(args, kw)
    if step is None or values is None:
        return False
    return rt.submit_metrics(step, values, stream=stream)


def log_loss(step: int, loss: float, *, stream: str = "train") -> bool:
    rt = current_runtime()
    return bool(rt and rt.submit_metrics(step, {_loss_key(stream): loss}, stream=stream))


def log_grad_norm(step: int, grad_norm: float) -> bool:
    rt = current_runtime()
    return bool(rt and rt.submit_metrics(step, {"train/grad_norm": grad_norm}))


def log_event(kind: str, *, step: Optional[int] = None, severity: str = "info",
              message: Optional[str] = None, payload: Optional[Mapping] = None,
              event_id: Optional[str] = None) -> bool:
    rt = current_runtime()
    if rt is None or not rt.cfg.enabled:
        return False
    return rt.submit_event(kind, step=step, severity=severity, message=message,
                           payload=payload)


def note(text: str, *, step: Optional[int] = None) -> bool:
    return log_event("note", step=step, message=text)


def register_asset(kind: str, path: str, **kw) -> Optional[str]:
    rt = current_runtime()
    return rt.register_asset(kind, path, **kw) if rt else None


def register_dataset(name: str, path: str, **kw) -> Optional[str]:
    rt = current_runtime()
    return rt.register_dataset(name, path, **kw) if rt else None


def heartbeat() -> None:
    rt = current_runtime()
    if rt:
        rt.heartbeat()


def log_system_snapshot(force: bool = False) -> None:
    rt = current_runtime()
    if rt:
        rt.log_system_snapshot(force=force)


def flush(timeout_s: float = 2.0) -> bool:
    rt = current_runtime()
    return rt.pipeline.flush(timeout_s=timeout_s) if rt else False


def finish(status: str = "finished", *, exit_code: Optional[int] = None,
           summary: Optional[Mapping] = None) -> None:
    rt = current_runtime()
    if rt:
        rt.finish(status, exit_code=exit_code, summary=summary)


def current_run() -> Optional[RunHandle]:
    rt = current_runtime()
    return RunHandle(rt) if rt else None
