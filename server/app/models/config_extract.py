"""从训练 YAML 文本里抽取超参摘要（F14：`key_params` 白名单）。

**不实现完整 YAML 解析器**（零依赖原则 + 只需要摘要）：逐行扫描 `key: value`，
在任意缩进层级上匹配白名单键，取最后一次出现；值支持 int/float/科学计数/bool/引号字符串。

用途：客户端若漏报键，服务端在收到 `config.yaml` blob 时兜底回填
`runs.config.key_params`，保证 UI 的"是否启用验证"（依赖 `val_interval`）与超参面板不会失效。
"""
from __future__ import annotations

import re
from typing import Any

# docs/03 F14 明确要求至少包含这 8 个键（UI 直接依赖）
REQUIRED_KEY_PARAMS = [
    "val_interval", "train_iters", "global_batch_size", "lr", "min_lr",
    "lr_decay_style", "weight_decay", "seq_length",
]

# 白名单（超出 8 个必需键的部分是设计草案 §2.2 已列出的常用键）
KEY_PARAM_WHITELIST = REQUIRED_KEY_PARAMS + [
    "val_micro_batch_size", "micro_batch_size", "gradient_accumulation_steps",
    "save_interval", "cutoff_len", "template", "enable_thinking", "optimizer",
    "save", "load", "save_format", "load_format", "dataset", "dataset_dir",
    "val_dataset", "model_id", "attn_implementation", "freeze",
    "fully_shard_parallel_size", "ulysses_parallel_size", "expert_parallel_size",
    "enable_chunk_loss", "no_save_optim", "seed", "clip_grad", "lr_warmup_ratio",
]

_LINE_RE = re.compile(r"^\s*(?P<key>[A-Za-z_][A-Za-z0-9_]*)\s*:\s*(?P<value>[^#\n]*?)\s*(?:#.*)?$")


def _parse_scalar(raw: str) -> Any:
    text = raw.strip()
    if not text:
        return None
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1]
    low = text.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    if low in ("null", "~"):
        return None
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        return text


def extract_key_params(text: str, *, whitelist: list[str] | None = None) -> dict:
    """从 YAML 文本抽取白名单键（最后一次出现优先，缩进不限）。"""
    allowed = set(whitelist or KEY_PARAM_WHITELIST)
    found: dict[str, Any] = {}
    for line in (text or "").splitlines():
        if line.lstrip().startswith("#"):
            continue
        match = _LINE_RE.match(line)
        if not match:
            continue
        key = match.group("key")
        if key not in allowed:
            continue
        value = _parse_scalar(match.group("value"))
        if value is not None:
            found[key] = value  # 后出现的覆盖前者（与 YAML"重复键后者胜"一致）
    return found


def merge_key_params(existing: dict | None, extracted: dict | None) -> dict:
    """客户端上报优先，YAML 抽取补齐缺口。"""
    merged: dict[str, Any] = dict(extracted or {})
    merged.update({k: v for k, v in (existing or {}).items() if v is not None})
    return merged


def missing_required(params: dict | None) -> list[str]:
    params = params or {}
    return [key for key in REQUIRED_KEY_PARAMS if key not in params]
