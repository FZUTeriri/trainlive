"""trainlive —— 训练侧采集客户端（纯 Python 标准库，零第三方依赖）。

```python
import trainlive
run = trainlive.init(run_name="qwen36-35b-verify", project="qwen3.6-35b-verify",
                     node_id="cp0", log_path="logs/train_x.log", hw_interval_s=5)
trainlive.log_metrics(step, {"train/loss": loss, ...})     # 只入队，微秒级返回
run.finish()
```

**导入期不做任何 IO、不起线程**（docs/02 §4.1）；`init()` 之后的调用永不阻塞训练。
命令行用法见 `python3 -m trainlive --help`（`sidecar` / `doctor`）。
"""

from __future__ import annotations

import os
from typing import Any, Mapping, Optional, Sequence

from .config import Config
from .runtime import (NullRuntime, RunHandle, Runtime, current_run, current_runtime,
                      finish, flush, heartbeat, log_event, log_grad_norm, log_loss,
                      log_metrics, log_system_snapshot, note, register_asset,
                      register_dataset, set_current)
from .util import Logger, set_default_logger

__version__ = "0.1.1"
__all__ = [
    "init", "current_run", "log_metrics", "log_loss", "log_grad_norm", "log_event",
    "note", "heartbeat", "flush", "finish", "register_asset", "register_dataset",
    "log_system_snapshot", "RunHandle", "__version__",
]


def init(run_name: Optional[str] = None, *,
         project: Optional[str] = None,
         server: Optional[str] = None,
         token: Optional[str] = None,
         token_file: Optional[str] = None,
         ca_bundle: Optional[str] = None,
         node_id: Optional[str] = None,
         config_path: Optional[str] = None,
         script_path: Optional[str] = None,
         log_path: Optional[str] = None,
         checkpoint_root: Optional[str] = None,
         hw_interval_s: Optional[float] = None,
         hw_watch_interval_s: Optional[float] = None,
         hw_usages_interval_s: Optional[float] = None,
         heartbeat_interval_s: Optional[float] = None,
         hw_enabled: Optional[bool] = None,
         rank_gate: str = "auto",
         tags: Optional[Mapping[str, str]] = None,
         enabled: Optional[bool] = None,
         buffer_dir: Optional[str] = None,
         buffer_max_mb: Optional[int] = None,
         config_file: Optional[str] = None,
         log_level: Optional[str] = None,
         log_file: Optional[str] = None,
         insecure_tls: Optional[bool] = None,
         fail_open: bool = True) -> RunHandle:
    """初始化一次 run。**任何异常都不会抛给训练**（fail_open 恒为 True）。"""
    cli: dict = {
        "run_name": run_name, "project": project, "server": server, "token": token,
        "token_file": token_file, "ca_bundle": ca_bundle, "node_id": node_id,
        "config_path": config_path, "script_path": script_path, "log_path": log_path,
        "checkpoint_root": checkpoint_root, "hw_interval_s": hw_interval_s,
        "hw_watch_interval_s": hw_watch_interval_s,
        "hw_usages_interval_s": hw_usages_interval_s,
        "heartbeat_interval_s": heartbeat_interval_s, "hw_enabled": hw_enabled,
        "buffer_dir": buffer_dir, "buffer_max_mb": buffer_max_mb,
        "log_level": log_level, "log_file": log_file, "tags": dict(tags or {}) or None,
        "insecure_tls": insecure_tls,
    }
    cfg = Config.load(cli=cli, env=os.environ, config_file=config_file)
    if enabled is False:
        cfg = cfg.replace(enabled=False)
    if tags:
        cfg.tags = dict(tags)

    logger = Logger("trainlive", cfg.log_level, cfg.log_file)
    set_default_logger(logger)
    rank, local_rank = _rank_info()
    metrics_enabled = True
    if rank_gate == "never":
        metrics_enabled = False
    elif rank_gate == "auto" and rank not in (None, 0):
        metrics_enabled = False
        logger.info("rank=%s 非全局 rank0：metrics 上报关闭（F16：iteration 行只有 rank0 打印）"
                    % rank)
    role = "sidecar" if rank is None else ("rank%d" % rank)
    try:
        rt = Runtime(cfg, role=role, local_rank=local_rank, global_rank=rank,
                     logger=logger)
        rt.metrics_enabled = metrics_enabled
        rt.start()
        set_current(rt)
        return RunHandle(rt)
    except Exception as exc:                              # noqa: BLE001
        # fail_open：初始化失败也不能影响训练
        try:
            logger.error("trainlive 初始化失败（已降级为空操作，不影响训练）: %s: %s"
                         % (type(exc).__name__, exc))
        except Exception:
            pass
        set_current(None)
        null_rt = NullRuntime(cfg.replace(enabled=False), node_id=cfg.node_id or "unknown")
        set_current(null_rt)
        return RunHandle(null_rt)


def _rank_info() -> tuple:
    """从 torchrun 环境变量推 (global_rank, local_rank)。"""
    def _int(name: str) -> Optional[int]:
        v = os.environ.get(name)
        if v is None or v == "":
            return None
        try:
            return int(v)
        except ValueError:
            return None
    return _int("RANK"), _int("LOCAL_RANK")
