"""配置：优先级 命令行 > 环境变量 TRAINLIVE_* > JSON 配置文件 > 内置默认值。

不引入 PyYAML（CP0 无公网 PyPI，且训练环境不能动）：客户端配置一律 JSON；
训练用的 YAML 只做「白名单键值抽取」（见 parser.extract_config_summary）。
"""

from __future__ import annotations

import dataclasses
import json
import os
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit

DEFAULT_SERVER = "https://172.16.12.75:15001"
DEFAULT_CA_BUNDLE = "/root/trainlive_ca.crt"
DEFAULT_TOKEN_FILE = "/root/.trainlive_token"
# 本地盘（绝不放 NFS；/dev/shm 只有 64MB 也不放）
DEFAULT_BUFFER_DIR = "/var/lib/trainlive/buffer"

# CLI/配置文件里的简写 → Config 字段名（`python3 -m trainlive --help` 用的是简写）
CLI_ALIASES = {
    "log": "log_path",
    "config": "config_path",
    "node": "node_id",
    "script": "script_path",
    "experiment": "project",
    "checkpoint-range": "checkpoint_root",
    "hw-deep-interval": "hw_usages_interval_s",
}


def _as_bool(value: Any) -> Optional[bool]:
    if value is None or isinstance(value, bool):
        return value
    s = str(value).strip().lower()
    if s in ("1", "true", "yes", "y", "on"):
        return True
    if s in ("0", "false", "no", "n", "off"):
        return False
    return None


def _as_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> Optional[int]:
    f = _as_float(value)
    return None if f is None else int(f)


def _as_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    s = str(value)
    return s if s != "" else None


@dataclass
class Config:
    # --- 服务端与凭据 ---
    server: str = DEFAULT_SERVER
    ca_bundle: str = DEFAULT_CA_BUNDLE
    token: Optional[str] = None
    token_file: str = DEFAULT_TOKEN_FILE
    insecure_tls: bool = False
    # --- 身份与命名 ---
    node_id: Optional[str] = None          # 显式优先（docs/03 F1）
    project: str = "default"
    run_name: Optional[str] = None
    client_run_id: Optional[str] = None
    tags: dict = field(default_factory=dict)
    # --- 训练侧上下文 ---
    log_path: Optional[str] = None
    config_path: Optional[str] = None
    script_path: Optional[str] = None
    checkpoint_root: Optional[str] = None
    register_assets: bool = True           # checkpoint 落盘时登记资产（--no-register-assets 关闭）
    upload_config: bool = False            # 额外把训练 YAML 登记为 asset（--upload-config）
    upload_script: bool = False            # 额外把启动脚本登记为 asset（--upload-script）
    from_start: bool = False
    rank_gate: str = "auto"                # auto|always|never
    # --- 采样（v1.1 F3：三级通道）---
    hw_enabled: bool = True
    # T1：`npu-smi info` 全卡一次（实测 1.14 s）——功耗/温度/HBM 用量/健康
    hw_interval_s: float = 5.0
    # T2：`npu-smi info watch -s ptaicmbnu -d 1`（实测单样本 2.08–2.40 s）——全卡真实利用率+HBM 带宽
    hw_watch_enabled: bool = True
    hw_watch_interval_s: float = 10.0
    # T3：逐卡 `-t usages`（实测 0.73 s/卡，8 卡 6.24 s）——AIVector/HBM BW/CtrlCPU 等长尾
    hw_usages_interval_s: float = 300.0
    hw_usages_cards_per_tick: int = 0      # 0=本 tick 采全部卡
    hw_card_count: int = 0                 # 0=自动探测（禁止硬编码 8）
    npu_smi_path: str = "npu-smi"
    heartbeat_interval_s: float = 30.0
    sys_snapshot_interval_s: float = 6 * 3600.0
    # --- 批聚合 ---
    metric_max_records: int = 20
    metric_max_wait_s: float = 2.0
    hw_max_records: int = 8
    hw_max_wait_s: float = 5.0
    # --- 缓冲（WAL）---
    buffer_dir: str = DEFAULT_BUFFER_DIR
    buffer_max_mb: int = 512
    buffer_warn_pct: float = 80.0
    buffer_drop_to_pct: float = 70.0
    replay_rate_max_bps: int = 8 * 1024 * 1024
    # --- 网络 ---
    connect_timeout_s: float = 3.05
    read_timeout_s: float = 10.0
    total_deadline_s: float = 20.0
    max_attempts: int = 20
    backoff_base_s: float = 1.0
    backoff_cap_s: float = 60.0
    keepalive_idle_s: float = 60.0
    # --- 结束判定（docs/03 F8）---
    poll_interval_s: float = 1.0
    finish_grace_s: float = 600.0
    finish_idle_gap_s: float = 300.0
    exit_on_parent_exit: bool = True
    parent_exit_grace_s: float = 30.0
    flush_timeout_s: float = 2.0
    # --- sidecar 运行控制 ---
    max_seconds: float = 0.0               # >0：到点收尾退出（测试/短跑用）
    dry_run: bool = False                  # 不联网，批落盘到 dry_run_dir
    dry_run_dir: Optional[str] = None
    # --- 日志 ---
    log_level: str = "info"
    log_file: Optional[str] = None
    # --- 总开关 ---
    enabled: bool = True
    # --- 元信息（不参与上报）---
    node_id_source: Optional[str] = None   # explicit|file|product_serial|hostname
    node_id_explicit: bool = False

    # ------------------------------------------------------------------
    def __post_init__(self) -> None:
        self.server = (self.server or DEFAULT_SERVER).rstrip("/")
        if not self.server.startswith(("http://", "https://")):
            self.server = "https://" + self.server
        self.hw_interval_s = max(1.0, float(self.hw_interval_s))
        self.hw_watch_interval_s = max(self.hw_interval_s, float(self.hw_watch_interval_s))
        self.hw_usages_interval_s = max(self.hw_watch_interval_s,
                                        float(self.hw_usages_interval_s))
        self.hw_usages_cards_per_tick = max(0, int(self.hw_usages_cards_per_tick))
        self.buffer_max_mb = max(1, int(self.buffer_max_mb))

    # ------------------------------------------------------------------
    @property
    def split(self):
        """(scheme, host, port, base_path)。"""
        u = urlsplit(self.server)
        port = u.port or (443 if u.scheme == "https" else 80)
        return u.scheme, u.hostname or "127.0.0.1", int(port), (u.path or "").rstrip("/")

    @property
    def api_base(self) -> str:
        return self.server + "/api/v1"

    def replace(self, **kw: Any) -> "Config":
        return dataclasses.replace(self, **kw)

    # ------------------------------------------------------------------
    # 文件字段 → 配置键映射（JSON 配置文件）
    _FILE_KEYS = {
        "server": "server", "ca_bundle": "ca_bundle", "token_file": "token_file",
        "node_id": "node_id", "project": "project", "run_name": "run_name",
        "client_run_id": "client_run_id", "hw_interval_s": "hw_interval_s",
        "hw_watch_enabled": "hw_watch_enabled",
        "hw_watch_interval_s": "hw_watch_interval_s",
        "hw_usages_interval_s": "hw_usages_interval_s",
        "hw_usages_cards_per_tick": "hw_usages_cards_per_tick",
        "hw_card_count": "hw_card_count", "npu_smi_path": "npu_smi_path",
        "heartbeat_interval_s": "heartbeat_interval_s",
        "sys_snapshot_interval_s": "sys_snapshot_interval_s",
        "buffer_dir": "buffer_dir", "buffer_max_mb": "buffer_max_mb",
        "replay_rate_max_bps": "replay_rate_max_bps",
        "connect_timeout_s": "connect_timeout_s", "read_timeout_s": "read_timeout_s",
        "total_deadline_s": "total_deadline_s", "max_attempts": "max_attempts",
        "backoff_base_s": "backoff_base_s", "backoff_cap_s": "backoff_cap_s",
        "keepalive_idle_s": "keepalive_idle_s", "log_level": "log_level",
        "log_file": "log_file", "rank_gate": "rank_gate", "hw_enabled": "hw_enabled",
        "insecure_tls": "insecure_tls", "tags": "tags",
        "poll_interval_s": "poll_interval_s",
        "finish_grace_s": "finish_grace_s", "finish_idle_gap_s": "finish_idle_gap_s",
        "checkpoint_root": "checkpoint_root", "register_assets": "register_assets",
        "upload_config": "upload_config", "upload_script": "upload_script",
    }

    _ENV_KEYS = {
        "SERVER": "server", "CA_BUNDLE": "ca_bundle", "TOKEN": "token",
        "TOKEN_FILE": "token_file", "NODE_ID": "node_id", "PROJECT": "project",
        "RUN_NAME": "run_name", "HW_INTERVAL_S": "hw_interval_s",
        "HW_WATCH_INTERVAL_S": "hw_watch_interval_s",
        "HW_USAGES_INTERVAL_S": "hw_usages_interval_s",
        "HW_CARDS_PER_TICK": "hw_usages_cards_per_tick",
        "HW_CARD_COUNT": "hw_card_count", "BUFFER_DIR": "buffer_dir",
        "BUFFER_MAX_MB": "buffer_max_mb", "LOG_PATH": "log_path",
        "CONFIG_PATH": "config_path", "SCRIPT_PATH": "script_path",
        "CHECKPOINT_ROOT": "checkpoint_root", "LOG_LEVEL": "log_level",
        "RANK_GATE": "rank_gate", "INSECURE_TLS": "insecure_tls",
    }

    _BOOL_FIELDS = {"insecure_tls", "hw_enabled", "enabled", "from_start",
                    "dry_run", "exit_on_parent_exit", "hw_watch_enabled",
                    "register_assets", "upload_config", "upload_script"}
    _INT_FIELDS = {"hw_card_count", "hw_usages_cards_per_tick", "buffer_max_mb",
                   "replay_rate_max_bps", "max_attempts", "metric_max_records",
                   "hw_max_records"}
    _FLOAT_FIELDS = {"hw_interval_s", "hw_watch_interval_s", "hw_usages_interval_s",
                     "heartbeat_interval_s",
                     "sys_snapshot_interval_s", "metric_max_wait_s", "hw_max_wait_s",
                     "connect_timeout_s", "read_timeout_s", "total_deadline_s",
                     "backoff_base_s", "backoff_cap_s", "keepalive_idle_s",
                     "poll_interval_s", "finish_grace_s", "finish_idle_gap_s",
                     "max_seconds", "flush_timeout_s", "parent_exit_grace_s"}

    @classmethod
    def _coerce(cls, key: str, value: Any) -> Any:
        if value is None:
            return None
        if key in cls._BOOL_FIELDS:
            b = _as_bool(value)
            return b if b is not None else None
        if key in cls._INT_FIELDS:
            return _as_int(value)
        if key in cls._FLOAT_FIELDS:
            return _as_float(value)
        return value

    @classmethod
    def _apply(cls, target: dict, source: Mapping, mapping: Mapping) -> None:
        for src_key, field_name in mapping.items():
            if src_key not in source:
                continue
            val = cls._coerce(field_name, source[src_key])
            if val is not None:
                target[field_name] = val

    @classmethod
    def from_flattened(cls, values: Mapping) -> "Config":
        """从「扁平键值」构造：键可以是 dataclass 字段名，也可以是简写别名。"""
        data: dict = {}
        aliases = {
            "node": "node_id", "run-name": "run_name", "hw-interval": "hw_interval_s",
            "hw-deep-interval": "hw_deep_interval_s", "buffer-max-mb": "buffer_max_mb",
            "checkpoint-root": "checkpoint_root", "config": "config_path",
            "script": "script_path", "log": "log_path", "token-file": "token_file",
            "ca-bundle": "ca_bundle", "buffer-dir": "buffer_dir",
        }
        field_names = set(cls.__dataclass_fields__.keys())  # type: ignore[attr-defined]
        for k, v in values.items():
            if v is None:
                continue
            key = aliases.get(k, k.replace("-", "_"))
            if key not in field_names:
                continue
            val = cls._coerce(key, v)
            if val is not None:
                data[key] = val
        return cls(**data)

    @classmethod
    def load(
        cls,
        cli: Optional[Mapping] = None,
        env: Optional[Mapping] = None,
        config_file: Optional[str] = None,
    ) -> "Config":
        """按优先级合并三处来源，返回最终 Config。

        `cli` 必须是「只含用户显式传入项」的扁平字典（argparse 默认值应为 None），
        否则会用默认值覆盖环境变量。
        """
        env = os.environ if env is None else env
        cfg: dict = {}

        # 1) JSON 配置文件（最低优先级，可被 env/cli 覆盖）
        path = config_file or env.get("TRAINLIVE_CONFIG_FILE")
        if path:
            raw = None
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    raw = json.load(fh)
            except Exception:
                raw = None
            if isinstance(raw, dict):
                cls._apply(cfg, raw, cls._FILE_KEYS)
                # 嵌套批聚合配置（docs/02 §4.7）
                mb = raw.get("metric_batch") or {}
                if isinstance(mb, dict):
                    cls._apply(cfg, {"max_records": mb.get("max_records"),
                                     "max_wait_s": mb.get("max_wait_s")},
                               {"max_records": "metric_max_records",
                                "max_wait_s": "metric_max_wait_s"})
                hb = raw.get("hw_batch") or {}
                if isinstance(hb, dict):
                    cls._apply(cfg, {"max_records": hb.get("max_records"),
                                     "max_wait_s": hb.get("max_wait_s")},
                               {"max_records": "hw_max_records",
                                "max_wait_s": "hw_max_wait_s"})

        # 2) 环境变量
        env_flat = {k: v for k, v in env.items() if k.startswith("TRAINLIVE_")}
        cls._apply(cfg, env_flat, {"TRAINLIVE_" + k: v for k, v in cls._ENV_KEYS.items()})
        disable = _as_bool(env.get("TRAINLIVE_DISABLE"))
        if disable is not None:
            cfg["enabled"] = not disable
        debug = _as_bool(env.get("TRAINLIVE_DEBUG"))
        if debug:
            cfg["log_level"] = "debug"
        if _as_str(env.get("TRAINLIVE_DRY_RUN_DIR")):
            cfg["dry_run_dir"] = env["TRAINLIVE_DRY_RUN_DIR"]
            cfg["dry_run"] = True

        # 3) 命令行（最高优先级）—— 别名解析 + **未知键过滤**
        #    argparse 的 dest 不一定等于 Config 字段名（如 --log → log_path），
        #    子命令还可能有 Config 不认识的开关（如 doctor 的 --skip-network）。
        #    这里统一映射/过滤，任何未知键都不会再让 Config(**cfg) 崩掉。
        if cli:
            fields = set(cls.__dataclass_fields__.keys())      # type: ignore[attr-defined]
            mapping = {}
            for k in cli:
                key = CLI_ALIASES.get(k, k.replace("-", "_"))
                if key in fields:
                    mapping[k] = key
            cls._apply(cfg, cli, mapping)

        obj = cls(**cfg)
        return obj

    # ------------------------------------------------------------------
    def resolve_token(self) -> Optional[str]:
        """token 只能来自文件或 env；绝不从命令行取（ps 可见，docs/02 §3.2）。"""
        if self.token:
            return self.token.strip() or None
        try:
            with open(self.token_file, "r", encoding="utf-8", errors="replace") as fh:
                return fh.read().strip() or None
        except Exception:
            return None

    def describe(self) -> str:
        """用于 doctor / 启动日志的安全摘要（不含 token）。"""
        return ("server=%s node=%s(%s) project=%s run=%s buffer=%s "
                "T1=%ss T2=%ss T3=%ss token_file=%s ca=%s" % (
                    self.server, self.node_id, self.node_id_source, self.project,
                    self.run_name, self.buffer_dir, self.hw_interval_s,
                    self.hw_watch_interval_s, self.hw_usages_interval_s,
                    self.token_file, self.ca_bundle))
