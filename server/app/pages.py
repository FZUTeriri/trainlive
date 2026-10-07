"""trainlive 只读 Web 页面路由（owner: web-ui）。

设计约束（全部来自冻结契约，见 `docs/03-api-contract.md`）：

* **唯一取数入口**：本模块只通过 `server/app/store.py` 的函数取数（契约 §3，签名冻结）。
  取数走惰性 `getattr`，因此单测可以在 server-core 完成之前注入假 store。
* **只读**：页面不做任何写操作。唯一的写动作（一键存档 / 登记条目）由前端 JS 直接调用
  服务端 M1/M11 端点，不经过本模块。
* **模板目录**：仓库根 `web/templates/`（`TRAINLIVE_WEB_ROOT` 可覆盖，便于测试与部署）。
* **静态资源**：`web/static/`，全部本地内置（vendored），不使用 CDN，无构建步骤。
* **不用 SSE**：实时刷新用 2 s 增量轮询（契约 §4）。

三条"不许做假"的展示纪律（来自实机核实 F2/F3/F7/F9）：

1. `val/loss` 不存在时显示"未启用验证"，**不画 0、不画空线**；
2. 卡数按实际数据渲染（QWEN6 只有 4 卡），**任何地方不得硬编码 8**；
3. 采不到的字段是 `None` ⇒ 显示 `—`，**不允许用 0 冒充**；
4. 数据缺口必须显式标注，不假装曲线连续。
"""

from __future__ import annotations

import html
import logging
import math
import mimetypes
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from jinja2 import ChainableUndefined, Environment, FileSystemLoader, Undefined, select_autoescape
from markupsafe import Markup

log = logging.getLogger("trainlive.pages")

router = APIRouter(tags=["pages"])

# --------------------------------------------------------------------------- #
# 0. 常量
# --------------------------------------------------------------------------- #

#: 契约 §3 冻结的 store 函数白名单 —— 页面只允许调用这些函数。
CONTRACT_STORE_FUNCTIONS = frozenset(
    {
        "list_projects",
        "list_runs",
        "get_run",
        "get_run_metrics",
        "get_run_events",
        "get_run_hw_latest",
        "get_run_hw",
        "get_run_system",
        "get_run_config_raw",
        "get_run_assets",
        "get_run_incremental",
        "list_nodes",
        "list_nodes_hw_latest",
        "list_assets",
        "list_datasets",
        "get_dataset",
        "list_archive_jobs",
        "get_archive_job",
        "get_stats",
        "create_archive_job",
    }
)

#: 契约之外的"可选追加"函数：存在则用，不存在则优雅降级（不构成契约变更）。
OPTIONAL_STORE_FUNCTIONS = frozenset({"list_dataset_files", "list_dataset_files_available"})

#: `server-core` 对 store.py 的**追加**（契约 §3 明确"只允许追加"）。
#: 这些是 `db/queries.py` 的薄封装，页面用它们能少算一层（例如 capacity 水位）。
APPENDED_STORE_FUNCTIONS = frozenset(
    {"archive_usage", "list_models", "get_run_config", "retention_policy", "get_node"}
)

STATUS_LABELS = {
    "running": "运行中",
    "finished": "已完成",
    "failed": "失败",
    "aborted": "已中止",
    "stale": "疑似失联",
    "unknown": "未知",
}

ARCHIVE_STATE_LABELS = {
    "none": "未归档",
    "queued": "排队中",
    "leased": "已领取",
    "running": "传输中",
    "verifying": "校验中",
    "archived": "已归档",
    "failed": "失败",
    "canceled": "已取消",
}

SEVERITY_LABELS = {"info": "信息", "warn": "警告", "error": "错误", "debug": "调试"}

EVENT_KIND_LABELS = {
    "run.started": "训练启动",
    "run.finished": "训练结束",
    "run.failed": "训练失败",
    "train.oom": "显存不足",
    "train.nan_loss": "loss 异常",
    "checkpoint.saving": "开始保存权重",
    "checkpoint.saved": "权重已落盘",
    "eval.started": "开始验证",
    "eval.finished": "验证完成",
    "eval.failed": "验证失败",
    "data.registered": "数据集登记",
    "asset.registered": "资产登记",
    "client.buffer_dropped": "缓冲丢弃",
    "client.parser_miss": "日志解析未命中",
    "client.clock_skew": "时钟漂移",
    "client.buffer_replay_started": "开始回放积压",
    "client.buffer_replay_done": "回放完成",
    "note": "人工记录",
}

#: 硬件三级采集通道（F3 v1.1）：不同指标族的"新鲜度"天然不同，必须分别展示。
#: metric -> (tier, 中文名, 采集间隔提示, 视为过期的秒数)
METRIC_TIERS: dict[str, tuple[str, str, str, float]] = {
    "power_watts": ("T1", "功耗", "5 s", 90.0),
    "temp_celsius": ("T1", "温度", "5 s", 90.0),
    "hbm_used_pct": ("T1", "显存占用", "5 s", 90.0),
    "util_pct": ("T2", "真实利用率", "10–15 s", 240.0),
    "aicore_pct": ("T2", "AICore", "10–15 s", 240.0),
    "hbm_bw_pct": ("T2", "HBM 带宽", "10–15 s", 240.0),
    "aivector_pct": ("T3", "AIVector", "5–15 min", 3600.0),
    "ctrlcpu_pct": ("T3", "CtrlCPU", "5–15 min", 3600.0),
}

HW_TIER_NOTES = (
    {"tier": "T1", "source": "npu-smi info", "interval": "5 s", "fields": "功耗 / 温度 / HBM 用量 / 健康"},
    {"tier": "T2", "source": "npu-smi info watch -s ptaicmbnu", "interval": "10–15 s", "fields": "全卡真实利用率 / HBM 带宽"},
    {"tier": "T3", "source": "npu-smi info -t usages -i N（轮转抽卡）", "interval": "5–15 min", "fields": "AIVector / CtrlCPU 等长尾"},
)

#: 逐卡展示字段：键 → (中文名, 单位, 小数位)
CARD_FIELDS = (
    ("util_pct", "利用率", "%", 0),
    ("hbm_used_pct", "显存", "%", 0),
    ("temp_celsius", "温度", "°C", 0),
    ("power_watts", "功耗", "W", 1),
    ("aicore_pct", "AICore", "%", 0),
    ("hbm_bw_pct", "HBM 带宽", "%", 0),
    ("ctrlcpu_pct", "CtrlCPU", "%", 0),
    ("aivector_pct", "AIVector", "%", 0),
)

HW_METRIC_LABELS = {
    "util_pct": "利用率",
    "aicore_pct": "AICore",
    "hbm_used_pct": "显存占用",
    "hbm_used_mb": "显存用量",
    "temp_celsius": "温度",
    "power_watts": "功耗",
    "hbm_bw_pct": "HBM 带宽",
    "ctrlcpu_pct": "CtrlCPU",
    "aivector_pct": "AIVector",
}

#: 图表前端单图点数上限（docs/02 §5.4：超过则拒绝渲染并提示缩小范围）
MAX_POINTS_PER_SERIES = 4000


def _web_root() -> Path:
    override = os.environ.get("TRAINLIVE_WEB_ROOT")
    if override:
        return Path(override).expanduser().resolve()
    return Path(__file__).resolve().parents[2] / "web"


WEB_ROOT = _web_root()
TEMPLATES_DIR = WEB_ROOT / "templates"
STATIC_DIR = WEB_ROOT / "static"


# --------------------------------------------------------------------------- #
# 1. 通用取值工具（全部"宽容"：缺失即 None，绝不猜、绝不拿 0 顶替）
# --------------------------------------------------------------------------- #


def num(value: Any) -> float | None:
    """转 float；`None`/非数值/NaN/Inf/缺失键 **一律 → `None`**（不是 0，也绝不抛异常）。

    ⚠️ 真机事故教训：Jinja 对缺失键返回 `Undefined`，而 `float(Undefined)` 抛的是
    `jinja2.UndefinedError`（**不是** TypeError/ValueError）。若这里不兜住，
    模板里任何一个 `{{ missing_field | fmt_int }}` 都会把 500 抛穿（`/runs` 曾因此整页 500）。
    显示层辅助函数的契约是"永不抛异常"，因此这里捕获 `Exception`。
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except Exception:  # noqa: BLE001 - 含 jinja2.UndefinedError / TypeError / ValueError …
        return None
    return out if math.isfinite(out) else None


def as_int(value: Any) -> int | None:
    out = num(value)
    return None if out is None else int(out)


def pick(obj: Any, *path: str, default: Any = None) -> Any:
    """按路径取嵌套值；任一层缺失或为 None ⇒ default。"""
    cur = obj
    for key in path:
        if not isinstance(cur, Mapping):
            return default
        cur = cur.get(key)
        if cur is None:
            return default
    return default if cur is None else cur


def first_num(obj: Any, candidates: Sequence[Sequence[str]]) -> float | None:
    """按候选路径列表取第一个可用的数值。"""
    for path in candidates:
        got = num(pick(obj, *path))
        if got is not None:
            return got
    return None


def first_value(obj: Any, candidates: Sequence[Sequence[str]]) -> Any:
    for path in candidates:
        got = pick(obj, *path)
        if got is not None:
            return got
    return None


def as_list(value: Any) -> list:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, Mapping):
        return list(value.values())
    return [value]


def as_mapping(value: Any) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def ms_from(value: Any) -> int | None:
    """把毫秒时间戳字段（int / ISO 字符串）统一成 int ms。"""
    got = as_int(value)
    if got is not None:
        return got
    if isinstance(value, str) and value:
        text = value.strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    return None


def _sum_nums(values: Iterable[Any]) -> float | None:
    total = None
    for item in values:
        got = num(item)
        if got is not None:
            total = got if total is None else total + got
    return total


# --------------------------------------------------------------------------- #
# 2. 模板环境与过滤器
# --------------------------------------------------------------------------- #

_BYTE_UNITS = ("B", "KB", "MB", "GB", "TB", "PB")


def fmt_bytes(value: Any) -> str:
    got = num(value)
    if got is None:
        return "—"
    idx = 0
    size = float(got)
    while abs(size) >= 1024 and idx < len(_BYTE_UNITS) - 1:
        size /= 1024.0
        idx += 1
    if idx == 0:
        return f"{int(size)} B"
    return f"{size:.2f} {_BYTE_UNITS[idx]}"


def fmt_num(value: Any, digits: int = 4) -> str:
    got = num(value)
    if got is None:
        return "—"
    if got == 0:
        return "0"
    if float(got).is_integer() and abs(got) < 1e6:
        return f"{int(got):,}"  # 计数值不要显示成 137.0000
    scale = abs(got)
    if scale >= 1_000_000:
        return f"{got:,.0f}"
    if scale >= 1000:
        return f"{got:,.1f}"
    if scale < 1e-3:
        return f"{got:.2e}"
    return f"{got:.{digits}f}"


def fmt_int(value: Any) -> str:
    got = as_int(value)
    return "—" if got is None else f"{got:,}"


def fmt_pct(value: Any, digits: int = 1) -> str:
    got = num(value)
    return "—" if got is None else f"{got:.{digits}f}%"


def fmt_temp(value: Any) -> str:
    got = num(value)
    return "—" if got is None else str(int(round(got)))


def fmt_duration(value: Any) -> str:
    """秒 → `3d 4h 12m` / `4h 12m` / `12m 30s`（docs/02 §5.6）。"""
    got = num(value)
    if got is None:
        return "—"
    total = int(max(0, got))
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, seconds = divmod(rest, 60)
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {seconds}s"
    return f"{seconds}s"


def fmt_duration_ms(value: Any) -> str:
    got = num(value)
    return "—" if got is None else fmt_duration(got / 1000.0)


def fmt_ago(value: Any) -> str:
    """"多久以前"：秒级用秒，分钟级用分钟，避免出现 `5,498.1 s 前` 这种读不懂的数字。"""
    got = num(value)
    if got is None:
        return "—"
    seconds = max(0.0, got)
    if seconds < 60:
        return f"{int(round(seconds))} 秒前"
    if seconds < 3600:
        return f"{seconds / 60:.1f} 分钟前".replace(".0 ", " ")
    if seconds < 86400:
        return f"{seconds / 3600:.1f} 小时前".replace(".0 ", " ")
    return f"{seconds / 86400:.1f} 天前".replace(".0 ", " ")


def fmt_ts_utc(value: Any) -> str:
    got = ms_from(value)
    if got is None:
        return "—"
    dt = datetime.fromtimestamp(got / 1000.0, tz=timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M:%S UTC")


def ts_tag(value: Any) -> Markup:
    """渲染成 `<time>` 元素：服务端给 UTC，浏览器 JS 转本地时区（F9）。

    任何用户数据都不参与拼接（数字 + 固定格式），因此这里返回 Markup 是安全的。
    """
    got = ms_from(value)
    if got is None:
        return Markup('<span class="muted">—</span>')
    dt = datetime.fromtimestamp(got / 1000.0, tz=timezone.utc)
    iso = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    human = dt.strftime("%Y-%m-%d %H:%M:%S UTC")
    return Markup(f'<time class="ts" datetime="{iso}" data-ts-ms="{got}">{human}</time>')


def fmt_ts_local_input(value: Any) -> str:
    got = ms_from(value)
    if got is None:
        return ""
    return datetime.fromtimestamp(got / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def dash(value: Any) -> str:
    """任何"空"（None / 缺失键 / 空串 / 空容器）→ `—`；其余转字符串，绝不抛异常。"""
    if value is None:
        return "—"
    if isinstance(value, (list, tuple, dict, set)) and not value:
        return "—"
    try:
        text = str(value)
    except Exception:  # noqa: BLE001 - 极端对象的 __str__ 也不能把页面带崩
        return "—"
    return text if text.strip() else "—"


def mid_path(value: Any, head: int = 22, tail: int = 30) -> str:
    """长路径中间省略（docs/02 §5.6）；完整值放 tooltip。缺失 ⇒ `—`。"""
    if value is None:
        return "—"
    try:
        text = str(value)
    except Exception:  # noqa: BLE001
        return "—"
    if not text.strip():
        return "—"
    if len(text) <= head + tail + 1:
        return text
    return f"{text[:head]}…{text[-tail:]}"


def short_hash(value: Any, length: int = 12) -> str:
    if value is None:
        return "—"
    try:
        text = str(value)
    except Exception:  # noqa: BLE001
        return "—"
    if not text:
        return "—"
    return text if len(text) <= length else f"{text[:length]}…"


def status_label(value: Any) -> str:
    key = str(value or "unknown")
    return STATUS_LABELS.get(key, f"未知({key})")


def status_class(value: Any) -> str:
    key = str(value or "unknown")
    return f"st-{key if key in STATUS_LABELS else 'unknown'}"


def archive_label(value: Any) -> str:
    key = str(value or "none")
    return ARCHIVE_STATE_LABELS.get(key, f"未知({key})")


def severity_class(value: Any) -> str:
    key = str(value or "info")
    return f"sev-{key if key in SEVERITY_LABELS else 'info'}"


def event_label(value: Any) -> str:
    key = str(value or "note")
    return EVENT_KIND_LABELS.get(key, key)


class DisplayUndefined(ChainableUndefined):
    """显示层专用的"宽容 Undefined"：缺失键**既不抛异常，也遵循"缺失 ⇒ —"的纪律**。

    真机事故（`/runs` 500）暴露的问题：Jinja 对缺失键返回 `Undefined`，
    而 `str()`/迭代/长度/属性链都会抛 `UndefinedError`，任何一个模板笔误或
    服务端字段变化都会把整页打成 500。生产界面不该因为一个字段缺失就白屏。

    因此本类提供：
    * 属性/下标**链式**访问返回自身（`run.health.label` 不再炸）；
    * `__call__` 返回自身（`x.items()` 不再炸）；
    * 迭代为空、长度为 0、布尔为 False；
    * 渲染为 `—`（与全站"缺失即 —，绝不用 0 冒充"一致）。

    取舍：宽容会掩盖**拼写错误**，所以配套两道防线 ——
    ① 视图模型显式给全模板用到的键（`norm_*` + `test_every_filter_consumed_field_is_present_in_view_model`）；
    ② 页面测试断言真实内容（键名写错就取不到值，断言会失败）。
    """

    __slots__ = ()

    def __str__(self) -> str:
        return "—"

    def __iter__(self):
        return iter(())

    def __len__(self) -> int:
        return 0

    def __bool__(self) -> bool:
        return False

    def __call__(self, *args: Any, **kwargs: Any) -> "DisplayUndefined":
        return self


def _json_default(value: Any) -> Any:
    """`tojson` 的兜底序列化：缺失键 → `null`，集合 → 列表，其余 → 字符串。

    没有它时，`{{ some_missing_key | tojson }}` 会抛 `TypeError` 把页面打成 500。
    """
    if isinstance(value, Undefined):
        return None
    if isinstance(value, (set, frozenset, tuple)):
        return list(value)
    try:
        return str(value)
    except Exception:  # noqa: BLE001
        return None


def _build_env() -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=select_autoescape(["html", "xml", "j2"]),
        trim_blocks=True,
        lstrip_blocks=True,
        undefined=DisplayUndefined,
    )
    # 内嵌 JSON（`<script type="application/json">`）里出现缺失键时输出 null，而不是 500
    env.policies["json.dumps_kwargs"] = {"default": _json_default}
    env.filters.update(
        {
            "fmt_bytes": fmt_bytes,
            "fmt_num": fmt_num,
            "fmt_int": fmt_int,
            "fmt_pct": fmt_pct,
            "fmt_temp": fmt_temp,
            "fmt_duration": fmt_duration,
            "fmt_duration_ms": fmt_duration_ms,
            "fmt_ago": fmt_ago,
            "fmt_ts_utc": fmt_ts_utc,
            "ts_tag": ts_tag,
            "dash": dash,
            "mid_path": mid_path,
            "short_hash": short_hash,
            "status_label": status_label,
            "status_class": status_class,
            "archive_label": archive_label,
            "severity_class": severity_class,
            "event_label": event_label,
        }
    )
    env.globals.update(
        {
            "STATUS_LABELS": STATUS_LABELS,
            "ARCHIVE_STATE_LABELS": ARCHIVE_STATE_LABELS,
            "CARD_FIELDS": CARD_FIELDS,
            "HW_METRIC_LABELS": HW_METRIC_LABELS,
            "MAX_POINTS_PER_SERIES": MAX_POINTS_PER_SERIES,
        }
    )
    return env


_ENV: Environment | None = None


def templates() -> Environment:
    global _ENV
    if _ENV is None or getattr(_ENV, "trainlive_root", None) != str(TEMPLATES_DIR):
        env = _build_env()
        env.trainlive_root = str(TEMPLATES_DIR)  # type: ignore[attr-defined]
        _ENV = env
    return _ENV


def render(template: str, ctx: Mapping[str, Any]) -> HTMLResponse:
    body = templates().get_template(template).render(**ctx)
    return HTMLResponse(
        body,
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


def render_json_template(template: str, ctx: Mapping[str, Any]) -> Response:
    """用模板产出 JSON（契约 §4 要求 `fragments/run_metrics.html` 返回 JSON）。"""
    body = templates().get_template(template).render(**ctx)
    return Response(
        content=body,
        media_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


# --------------------------------------------------------------------------- #
# 3. store 桥接（唯一取数入口）
# --------------------------------------------------------------------------- #


class PageIssues(list):
    """页面级错误收集器：单块取数失败不影响整页渲染，但要显式告诉用户。"""

    def add(self, source: str, exc: BaseException | str) -> None:
        text = str(exc) if not isinstance(exc, BaseException) else f"{exc.__class__.__name__}: {exc}"
        self.append({"source": source, "error": text})


def store_module():
    """惰性导入 store —— 便于单测注入假实现（server-core 未就绪时也能渲染）。"""
    from app import store as _store  # noqa: PLC0415  (惰性导入是有意设计)

    return _store


def call(name: str, *args: Any, issues: PageIssues | None = None, default: Any = None, **kwargs: Any) -> Any:
    """调用 store 函数；失败/未实现 ⇒ 记 issue 并返回 default（页面继续渲染）。"""
    try:
        module = store_module()
    except Exception as exc:  # pragma: no cover - 仅在 store 缺失时触发
        if issues is not None:
            issues.add("store", f"取数模块不可用（{exc.__class__.__name__}）")
        log.warning("store module unavailable: %s", exc)
        return default
    func = getattr(module, name, None)
    if func is None:
        if issues is not None:
            issues.add(name, "服务端尚未实现该取数函数")
        return default
    try:
        return func(*args, **kwargs)
    except Exception as exc:
        if issues is not None:
            issues.add(name, exc)
        log.warning("store.%s failed: %s", name, exc, exc_info=True)
        return default


# --------------------------------------------------------------------------- #
# 4. 视图模型（模板只消费这里产出的字段，模板内不做取数、不做算术）
# --------------------------------------------------------------------------- #

#: 采集健康相关的计数器键：**只有这些键存在**才敢对采集健康下结论（否则"未知"）。
HEALTH_COUNTER_KEYS = (
    "dropped_total",  # 服务端归一后的名字（旧名 records_dropped_total 也认）
    "records_sent_total",
    "records_dropped_total",
    "batches_replayed_total",
    "parse_miss_total",
    "npu_sample_fail_total",
    "http_fail_total",
    "last_http_ok_unix_ms",
    "buffer_backlog_batches",
)


def norm_counters(counters: Any) -> dict:
    """把原始 `counters`（形状不保证）归一成**模板可安全直取**的 dict。

    所有健康计数键都会被显式补齐（缺失 ⇒ `None` ⇒ 显示 `—`），
    这样模板即使写 `run.counters.parse_miss_total` 也不会拿到 `Undefined`（真机事故根因）。
    原始键一并保留（`batches_total` 这类服务端自有键不丢），但值可能是任意形态，
    模板侧对它们一律用 `.get()`。
    """
    data = dict(as_mapping(counters))
    for key in HEALTH_COUNTER_KEYS:
        value = data.get(key)
        normalized = ms_from(value) if key == "last_http_ok_unix_ms" else num(value)
        data[key] = normalized
    return data


#: 服务端 `health.label` → 本界面色级/文案（口径由服务端定义：ok / warn / bad）
SERVER_HEALTH_LEVELS = {
    "ok": ("green", "采集正常"),
    "warn": ("yellow", "有轻微丢点"),
    "bad": ("red", "采集异常"),
}


def norm_health(
    counters: Any,
    expected_missing: Any = None,
    *,
    server_health: Any = None,
    extra: str | None = None,
) -> dict:
    """采集健康角标（docs/02 §5.6：绿=无缺口；黄=<1%；红=≥1% 或 http_fail 持续 >5 min）。

    `server-health`（record-design 已把 `health` 稳定成对象）**优先**：它是服务端口径，
    避免"服务端说 bad、页面算成绿"这类两套口径打架。缺它时按 `counters` 自算（兼容旧形态）。

    注意：只有 `counters` 里**真的含健康计数器**时才能下结论。首次冒烟的最小 run 里
    `counters` 只有 `{batches_total, records_applied}` —— 此时必须返回"未知（无采集计数）"，
    不能因为"没有丢点字段"就谎报"采集正常"。
    """
    counters = as_mapping(counters)
    health_keys_present = [key for key in HEALTH_COUNTER_KEYS if key in counters]
    missing_total = 0.0
    # `expected_missing` 由服务端放在 `runs.counters.expected_missing`（§2.10），
    # 也可能由调用方直接传入；两者取其一，避免把缺口算成 0。
    if expected_missing is None:
        expected_missing = counters.get("expected_missing")
    if isinstance(expected_missing, Mapping):
        missing_total = _sum_nums(expected_missing.values()) or 0.0
    elif expected_missing is not None:
        missing_total = _sum_nums(as_list(expected_missing)) or 0.0

    has_counters = bool(health_keys_present) or bool(expected_missing)

    sent = num(counters.get("records_sent_total"))
    dropped = num(counters.get("records_dropped_total"))
    if dropped is None:
        dropped = num(counters.get("dropped_total")) or 0.0
    replay = num(counters.get("batches_replayed_total")) or 0.0
    parse_miss = num(counters.get("parse_miss_total")) or 0.0
    npu_fail = num(counters.get("npu_sample_fail_total")) or 0.0
    http_fail = num(counters.get("http_fail_total")) or 0.0
    last_ok = ms_from(counters.get("last_http_ok_unix_ms"))
    backlog = num(counters.get("buffer_backlog_batches")) or 0.0

    lost = dropped + missing_total
    denom = (sent or 0.0) + lost
    ratio = (lost / denom) if denom > 0 else 0.0

    stale_http = False
    if http_fail > 0:
        if last_ok is None:
            stale_http = True
        else:
            age_s = (now_ms() - last_ok) / 1000.0
            stale_http = age_s > 300

    level = "unknown"
    label = "无采集计数"
    if has_counters:
        if lost == 0 and http_fail == 0 and parse_miss == 0 and npu_fail == 0:
            level, label = "green", "采集正常"
        elif ratio >= 0.01 or stale_http:
            level, label = "red", "采集异常"
        else:
            level, label = "yellow", "有轻微丢点"

    # 服务端 health 优先（形态已稳定：{label: ok|warn|bad, missing_total, lost, loss_ratio}）
    server = as_mapping(server_health)
    server_label = str(server.get("label") or "").strip().lower()
    if server_label in SERVER_HEALTH_LEVELS:
        level, label = SERVER_HEALTH_LEVELS[server_label]
        missing_total = num(server.get("missing_total")) or missing_total
        lost = num(server.get("lost")) or lost
        ratio = num(server.get("loss_ratio")) or ratio
        dropped = num(server.get("dropped_total")) or dropped

    details = [
        {"key": "已发送记录", "value": fmt_int(sent)},
        {"key": "丢弃记录", "value": fmt_int(dropped)},
        {"key": "缺口点数", "value": fmt_int(missing_total)},
        {"key": "回放批次", "value": fmt_int(replay)},
        {"key": "解析未命中", "value": fmt_int(parse_miss)},
        {"key": "硬件采样失败", "value": fmt_int(npu_fail)},
        {"key": "HTTP 失败", "value": fmt_int(http_fail)},
        {"key": "最近上报成功", "value": fmt_ts_utc(last_ok)},
        {"key": "缓冲积压批次", "value": fmt_int(backlog)},
    ]
    if extra:
        details.append({"key": "备注", "value": extra})
    return {
        "level": level,
        "label": label,
        "ratio": ratio,
        "lost": lost,
        "missing_total": missing_total,
        "details": details,
    }


def now_ms() -> int:
    return int(datetime.now(tz=timezone.utc).timestamp() * 1000)


def norm_usage(raw: Any) -> dict:
    """容量水位（归档配额 / 文件系统）。

    兼容两套字段命名：
    * 契约/简单形态：`total_bytes / free_bytes / used_bytes / pct / path / quota_bytes`
    * `server-core` 的 `archive_usage()`：`quota_bytes / archived_bytes / fs_total_bytes /
      fs_free_bytes / fs_used_bytes / used_ratio / fs_used_ratio / root`
    """
    data = as_mapping(raw)
    quota = first_num(data, (("quota_bytes",), ("quota",)))
    fs_total = first_num(data, (("fs_total_bytes",), ("total_bytes",), ("total",), ("capacity_bytes",), ("size_bytes",)))
    fs_free = first_num(data, (("fs_free_bytes",), ("free_bytes",), ("free",), ("avail_bytes",), ("available_bytes",)))
    fs_used = first_num(data, (("fs_used_bytes",), ("used_bytes",), ("used",)))
    archived = first_num(data, (("archived_bytes",), ("archive_used_bytes",)))

    if quota:
        # 配额语义：水位 = 已归档 / 配额（这才是"会不会写爆"的口径）
        total = quota
        used = archived if archived is not None else fs_used
        free = max(0.0, total - used) if used is not None else fs_free
        pct = first_num(data, (("used_ratio",),))
        if pct is not None and pct <= 1.0:
            pct *= 100.0
        if pct is None and used is not None:
            pct = 100.0 * used / total
    else:
        total = fs_total
        used = fs_used if fs_used is not None else archived
        free = fs_free
        if used is None and total is not None and free is not None:
            used = max(0.0, total - free)
        if total is None and used is not None and free is not None:
            total = used + free
        pct = first_num(data, (("pct",), ("percent",), ("used_pct",), ("usage_pct",), ("fs_used_ratio",)))
        if pct is not None and pct <= 1.0:
            pct *= 100.0
        if pct is None and total and used is not None:
            pct = 100.0 * used / total

    level = "ok"
    if pct is not None:
        level = "bad" if pct >= 85 else ("warn" if pct >= 70 else "ok")
    return {
        "available": total is not None,
        "path": pick(data, "path") or pick(data, "root") or None,
        "used_bytes": used,
        "total_bytes": total,
        "free_bytes": free,
        "fs_total_bytes": fs_total,
        "fs_free_bytes": fs_free,
        "archived_bytes": archived,
        "pct": pct,
        "level": level,
        "quota_bytes": quota,
        "scope": "quota" if quota else "filesystem",
    }


def norm_run(raw: Any) -> dict | None:
    """run 视图模型：列表页与详情页头部共用。"""
    if not isinstance(raw, Mapping):
        return None
    run_id = raw.get("run_id") or raw.get("id")
    if not run_id:
        return None
    progress = as_mapping(raw.get("progress"))
    counters = raw.get("counters")
    expected_missing = raw.get("expected_missing") or pick(progress, "expected_missing")

    last_step = first_num(raw, (("last_step",),))
    if last_step is None:
        last_step = first_num(progress, (("last_step",),))
    total_steps = first_num(raw, (("total_steps",),))
    if total_steps is None:
        total_steps = first_num(progress, (("total_steps",),))
    if total_steps is None:
        total_steps = first_num(raw, (("expected", "total_steps"),))

    nodes = [n for n in as_list(raw.get("nodes")) if isinstance(n, Mapping)]
    card_count = None
    if nodes:
        world = _sum_nums(n.get("world_size") for n in nodes)
        card_count = int(world) if world else None

    hw_latest = norm_hw_latest(raw.get("latest_hw"))
    if card_count is None and hw_latest["max_cards"]:
        card_count = hw_latest["max_cards"]

    started_ms = ms_from(raw.get("started_at_unix_ms") or raw.get("started_at"))
    finished_ms = ms_from(raw.get("finished_at_unix_ms") or raw.get("finished_at"))
    duration_s = num(raw.get("duration_s"))
    status = str(raw.get("status") or "unknown")
    if duration_s is None:
        if finished_ms and started_ms:
            duration_s = max(0.0, (finished_ms - started_ms) / 1000.0)
        elif started_ms and status in {"running", "stale"}:
            duration_s = max(0.0, (now_ms() - started_ms) / 1000.0)

    pct = None
    if last_step is not None and total_steps:
        pct = max(0.0, min(100.0, 100.0 * last_step / total_steps))

    loss = first_num(
        raw,
        (
            ("last_loss",),  # server-core `_run_brief` 的列名
            ("latest_metrics", "train/loss"),
            ("latest", "train/loss"),
            ("final_metrics", "train/loss"),
            ("summary", "train/loss.last"),
            ("metrics", "train/loss"),
            ("loss",),
        ),
    )
    val_loss = first_num(
        raw,
        (
            ("latest_metrics", "val/loss"),
            ("latest", "val/loss"),
            ("summary", "val/loss.last"),
            ("metrics", "val/loss"),
            ("val_loss",),
        ),
    )
    best = as_mapping(raw.get("best_metric"))
    best_val = None
    if str(best.get("name") or "") == "val/loss":
        best_val = num(best.get("value"))
    if best_val is None:
        best_val = first_num(raw, (("best_val_loss",), ("summary", "val/loss.best")))
    # 列表行只有 `best_val_loss`（没有逐点 val 值）：用它顶替，但要标明是"最优"
    val_loss_is_best = False
    if val_loss is None and best_val is not None:
        val_loss = best_val
        val_loss_is_best = True

    assets = norm_assets(raw.get("assets"))
    asset_summary = as_mapping(raw.get("asset_summary"))
    archive_state = pick(asset_summary, "archive_state") or raw.get("archive_state")

    # 列表页的"平均卡利用率 / 最高温度"：优先取服务端聚合值，其次取最新逐卡采样。
    # `latest_util_pct` = server-core 在 `_run_brief` 里追加的列表列（Lead 裁决 ①）；
    # 未追加 / 采集不到时为 None ⇒ 显示 `—`（**不允许显示 0**）。
    avg_util = first_num(
        raw,
        (
            ("latest_util_pct",),
            ("latest_hw", "avg_util_pct"),
            ("latest_hw", "avg", "util_pct"),
            ("latest_hw", "util_pct"),
            ("avg_util_pct",),
        ),
    )
    max_temp = first_num(raw, (("latest_hw", "max_temp_celsius"), ("latest_hw", "temp_celsius"), ("max_temp_celsius",)))
    if (avg_util is None or max_temp is None) and hw_latest["nodes"]:
        first_node = hw_latest["nodes"][0]
        if avg_util is None:
            avg_util = first_node["avg_util_pct"]
        if max_temp is None:
            max_temp = first_node["max_temp_celsius"]

    return {
        "run_id": str(run_id),
        "run_name": raw.get("run_name") or raw.get("name") or str(run_id),
        "client_run_id": raw.get("client_run_id"),
        "project": raw.get("project") or "—",
        "status": status,
        "status_label": status_label(status),
        "status_class": status_class(status),
        "started_at_unix_ms": started_ms,
        "finished_at_unix_ms": finished_ms,
        "duration_s": duration_s,
        "last_step": int(last_step) if last_step is not None else None,
        "total_steps": int(total_steps) if total_steps is not None else None,
        "progress_pct": pct if pct is not None else first_num(raw, (("progress_pct",),)),
        "eta_s": num(raw.get("eta_s")),
        "loss": loss,
        "val_loss": val_loss,
        "val_loss_is_best": val_loss_is_best,
        "best_val_loss": best_val,
        "best_metric": dict(best) if best else None,
        "node_count": len(nodes) or None,
        "card_count": card_count,
        "nodes": [
            {
                "node_id": n.get("node_id"),
                "hostname": n.get("hostname"),
                "role": n.get("role"),
                "world_size": as_int(n.get("world_size")),
                "ip": n.get("ip"),
            }
            for n in nodes
        ],
        "nodes_label": (
            f"{len(nodes)} 节点 × {card_count} 卡" if nodes and card_count else ("—" if not card_count else f"{card_count} 卡")
        ),
        "health": norm_health(counters, expected_missing, server_health=raw.get("health")),
        "counters": norm_counters(counters),
        "asset_count": as_int(asset_summary.get("count")) or (len(assets) or None),
        "asset_total_bytes": first_num(asset_summary, (("total_bytes",), ("size_bytes",))) or _sum_nums(a["size_bytes"] for a in assets),
        "archive_state": archive_state,
        "archive_state_label": archive_label(archive_state),
        "latest_hw": hw_latest,
        "avg_util_pct": avg_util,
        "max_temp_celsius": max_temp,
        "config_sha256": pick(raw, "config", "sha256") or raw.get("config_sha256"),
        "config_path": pick(raw, "config", "path"),
        "config_size_bytes": num(pick(raw, "config", "size_bytes")),
        "key_params": {str(k): v for k, v in as_mapping(pick(raw, "config", "key_params")).items()},
        "val_interval": num(pick(raw, "config", "key_params", "val_interval")),
        "val_enabled": _val_enabled(num(pick(raw, "config", "key_params", "val_interval"))),
        "launcher": {
            "script_path": pick(raw, "launcher", "script_path"),
            "log_path": pick(raw, "launcher", "log_path"),
            "command": pick(raw, "launcher", "command"),
            "cwd": pick(raw, "launcher", "cwd"),
            "env_redacted": {str(k): v for k, v in as_mapping(pick(raw, "launcher", "env_redacted")).items()},
        },
        "expected": {str(k): v for k, v in as_mapping(raw.get("expected")).items()},
        "tags": as_mapping(raw.get("tags")),
        "framework": as_mapping(raw.get("framework")),
        "raw": dict(raw),
    }


def norm_hw_latest(raw: Any) -> dict:
    """Q6 `hw/latest`：每节点最新一次逐卡采样 + `age_s`。"""
    out: dict[str, Any] = {"nodes": [], "max_cards": 0, "has_data": False, "age_s": None}
    if raw is None:
        return out

    container: Any = raw
    if isinstance(raw, Mapping) and isinstance(raw.get("nodes"), (Mapping, list)):
        container = raw["nodes"]
    elif isinstance(raw, Mapping) and isinstance(raw.get("data"), (Mapping, list)):
        container = raw["data"]

    if isinstance(container, Mapping):
        items = []
        for node_id, payload in container.items():
            item = dict(as_mapping(payload))
            item.setdefault("node_id", node_id)
            items.append(item)
    else:
        items = [dict(as_mapping(i)) for i in as_list(container)]

    nodes = []
    max_cards = 0
    ages = []
    for item in items:
        sample = as_mapping(item.get("sample") or item.get("latest") or item)
        cards_raw = item.get("cards") or sample.get("cards") or []
        cards = []
        for card in as_list(cards_raw):
            c = as_mapping(card)
            if not c:
                continue
            cards.append(
                {
                    "card_id": as_int(c.get("card_id") if c.get("card_id") is not None else c.get("npu_id")),
                    "npu_id": as_int(c.get("npu_id")),
                    "health": c.get("health"),
                    "bus_id": c.get("bus_id"),
                    "util_pct": num(c.get("util_pct")),
                    "aicore_pct": num(c.get("aicore_pct")),
                    "aivector_pct": num(c.get("aivector_pct")),
                    "hbm_bw_pct": num(c.get("hbm_bw_pct")),
                    "ctrlcpu_pct": num(c.get("ctrlcpu_pct")),
                    "hbm_used_mb": num(c.get("hbm_used_mb")),
                    "hbm_total_mb": num(c.get("hbm_total_mb")),
                    "hbm_used_pct": num(c.get("hbm_used_pct")),
                    "temp_celsius": num(c.get("temp_celsius")),
                    "power_watts": num(c.get("power_watts")),
                    "freq_mhz": num(c.get("freq_mhz")),
                    "cell_class": card_class(num(c.get("util_pct")), num(c.get("temp_celsius")), num(c.get("hbm_used_pct"))),
                    "has_data": any(
                        c.get(key) is not None
                        for key in ("util_pct", "hbm_used_pct", "temp_celsius", "power_watts", "aicore_pct")
                    ),
                }
            )
        cards.sort(key=lambda c: (c["card_id"] is None, c["card_id"] or 0))
        age_s = num(item.get("age_s"))
        if age_s is None:
            ts = ms_from(item.get("ts_unix_ms") or sample.get("ts_unix_ms") or sample.get("ts"))
            age_s = None if ts is None else max(0.0, (now_ms() - ts) / 1000.0)
        interval_s = num(item.get("interval_s") or sample.get("interval_s"))
        partial = bool(item.get("partial") if item.get("partial") is not None else sample.get("partial"))
        host = as_mapping(item.get("host") or sample.get("host"))
        sample_ts = ms_from(
            item.get("ts_unix_ms")
            or sample.get("ts_unix_ms")
            or sample.get("ts")
            or item.get("ts")
        )
        node = {
            "node_id": item.get("node_id") or sample.get("node_id") or "—",
            "hostname": item.get("hostname") or sample.get("hostname"),
            "age_s": age_s,
            "ts_unix_ms": sample_ts,
            "sample_seq": as_int(item.get("sample_seq") if item.get("sample_seq") is not None else sample.get("sample_seq")),
            "interval_s": interval_s,
            "partial": partial,
            "card_count": len(cards),
            "cards": cards,
            "host": {
                "cpu_util_pct": num(host.get("cpu_util_pct")),
                "mem_used_pct": num(host.get("mem_used_pct")),
                "mem_used_mb": num(host.get("mem_used_mb")),
                "mem_total_mb": num(host.get("mem_total_mb")),
                "load1": num(host.get("load1")),
                "local_disk_free_bytes": num(host.get("local_disk_free_bytes")),
                "local_disk_total_bytes": num(host.get("local_disk_total_bytes")),
                "buffer_dir_free_bytes": num(host.get("buffer_dir_free_bytes")),
            },
            "avg_util_pct": _avg([c["util_pct"] for c in cards]),
            "max_temp_celsius": _max([c["temp_celsius"] for c in cards]),
            "sum_power_watts": _sum_nums(c["power_watts"] for c in cards),
            "avg_hbm_pct": _avg([c["hbm_used_pct"] for c in cards]),
        }
        if age_s is not None:
            ages.append(age_s)
        max_cards = max(max_cards, len(cards))
        nodes.append(node)

    out["nodes"] = nodes
    out["max_cards"] = max_cards
    out["has_data"] = bool(nodes) and any(n["card_count"] for n in nodes)
    out["age_s"] = min(ages) if ages else None
    return out


def _avg(values: Iterable[Any]) -> float | None:
    nums = [v for v in (num(x) for x in values) if v is not None]
    return sum(nums) / len(nums) if nums else None


def _max(values: Iterable[Any]) -> float | None:
    nums = [v for v in (num(x) for x in values) if v is not None]
    return max(nums) if nums else None


def card_class(util: float | None, temp: float | None, hbm: float | None) -> str:
    """卡方格配色（docs/02 §5.2）：温度与显存优先于利用率。"""
    if temp is not None and temp > 85:
        return "cc-bad"
    if hbm is not None and hbm > 90:
        return "cc-bad"
    if temp is not None and temp > 75:
        return "cc-warn"
    if util is None:
        return "cc-none"
    if util > 70:
        return "cc-good"
    if util >= 10:
        return "cc-mid"
    return "cc-low"


def _val_enabled(val_interval: float | None) -> bool | None:
    """F14：`val_interval > 0` 才是启用验证；`0` = 配置明确关闭；取不到 = 未知（不猜）。"""
    if val_interval is None:
        return None
    return val_interval > 0


def val_state(metrics_view: Mapping[str, Any], run_view: Mapping[str, Any]) -> dict:
    """验证曲线状态 —— 决定文案，是契约 F14 的验收项。

    四种状态必须区分开（避免把"配置关闭"说成"数据缺失"）：
    ``data`` / ``disabled``（val_interval=0）/ ``enabled_no_data`` / ``unknown``。
    """
    interval = run_view.get("val_interval")
    enabled = run_view.get("val_enabled")
    if metrics_view.get("val_available"):
        return {
            "kind": "data",
            "title": "验证已启用",
            "text": "本 run 有验证数据，val/loss 与 train/loss 同图显示。",
        }
    if enabled is False:
        return {
            "kind": "disabled",
            "title": "未启用验证（val_interval=0）",
            "text": (
                "训练配置里 val_interval=0，验证被明确关闭，所以不会有 val/loss 曲线。"
                "把 val_interval 改成大于 0 即可启用（val_dataset_param 已配好，无需改训练源码）。"
                "这不是数据缺失，本页不会画 0 或空线。"
            ),
        }
    if enabled is True:
        shown = f"{interval:g}" if isinstance(interval, float) else str(interval)
        return {
            "kind": "enabled_no_data",
            "title": f"验证已启用（val_interval={shown}），尚无验证点",
            "text": (
                "配置已启用验证，但还没有到第一个验证 step"
                f"（iteration % val_interval == 0 时才验证，val_interval={shown}）。"
                "到达后曲线会自动出现，当前不显示任何占位值。"
            ),
        }
    return {
        "kind": "unknown",
        "title": "无验证数据",
        "text": (
            "服务端没有提供 config.key_params.val_interval，无法判断验证是否启用；"
            "因此不显示 val/loss 曲线，也不用 0 或空线占位。"
        ),
    }


def metric_freshness(
    hw_series_view: Any = None,
    *,
    nodes_latest: Any = None,
    now: int | None = None,
) -> list[dict]:
    """按指标族给出"最后更新时间"（F3 v1.1 三级通道）。

    不同指标族的采集间隔差两个数量级（T1 5 s / T2 10–15 s / T3 5–15 min），
    如果只显示一个"采样时间"，用户会误以为所有数字都是同一时刻的。因此逐族给出：
    采集间隔、最后一次非 null 的取值时刻、是否已过期（`stale`）。
    """
    now = now if now is not None else now_ms()
    last_ts: dict[str, int] = {}
    series_nodes = as_list(as_mapping(hw_series_view).get("nodes"))
    for node in series_nodes:
        for item in as_list(as_mapping(node).get("series")):
            metric = as_mapping(item).get("metric")
            if metric not in METRIC_TIERS:
                continue
            for point in points_of(item):
                if point[1] is None:
                    continue
                # hw 时序的 x 轴本身就是 ts_ms（Q5：points 为 [[ts_ms, value]]），
                # 因此第三个元素缺失时用第一个元素（仅当它看起来像 epoch-ms）。
                ts = point[2] if len(point) > 2 else None
                if ts is None:
                    x = point[0]
                    ts = int(x) if x is not None and abs(x) > 1e11 else None
                if ts is None:
                    continue
                if ts > last_ts.get(str(metric), -1):
                    last_ts[str(metric)] = ts

    # 没有时序数据时：用最新一次采样的 age_s 兜底（此时只能说明"本样本包含/不包含该字段"）
    fallback_age = None
    if not last_ts and nodes_latest is not None:
        fallback_age = as_mapping(hw_latest_view(nodes_latest)).get("age_s")
        latest_view = hw_latest_view(nodes_latest)
        present: set[str] = set()
        for node in latest_view["nodes"]:
            for card in node["cards"]:
                for key in METRIC_TIERS:
                    if card.get(key) is not None:
                        present.add(key)
        if fallback_age is not None:
            for key in present:
                last_ts[key] = int(now - float(fallback_age) * 1000)

    out = []
    for metric, (tier, label, interval_hint, stale_after) in METRIC_TIERS.items():
        ts = last_ts.get(metric)
        age_s = None if ts is None else max(0.0, (now - ts) / 1000.0)
        out.append(
            {
                "metric": metric,
                "tier": tier,
                "label": label,
                "interval_hint": interval_hint,
                "ts_unix_ms": ts,
                "age_s": age_s,
                "available": ts is not None,
                "stale": bool(ts is None or (age_s is not None and age_s > stale_after)),
                "stale_after_s": stale_after,
            }
        )
    out.sort(key=lambda item: (item["tier"], item["label"]))
    return out


def hw_latest_view(raw: Any) -> dict:
    """把任意形态的 hw/latest 转成视图模型（避免重复归一化）。"""
    if isinstance(raw, Mapping) and "nodes" in raw and "max_cards" in raw:
        return dict(raw)
    return norm_hw_latest(raw)


def freshness_map(freshness: Sequence[Mapping[str, Any]]) -> dict[str, dict]:
    return {str(item["metric"]): dict(item) for item in freshness}


def norm_series(payload: Any) -> dict:
    """Q3 / Q5 的 series 归一化：`{streams|nodes: {...}}` → 有序列表。"""
    out: dict[str, Any] = {
        "streams": {},
        "stream_order": [],
        "val_available": False,
        "series_count": 0,
        "total_points": 0,
        "decimation": None,
    }
    data = as_mapping(payload)
    streams = data.get("streams")
    if not isinstance(streams, Mapping):
        # 兼容扁平列表： [{"stream":..,"metric":..,"points":[[step,value,ts]]}]
        flat: dict[str, list] = {}
        for item in as_list(data.get("series") or payload):
            item_map = as_mapping(item)
            stream = str(item_map.get("stream") or "train")
            flat.setdefault(stream, []).append(item_map)
        streams = flat

    preferred = ("train/loss", "val/loss", "train/lr", "train/grad_norm")

    def sort_key(item: Mapping) -> tuple:
        metric = str(item.get("metric") or "")
        try:
            idx = preferred.index(metric)
        except ValueError:
            idx = len(preferred)
        return (idx, metric)

    for stream, items in streams.items():
        series = []
        for item in sorted((as_mapping(i) for i in as_list(items)), key=sort_key):
            points = points_of(item)
            if not points:
                continue
            values = [p[1] for p in points if p[1] is not None]
            series.append(
                {
                    "stream": stream,
                    "metric": item.get("metric") or "—",
                    "label": metric_label(item.get("metric")),
                    "unit": item.get("unit") or "",
                    "points": points,
                    "count": len(points),
                    "last_value": values[-1] if values else None,
                    "first_value": values[0] if values else None,
                    "log_ok": bool(values) and all(v > 0 for v in values),
                    "too_many": len(points) > MAX_POINTS_PER_SERIES,
                }
            )
        if series:
            out["streams"][str(stream)] = series
            out["stream_order"].append(str(stream))
            if str(stream) == "val":
                out["val_available"] = True
            out["series_count"] += len(series)
            out["total_points"] += sum(s["count"] for s in series)
    decimation = data.get("decimation")
    out["decimation"] = dict(decimation) if isinstance(decimation, Mapping) else None
    return out


def points_of(item: Any) -> list[list]:
    """把多种点形状统一成 `[[step, value, ts_ms?], ...]`。

    支持：`points` / `values` / `data` 三种键；元素可为 `[step,value(,ts)]`、
    `{"step":..,"value":..,"ts_ms":..}`、`{"x":..,"y":..}`。
    """
    data = as_mapping(item)
    raw_points = data.get("points")
    if raw_points is None:
        raw_points = data.get("values")
    if raw_points is None:
        raw_points = data.get("data")
    out: list[list] = []
    for point in as_list(raw_points):
        if isinstance(point, Mapping):
            step = num(point.get("step") if point.get("step") is not None else point.get("x"))
            value = num(point.get("value") if point.get("value") is not None else point.get("y"))
            ts = ms_from(point.get("ts_ms") or point.get("ts_unix_ms") or point.get("ts"))
        elif isinstance(point, (list, tuple)) and len(point) >= 2:
            step = num(point[0])
            value = num(point[1])
            ts = ms_from(point[2]) if len(point) > 2 else None
        else:
            continue
        if value is None:
            # 缺口：保留 step 但值为 None —— 前端必须断线，不得插值
            out.append([int(step) if step is not None else None, None, ts])
            continue
        out.append([int(step) if step is not None else None, value, ts])
    out.sort(key=lambda p: (p[0] is None, p[0] if p[0] is not None else 0))
    return out


def metric_label(metric: Any) -> str:
    text = str(metric or "")
    known = {
        "train/loss": "训练 loss",
        "val/loss": "验证 loss",
        "train/lr": "学习率 lr",
        "train/grad_norm": "梯度范数 grad_norm",
        "train/iteration_time_ms": "单步耗时",
        "train/consumed_samples": "已消耗样本",
        "train/global_batch_size": "全局批大小",
    }
    return known.get(text, text.split("/")[-1] if "/" in text else text or "—")


def norm_events(payload: Any) -> list[dict]:
    data = payload if isinstance(payload, (list, tuple)) else as_mapping(payload).get("events")
    events = []
    for item in as_list(data):
        ev = as_mapping(item)
        if not ev:
            continue
        payload_obj = ev.get("payload")
        rows = []
        if isinstance(payload_obj, Mapping):
            rows = [{"key": str(k), "value": _payload_value(v)} for k, v in payload_obj.items()]
        events.append(
            {
                "event_id": ev.get("event_id") or ev.get("record_id"),
                "kind": ev.get("kind") or "note",
                "kind_label": event_label(ev.get("kind")),
                "severity": ev.get("severity") or "info",
                "severity_class": severity_class(ev.get("severity")),
                "severity_label": SEVERITY_LABELS.get(str(ev.get("severity") or "info"), "信息"),
                "step": as_int(ev.get("step")),
                "ts_unix_ms": ms_from(ev.get("ts_unix_ms") or ev.get("ts")),
                "message": ev.get("message") or "",
                "payload_rows": rows,
                "payload": dict(payload_obj) if isinstance(payload_obj, Mapping) else {},
            }
        )
    events.sort(key=lambda e: (e["ts_unix_ms"] is None, -(e["ts_unix_ms"] or 0)))
    return events


def _payload_value(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (int, float)):
        return fmt_num(value)
    if isinstance(value, (Mapping, list, tuple)):
        try:
            import json

            return json.dumps(value, ensure_ascii=False)[:400]
        except Exception:  # pragma: no cover - 极少数不可序列化对象
            return str(value)[:400]
    return str(value)


def norm_assets(payload: Any) -> list[dict]:
    data = payload if isinstance(payload, (list, tuple)) else as_mapping(payload).get("assets")
    out = []
    for item in as_list(data):
        asset = as_mapping(item)
        if not asset:
            continue
        archive = as_mapping(asset.get("archive"))
        model_ref = as_mapping(asset.get("model_ref"))
        location = as_mapping(asset.get("location"))
        state = archive.get("state") or asset.get("archive_state") or "none"
        completeness = as_mapping(asset.get("completeness"))
        # 服务端现已把判据**展平**到资产顶层（`complete` / `shard_count` / `shard_expected` /
        # `checkpointed_iteration`）；旧的嵌套 `completeness.*` 仍作为回退，两种形状都吃。
        complete = asset.get("complete")
        if complete is None:
            complete = completeness.get("complete")
        if complete is None and asset.get("incomplete") is not None:
            complete = not bool(asset.get("incomplete"))
        shard_count = as_int(asset.get("shard_count"))
        if shard_count is None:
            shard_count = as_int(completeness.get("shards"))
        checkpointed_iteration = as_int(asset.get("checkpointed_iteration"))
        if checkpointed_iteration is None:
            checkpointed_iteration = as_int(completeness.get("checkpointed_iteration"))
        out.append(
            {
                "asset_id": asset.get("asset_id") or asset.get("id"),
                "run_id": asset.get("run_id"),
                "run_name": asset.get("run_name"),
                "project": asset.get("project"),
                "kind": asset.get("kind") or "—",
                "name": asset.get("name") or "—",
                "step": as_int(asset.get("step")),
                "path": asset.get("path"),
                "size_bytes": num(asset.get("size_bytes")),
                "file_count": as_int(asset.get("file_count")),
                "largest_file_bytes": num(asset.get("largest_file_bytes")),
                "manifest_sha256": asset.get("manifest_sha256"),
                "format": asset.get("format"),
                "created_at_unix_ms": ms_from(asset.get("created_at_unix_ms") or asset.get("created_at")),
                "keep": asset.get("keep"),
                "model_family": model_ref.get("family"),
                "storage": location.get("storage"),
                "node_id": location.get("node_id"),
                "archive_state": state,
                "archive_state_label": archive_label(state),
                "target_path": archive.get("target_path"),
                "job_id": archive.get("job_id"),
                # F13（v1.1）：checkpoint 是否写完的判据（不是"目录存在"）
                "complete": complete,
                "incomplete_reason": completeness.get("reason") or asset.get("incomplete_reason"),
                "checkpointed_iteration": checkpointed_iteration,
                "shard_count": shard_count,
                "shard_expected": as_int(asset.get("shard_expected")) or as_int(completeness.get("shard_expected")),
                "incomplete": complete is False,
                "dedup_ratio": num(asset.get("dedup_ratio")),
                "unique_bytes": num(asset.get("unique_bytes")),
                "tags": as_mapping(asset.get("tags")),
                "raw": dict(asset),
            }
        )
    out.sort(key=lambda a: (a["created_at_unix_ms"] is None, -(a["created_at_unix_ms"] or 0)))
    return out


def norm_archive_jobs(payload: Any) -> list[dict]:
    data = payload if isinstance(payload, (list, tuple)) else as_mapping(payload).get("jobs")
    out = []
    for item in as_list(data):
        job = as_mapping(item)
        if not job:
            continue
        done = num(job.get("bytes_done"))
        total = num(job.get("bytes_total"))
        pct = None
        if done is not None and total:
            pct = max(0.0, min(100.0, 100.0 * done / total))
        state = str(job.get("state") or "queued")
        out.append(
            {
                "job_id": job.get("job_id") or job.get("id"),
                "asset_id": job.get("asset_id"),
                "asset_name": job.get("asset_name") or job.get("name"),
                "run_id": job.get("run_id"),
                "run_name": job.get("run_name"),
                "state": state,
                "state_label": ARCHIVE_STATE_LABELS.get(state, f"未知({state})"),
                "bytes_done": done,
                "bytes_total": total,
                "pct": pct,
                "rate_bps": num(job.get("rate_bps")),
                "eta_s": num(job.get("eta_s")),
                "files_done": as_int(job.get("files_done")),
                "files_total": as_int(job.get("files_total")),
                "current_file": job.get("current_file"),
                "error": job.get("error"),
                "target_path": job.get("target_path"),
                "log_tail": [str(x) for x in as_list(job.get("log_tail"))][-20:],
                "created_at_unix_ms": ms_from(job.get("created_at_unix_ms") or job.get("created_at")),
                "updated_at_unix_ms": ms_from(job.get("updated_at_unix_ms") or job.get("updated_at")),
                "cancel_requested": job.get("cancel_requested"),
                "precheck": as_mapping(job.get("precheck")),
                "dry_run": as_mapping(job.get("dry_run")),
            }
        )
    return out


def _tags_list(raw: Any) -> list[str]:
    """tags 可能是 list（schema）或 dict（DB 的 JSONB 列）—— 两种都要能显示。"""
    if isinstance(raw, Mapping):
        out = []
        for key, value in raw.items():
            if value is None or value is True or value == "":
                out.append(str(key))
            else:
                out.append(f"{key}={value}")
        return out
    return [str(t) for t in as_list(raw)]


def norm_datasets(payload: Any) -> list[dict]:
    data = payload if isinstance(payload, (list, tuple)) else as_mapping(payload).get("datasets")
    out = []
    for item in as_list(data):
        ds = as_mapping(item)
        if not ds:
            continue
        meta = as_mapping(ds.get("meta"))
        out.append(
            {
                "dataset_id": ds.get("dataset_id") or ds.get("id"),
                "name": ds.get("name") or "—",
                "role": ds.get("role") or "other",
                "format": ds.get("format"),
                "path": ds.get("path"),
                "size_bytes": num(ds.get("size_bytes")),
                "file_count": as_int(ds.get("file_count")),
                "num_samples": as_int(ds.get("num_samples")),
                "num_tokens": as_int(ds.get("num_tokens")),
                "sha256": ds.get("sha256"),
                "source": meta.get("source"),
                "previewable": ds.get("previewable"),
                "tags": _tags_list(ds.get("tags")),
                "run_refs": [str(r) for r in as_list(ds.get("run_refs"))],
                "created_at_unix_ms": ms_from(ds.get("created_at_unix_ms") or ds.get("created_at")),
                "meta": dict(meta),
                "raw": dict(ds),
            }
        )
    out.sort(key=lambda d: (d["role"], d["name"]))
    return out


def norm_dataset_detail(raw: Any) -> dict | None:
    if not isinstance(raw, Mapping):
        return None
    base = norm_datasets([raw])
    detail = base[0] if base else None
    if detail is None:
        return None
    meta_rows = []
    for key, value in sorted(as_mapping(detail.get("meta")).items()):
        if isinstance(value, (Mapping, list, tuple)):
            continue
        meta_rows.append({"key": str(key), "value": _payload_value(value)})
    schema = as_mapping(raw.get("schema"))
    fields = []
    for field in as_list(schema.get("fields")):
        f = as_mapping(field)
        if f:
            fields.append({"name": f.get("name"), "type": f.get("type"), "desc": f.get("desc")})
    detail["meta_rows"] = meta_rows
    detail["schema_fields"] = fields
    detail["schema_format"] = schema.get("format")
    detail["location"] = as_mapping(raw.get("location"))
    detail["files_inline"] = as_list(raw.get("files"))
    detail["files_available_flag"] = raw.get("files_available")
    detail["meta"] = dict(as_mapping(detail.get("meta")))
    detail["meta_preview_text"] = _meta_preview_text(raw)
    return detail


def _meta_preview_text(raw: Mapping) -> str:
    import json

    payload = {
        "dataset_id": raw.get("dataset_id") or raw.get("id"),
        "name": raw.get("name"),
        "role": raw.get("role"),
        "format": raw.get("format"),
        "path": raw.get("path"),
        "size_bytes": raw.get("size_bytes"),
        "file_count": raw.get("file_count"),
        "num_samples": raw.get("num_samples"),
        "num_tokens": raw.get("num_tokens"),
        "sha256": raw.get("sha256"),
        "tags": as_list(raw.get("tags")),
        "location": as_mapping(raw.get("location")),
        "schema": as_mapping(raw.get("schema")),
        "meta": as_mapping(raw.get("meta")),
        "extra": as_mapping(raw.get("extra")),
    }
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False)


def norm_nodes(payload: Any) -> list[dict]:
    data = payload if isinstance(payload, (list, tuple)) else as_mapping(payload).get("nodes")
    out = []
    for item in as_list(data):
        node = as_mapping(item)
        if not node:
            continue
        npu = as_mapping(node.get("npu"))
        disk = as_mapping(node.get("disk"))
        count = as_int(npu.get("count"))
        if count is None:
            count = as_int(node.get("npu_count"))
        if not disk:
            # server-core 的 list_nodes 把磁盘信息放在 sys_snapshot.mounts 里
            mounts = as_list(pick(node, "sys_snapshot", "mounts"))
            for mount in mounts:
                mount_map = as_mapping(mount)
                if mount_map and str(mount_map.get("path")) in ("/", "/home", "/share"):
                    disk = {
                        "path": mount_map.get("path"),
                        "free_bytes": num(mount_map.get("free_bytes")),
                        "total_bytes": num(mount_map.get("size_bytes")) or num(mount_map.get("total_bytes")),
                    }
                    break
        # `has_hw=false` 表示该节点**还没有任何硬件采样**：此时 `avg_util_pct` 即使给了 0
        # 也不是"真的 0%"，必须显示 `—`（服务端已明确区分"真 0"与"没数据"）。
        has_hw = node.get("has_hw")
        avg_util = first_num(node, (("avg_util_pct",),))
        if has_hw is False:
            avg_util = None
        avg_hbm = first_num(node, (("avg_hbm_pct",),))
        if has_hw is False:
            avg_hbm = None
        out.append(
            {
                "node_id": node.get("node_id") or "—",
                "hostname": node.get("hostname"),
                "ip": node.get("ip") or node.get("pod_ip"),
                "online": node.get("online"),
                "last_seen_ms": ms_from(node.get("last_seen_ms") or node.get("last_seen_unix_ms")),
                "driver_version": node.get("driver_version") or pick(node, "software", "driver_version"),
                "cann_version": node.get("cann_version") or pick(node, "software", "cann_version"),
                "npu_model": npu.get("model") or node.get("npu_model"),
                "npu_count": count,
                "cards_label": f"{count} 卡" if count else "—",
                "has_hw": None if has_hw is None else bool(has_hw),
                "avg_util_pct": avg_util,
                "avg_hbm_pct": avg_hbm,
                "disk": {
                    "path": disk.get("path") or node.get("disk_path"),
                    "free_bytes": num(disk.get("free_bytes")),
                    "total_bytes": num(disk.get("total_bytes")),
                    "pct": num(disk.get("pct")),
                },
                "hw_interval_s": num(node.get("hw_interval_s") or pick(node, "collection", "hw_interval_s")),
                "expected_missing": as_mapping(node.get("expected_missing")),
                "raw": dict(node),
            }
        )
    out.sort(key=lambda n: str(n["node_id"]))
    return out


def norm_usage_from_stats(stats: Any) -> dict:
    """从 Q15 stats 中提取归档/磁盘水位（键名多形态兼容）。"""
    return usage_from_scopes(stats)


def norm_stats(stats: Any) -> dict:
    """Q15 视图模型。

    兼容两种口径：
    * 简单形态：`batches_per_min / records_per_s / duplicate_ratio / buffer_dropped …`
    * `server-core` 的 `get_stats()`：窗口内的累计量（`batches / records / runs_started /
      duplicate_batch_ids / client_dropped_records / since_unix_ms`），这里按窗口时长换算成速率。
    """
    data = as_mapping(stats)
    since = ms_from(data.get("since_unix_ms"))
    elapsed_s = None
    if since is not None:
        elapsed_s = max(1.0, (now_ms() - since) / 1000.0)
    batches = first_num(data, (("batches",), ("batches_total",)))
    records = first_num(data, (("records",), ("records_total",)))
    dup_batches = first_num(data, (("duplicate_batch_ids",),))

    batches_per_min = first_num(data, (("batches_per_min",), ("throughput", "batches_per_min")))
    if batches_per_min is None and batches is not None and elapsed_s:
        batches_per_min = batches / (elapsed_s / 60.0)
    records_per_s = first_num(data, (("records_per_s",), ("throughput", "records_per_s")))
    if records_per_s is None and records is not None and elapsed_s:
        records_per_s = records / elapsed_s
    duplicate_ratio = first_num(data, (("duplicate_ratio",), ("duplicates", "ratio")))
    if duplicate_ratio is None and dup_batches is not None and batches:
        duplicate_ratio = dup_batches / batches

    runs_started = first_num(data, (("runs_started",),))
    return {
        "raw": dict(data),
        "runs_running": first_num(data, (("runs_running",), ("active_runs",), ("counters", "runs_running"))),
        "runs_today": first_num(data, (("runs_today",), ("runs_new_24h",), ("runs", "today"), ("runs_started",))),
        "runs_started": runs_started,
        "batches_per_min": batches_per_min,
        "records_per_s": records_per_s,
        "bytes_per_s": first_num(data, (("bytes_per_s",), ("throughput", "bytes_per_s"))),
        "duplicate_ratio": duplicate_ratio,
        "duplicate_batches": dup_batches,
        "records_rejected": first_num(data, (("records_rejected",),)),
        "replay_batches": first_num(data, (("replay_batches",),)),
        "db_size_bytes": first_num(data, (("db_size_bytes",), ("db", "size_bytes"))),
        "http_4xx": first_num(data, (("http_4xx",), ("errors", "http_4xx"))),
        "http_5xx": first_num(data, (("http_5xx",), ("errors", "http_5xx"))),
        "buffer_dropped": first_num(data, (("buffer_dropped",), ("dropped_total",), ("client_dropped_records",))),
        "window": data.get("window"),
        "window_elapsed_s": elapsed_s,
    }


_USAGE_KEYS = ("archive_usage", "archive", "share_usage", "share", "disk_usage", "disk", "storage", "usage")


def usage_from_scopes(*candidates: Any) -> dict:
    """按优先级挑第一个"有数据"的容量来源。

    候选可以是 `store.archive_usage()` 的返回、`get_stats()` 的返回（容量可能在
    `share`/`usage` 等子键下）、或 `list_archive_jobs()` 返回里的 `usage`。
    """
    for candidate in candidates:
        if candidate is None:
            continue
        usage = norm_usage(candidate)
        if usage["available"]:
            return usage
        data = as_mapping(candidate)
        for key in _USAGE_KEYS:
            nested = data.get(key)
            if isinstance(nested, Mapping):
                usage = norm_usage(nested)
                if usage["available"]:
                    usage["path"] = usage["path"] or f"{key}"
                    return usage
    return norm_usage(None)


def norm_incremental(payload: Any) -> dict:
    """把 Q9（或 store.get_run_incremental）归一成契约 §5-Q9 的形状。

    前端只认这一份形状，因此 server-core 的返回即使略有差异也不会打断实时刷新。
    """
    data = as_mapping(payload)
    run_raw = as_mapping(data.get("run"))
    counters = run_raw.get("counters") or data.get("counters")
    metrics: list[dict] = []
    for item in as_list(data.get("metrics")):
        item_map = as_mapping(item)
        if "points" in item_map or "values" in item_map:
            stream = str(item_map.get("stream") or "train")
            metric = item_map.get("metric") or "—"
            for point in points_of(item_map):
                metrics.append(
                    {"stream": stream, "metric": metric, "step": point[0], "value": point[1], "ts_ms": point[2]}
                )
            continue
        if "metric" in item_map and ("step" in item_map or "value" in item_map):
            metrics.append(
                {
                    "stream": str(item_map.get("stream") or "train"),
                    "metric": item_map.get("metric"),
                    "step": as_int(item_map.get("step")),
                    "value": num(item_map.get("value")),
                    "ts_ms": ms_from(item_map.get("ts_ms") or item_map.get("ts_unix_ms")),
                }
            )
            continue
        nested = item_map.get("streams")
        if isinstance(nested, Mapping):
            for stream, series in nested.items():
                for s in as_list(series):
                    s_map = as_mapping(s)
                    metric = s_map.get("metric") or "—"
                    for point in points_of(s_map):
                        metrics.append(
                            {"stream": str(stream), "metric": metric, "step": point[0], "value": point[1], "ts_ms": point[2]}
                        )
            continue
        # server-core 的形状： [{"stream": "train", "series": [{metric, unit, points}]}]
        stream_series = item_map.get("series")
        if isinstance(stream_series, (list, tuple)):
            stream = str(item_map.get("stream") or "train")
            for s in stream_series:
                s_map = as_mapping(s)
                metric = s_map.get("metric") or "—"
                for point in points_of(s_map):
                    metrics.append(
                        {"stream": stream, "metric": metric, "step": point[0], "value": point[1], "ts_ms": point[2]}
                    )
    events = norm_events(data.get("events")) if data.get("events") is not None else []
    hw_raw = data.get("hw_latest") if data.get("hw_latest") is not None else data.get("hw")
    return {
        "next_seq": as_int(data.get("next_seq")) or 0,
        "server_ts_unix_ms": ms_from(data.get("server_ts_unix_ms")) or now_ms(),
        "run": {
            "status": run_raw.get("status"),
            "status_label": status_label(run_raw.get("status")) if run_raw.get("status") else None,
            "status_class": status_class(run_raw.get("status")) if run_raw.get("status") else None,
            "last_step": as_int(run_raw.get("last_step")),
            "total_steps": as_int(run_raw.get("total_steps")),
            "eta_s": num(run_raw.get("eta_s")),
            "health": norm_health(counters or {}, server_health=run_raw.get("health")),
            "counters": norm_counters(counters or {}),
        },
        "metrics": metrics,
        "events": events,
        "hw_latest": norm_hw_latest(hw_raw) if hw_raw is not None else None,
        "assets": norm_assets(data.get("assets")) if data.get("assets") is not None else [],
    }


def norm_gaps(payload: Any) -> list[dict]:
    """缺口列表：用于图上的缺口标记与页面提示（不得假装曲线连续）。"""
    data = as_mapping(payload)
    raw_gaps = payload if isinstance(payload, (list, tuple)) else data.get("gaps")
    out = []
    for item in as_list(raw_gaps):
        gap = as_mapping(item)
        if not gap:
            continue
        start = ms_from(gap.get("from_ts_unix_ms") or gap.get("from_ts") or gap.get("start_ts"))
        end = ms_from(gap.get("to_ts_unix_ms") or gap.get("to_ts") or gap.get("end_ts"))
        out.append(
            {
                "node_id": gap.get("node_id"),
                "from_ts_unix_ms": start,
                "to_ts_unix_ms": end,
                "missing_samples": as_int(gap.get("missing_samples") or gap.get("count")),
                "reason": gap.get("reason"),
                "duration_s": None if start is None or end is None else max(0.0, (end - start) / 1000.0),
            }
        )
    return out


def norm_hw_series(payload: Any) -> dict:
    """Q5 / `get_run_hw` 归一化：节点 → 采样间隔 → 逐卡/聚合曲线 + 缺口。"""
    data = as_mapping(payload)
    container = data.get("nodes")
    if container is None:
        container = data.get("data")
    nodes = []
    if isinstance(container, Mapping):
        iterable = []
        for node_id, value in container.items():
            item = dict(as_mapping(value))
            item.setdefault("node_id", node_id)
            iterable.append(item)
    else:
        iterable = [dict(as_mapping(i)) for i in as_list(container)]

    for item in iterable:
        series = []
        for s in as_list(item.get("series")):
            s_map = as_mapping(s)
            points = points_of(s_map)
            if not points:
                continue
            metric = s_map.get("metric") or "—"
            card = as_int(s_map.get("card"))
            series.append(
                {
                    "card": card,
                    "metric": metric,
                    "label": HW_METRIC_LABELS.get(str(metric), str(metric)),
                    "points": points,
                    "count": len(points),
                    "too_many": len(points) > MAX_POINTS_PER_SERIES,
                }
            )
        aggregate = []
        for s in as_list(item.get("aggregate")):
            s_map = as_mapping(s)
            points = points_of(s_map)
            if not points:
                continue
            aggregate.append(
                {
                    "metric": s_map.get("metric") or "—",
                    "label": s_map.get("metric") or "—",
                    "points": points,
                    "count": len(points),
                    "too_many": len(points) > MAX_POINTS_PER_SERIES,
                }
            )
        gaps = norm_gaps({"gaps": item.get("gaps")})
        cards = sorted({s["card"] for s in series if s["card"] is not None})
        nodes.append(
            {
                "node_id": item.get("node_id") or "—",
                "interval_s": num(item.get("interval_s")),
                "bucket_s": item.get("bucket_s") or data.get("bucket_s") or "raw",
                "partial": bool(item.get("partial")),
                "series": series,
                "aggregate": aggregate,
                "gaps": gaps,
                "cards": cards,
                "card_count": len(cards),
                "total_points": sum(s["count"] for s in series) + sum(s["count"] for s in aggregate),
            }
        )
    return {"nodes": nodes, "gaps": norm_gaps(data), "bucket_s": data.get("bucket_s") or "raw"}


def norm_system(payload: Any) -> dict:
    """Q7 `system` 归一化：最新快照 + 历史。

    兼容：
    * `{"latest": {...}, "history": [...]}`（契约形状）
    * `server-core` 的 `{"run_id":…, "nodes": {node_id: {ts_unix_ms, doc: {...}}}}`（按节点分组的快照）
    * 直接一份裸快照（含 host/accelerator/software/topology）
    """
    if payload is None:
        return {"available": False, "latest": None, "history": [], "nodes": []}
    data = as_mapping(payload)
    latest = data.get("latest") or data.get("snapshot") or data.get("current")
    history = as_list(data.get("history") or data.get("snapshots"))

    grouped = data.get("nodes")
    if latest is None and isinstance(grouped, Mapping) and grouped:
        snapshots = []
        for node_id, item in grouped.items():
            item_map = as_mapping(item)
            doc = as_mapping(item_map.get("doc"))
            merged = dict(doc) if doc else dict(item_map)
            merged.setdefault("node_id", item_map.get("node_id") or node_id)
            merged.setdefault("ts_unix_ms", item_map.get("ts_unix_ms"))
            merged.setdefault("snapshot_id", item_map.get("snapshot_id"))
            snapshots.append(merged)
        if snapshots:
            latest = snapshots[0]
            history = snapshots[1:] + history

    if latest is None and not history and data:
        # 直接给了一份快照
        if any(key in data for key in ("host", "accelerator", "software", "topology")):
            latest = data
    snapshots = []
    if latest is not None:
        snapshots.append(as_mapping(latest))
    snapshots.extend(as_mapping(h) for h in history if isinstance(h, Mapping))

    nodes = []
    for snap in snapshots:
        host = as_mapping(snap.get("host"))
        accel = as_mapping(snap.get("accelerator"))
        soft = as_mapping(snap.get("software"))
        topo = as_mapping(snap.get("topology"))
        mounts = [
            {
                "path": m.get("path"),
                "fstype": m.get("fstype"),
                "size_bytes": num(m.get("size_bytes")),
                "free_bytes": num(m.get("free_bytes")),
            }
            for m in as_list(snap.get("mounts"))
            if isinstance(m, Mapping)
        ]
        nics = [
            {
                "name": n.get("name"),
                "ipv4": as_list(n.get("ipv4")),
                "mtu": as_int(n.get("mtu")),
                "role": n.get("role"),
            }
            for n in as_list(snap.get("nics"))
            if isinstance(n, Mapping)
        ]
        nodes.append(
            {
                "node_id": snap.get("node_id") or "—",
                "ts_unix_ms": ms_from(snap.get("ts_unix_ms") or snap.get("ts")),
                "host": {
                    "hostname": host.get("hostname"),
                    "os": host.get("os"),
                    "kernel": host.get("kernel"),
                    "arch": host.get("arch"),
                    "cpu_model": host.get("cpu_model"),
                    "cpu_cores": as_int(host.get("cpu_cores")),
                    "mem_total_mb": num(host.get("mem_total_mb")),
                    "timezone": host.get("timezone"),
                    "containerized": host.get("containerized"),
                    "container_id_short": host.get("container_id_short"),
                },
                "accelerator": {
                    "vendor": accel.get("vendor"),
                    "model": accel.get("model"),
                    "soc": accel.get("soc"),
                    "count": as_int(accel.get("count")),
                    "hbm_total_mb_per_card": num(accel.get("hbm_total_mb_per_card")),
                },
                "software": {
                    "driver_version": soft.get("driver_version"),
                    "firmware_version": soft.get("firmware_version"),
                    "cann_version": soft.get("cann_version"),
                    "python": soft.get("python"),
                    "torch": soft.get("torch"),
                    "torch_npu": soft.get("torch_npu"),
                    "transformers": soft.get("transformers"),
                    "mindspeed_mm_commit": soft.get("mindspeed_mm_commit"),
                },
                "nics": nics,
                "mounts": mounts,
                "topology": {
                    "nodes": as_int(topo.get("nodes")),
                    "cards_per_node": as_int(topo.get("cards_per_node")),
                    "rank_map": [r for r in as_list(topo.get("rank_map")) if isinstance(r, Mapping)],
                    "parallel": as_mapping(topo.get("parallel")),
                },
                "collection": as_mapping(snap.get("collection")),
            }
        )
    return {
        "available": bool(nodes),
        "latest": nodes[0] if nodes else None,
        "history": nodes[1:],
        "nodes": nodes,
    }


def norm_projects(payload: Any) -> list[dict]:
    out = []
    for item in as_list(payload):
        project = as_mapping(item)
        if not project:
            continue
        out.append(
            {
                "project": project.get("project") or project.get("name") or "—",
                "run_count": as_int(project.get("run_count")),
                "last_activity_unix_ms": ms_from(
                    project.get("last_activity_unix_ms") or project.get("last_activity")
                ),
            }
        )
    return out


# --------------------------------------------------------------------------- #
# 5. 页面上下文装配
# --------------------------------------------------------------------------- #


def shell_context(issues: PageIssues) -> dict:
    """顶栏共用：归档容量水位 + 采集健康角标（每个页面都有）。"""
    stats_raw = call("get_stats", window="24h", issues=issues, default=None)
    stats = norm_stats(stats_raw)
    usage = usage_from_scopes(call("archive_usage", issues=issues, default=None), stats_raw)
    global_health = {
        "level": "unknown",
        "label": "无上报数据",
        "ratio": 0.0,
        "lost": 0.0,
        "missing_total": 0.0,
        "details": [],
    }
    if stats_raw:
        dup = stats["duplicate_ratio"]
        dropped = stats["buffer_dropped"]
        http5xx = stats["http_5xx"]
        level = "green"
        label = "采集正常"
        if http5xx and http5xx > 0:
            level, label = "red", "服务端错误"
        elif dropped and dropped > 0:
            level, label = "yellow", "有丢弃"
        global_health = {
            "level": level,
            "label": label,
            "ratio": 0.0,
            "lost": dropped or 0.0,
            "missing_total": 0.0,
            "details": [
                {"key": "上报吞吐", "value": f"{fmt_num(stats['batches_per_min'], 1)} 批/分钟"},
                {"key": "重复批占比", "value": "—" if dup is None else fmt_pct(dup * 100 if dup <= 1 else dup)},
                {"key": "丢弃事件", "value": fmt_int(dropped)},
                {"key": "HTTP 4xx", "value": fmt_int(stats["http_4xx"])},
                {"key": "HTTP 5xx", "value": fmt_int(http5xx)},
                {"key": "数据库大小", "value": fmt_bytes(stats["db_size_bytes"])},
                {"key": "统计窗口", "value": stats["window"] or "24h"},
            ],
        }
    return {"archive_usage": usage, "health": global_health, "stats": stats}


def base_context(
    issues: PageIssues,
    *,
    active_nav: str,
    title: str,
    shell: Mapping[str, Any] | None = None,
) -> dict:
    shell = dict(shell) if shell is not None else shell_context(issues)
    return {
        "shell": shell,
        "archive_usage": shell.get("archive_usage"),
        "page_errors": list(issues),
        "active_nav": active_nav,
        "page_title": title,
        "api_base": "/api/v1",
        "frag_base": "/fragments",
    }


def _norm_runs(payload: Any) -> tuple[list[dict], str | None, int | None]:
    data = as_mapping(payload)
    runs_raw = data.get("runs") if "runs" in data else payload
    runs = [r for r in (norm_run(r) for r in as_list(runs_raw)) if r]
    return runs, data.get("next_cursor"), as_int(data.get("total_estimate"))


# --------------------------------------------------------------------------- #
# 6. 页面路由（契约 §4 的 7 个路由，模板与顶层上下文键严格对应）
# --------------------------------------------------------------------------- #


@router.get("/", response_class=HTMLResponse)
def page_overview(request: Request) -> HTMLResponse:
    issues = PageIssues()
    shell = shell_context(issues)
    payload = call("list_runs", limit=50, sort="started_at", order="desc", issues=issues, default=None)
    runs, _cursor, total = _norm_runs(payload)
    active = [r for r in runs if r["status"] in {"running", "stale"}][:12]
    recent = [r for r in runs if r["status"] not in {"running", "stale"}][:10]
    projects = norm_projects(call("list_projects", issues=issues, default=None))
    nodes = norm_nodes(call("list_nodes", issues=issues, default=None))
    stats = norm_stats(call("get_stats", window="24h", issues=issues, default=None))
    ctx = base_context(issues, active_nav="overview", title="总览", shell=shell)
    ctx.update(
        {
            "projects": projects,
            "active_runs": active,
            "recent_runs": recent,
            "nodes": nodes,
            "archive_usage": shell.get("archive_usage"),
            "stats": stats,
            "runs_total_estimate": total,
        }
    )
    return render("pages/overview.html", ctx)


@router.get("/runs", response_class=HTMLResponse)
def page_runs(
    request: Request,
    project: str | None = None,
    status: str | None = None,
    node_id: str | None = None,
    q: str | None = None,
    sort: str | None = None,
    order: str | None = None,
    cursor: str | None = None,
    limit: int = 50,
) -> HTMLResponse:
    issues = PageIssues()
    limit = max(1, min(int(limit or 50), 500))
    filters = {
        "project": project,
        "status": status,
        "node_id": node_id,
        "q": q,
        "sort": sort or "started_at",
        "order": order or "desc",
        "limit": limit,
    }
    payload = call(
        "list_runs",
        project=project or None,
        status=status or None,
        node_id=node_id or None,
        q=q or None,
        sort=filters["sort"],
        order=filters["order"],
        limit=limit,
        cursor=cursor or None,
        issues=issues,
        default=None,
    )
    runs, next_cursor, total = _norm_runs(payload)
    projects = norm_projects(call("list_projects", issues=issues, default=None))
    ctx = base_context(issues, active_nav="runs", title="训练")
    ctx.update(
        {
            "runs": runs,
            "next_cursor": next_cursor,
            "filters": filters,
            "projects": projects,
            "runs_total_estimate": total,
        }
    )
    return render("pages/runs.html", ctx)


@router.get("/runs/{run_id}", response_class=HTMLResponse)
def page_run_detail(request: Request, run_id: str) -> Response:
    issues = PageIssues()
    raw = call("get_run", run_id, issues=issues, default=None)
    run = norm_run(raw)
    if run is None:
        ctx = base_context(issues, active_nav="runs", title="Run 不存在")
        ctx.update({"run_id": run_id, "run": None})
        return render("pages/run_detail.html", ctx)

    metrics_raw = call(
        "get_run_metrics",
        run_id,
        streams=("train", "val"),
        metrics=None,
        from_step=None,
        to_step=None,
        max_points=2000,
        decimation="minmax",
        issues=issues,
        default=None,
    )
    metrics = norm_series(metrics_raw)
    events = norm_events(call("get_run_events", run_id, limit=200, issues=issues, default=None))
    hw_latest = norm_hw_latest(call("get_run_hw_latest", run_id, issues=issues, default=None))
    system = norm_system(call("get_run_system", run_id, issues=issues, default=None))
    config_raw = call("get_run_config_raw", run_id, issues=issues, default=None)
    assets = norm_assets(call("get_run_assets", run_id, issues=issues, default=None))
    hw_series_raw = call(
        "get_run_hw",
        run_id,
        node_id=None,
        cards=None,
        metrics=None,
        from_ts_ms=None,
        to_ts_ms=None,
        bucket_s="raw",
        max_points=1200,
        issues=issues,
        default=None,
    )
    hw_series = norm_hw_series(hw_series_raw)
    freshness = metric_freshness(hw_series, nodes_latest=hw_latest)
    state = val_state(metrics, run)

    ctx = base_context(issues, active_nav="runs", title=run["run_name"])
    ctx.update(
        {
            "run": run,
            "metrics": metrics,
            "events": events,
            "hw_latest": hw_latest,
            "system": system,
            "config_raw": config_raw,
            "assets": assets,
            "hw_series": hw_series,
            "val_state": state,
            "freshness": freshness,
            "freshness_map": freshness_map(freshness),
            "tier_notes": HW_TIER_NOTES,
            "since_seq": 0,
        }
    )
    return render("pages/run_detail.html", ctx)


@router.get("/hardware", response_class=HTMLResponse)
def page_hardware(request: Request, node: str | None = None) -> HTMLResponse:
    issues = PageIssues()
    nodes = norm_nodes(call("list_nodes", issues=issues, default=None))
    selected = node or (nodes[0]["node_id"] if nodes else None)
    hw_latest = norm_hw_latest(
        call("list_nodes_hw_latest", node_ids=[selected] if selected else None, issues=issues, default=None)
    )

    latest_run = None
    hw_series = {"nodes": [], "gaps": [], "bucket_s": "raw"}
    if selected:
        payload = call("list_runs", node_id=selected, sort="started_at", order="desc", limit=1, issues=issues, default=None)
        runs, _c, _t = _norm_runs(payload)
        if runs:
            latest_run = runs[0]
            hw_series = norm_hw_series(
                call(
                    "get_run_hw",
                    latest_run["run_id"],
                    node_id=selected,
                    cards=None,
                    metrics=None,
                    from_ts_ms=None,
                    to_ts_ms=None,
                    bucket_s="raw",
                    max_points=1200,
                    issues=issues,
                    default=None,
                )
            )
    gaps = norm_gaps({"gaps": hw_series.get("gaps")})
    freshness = metric_freshness(hw_series, nodes_latest=hw_latest)
    ctx = base_context(issues, active_nav="hardware", title="硬件监控")
    ctx.update(
        {
            "nodes": nodes,
            "hw_latest": hw_latest,
            "selected_node": selected,
            "hw_series": hw_series,
            "gaps": gaps,
            "latest_run": latest_run,
            "freshness": freshness,
            "freshness_map": freshness_map(freshness),
            "tier_notes": HW_TIER_NOTES,
            "suggested_hw_interval_s": 5,
        }
    )
    return render("pages/hardware.html", ctx)


@router.get("/hardware/{node_id}")
def page_hardware_node(node_id: str) -> RedirectResponse:
    """`/hardware/{node_id}` → `/hardware?node=...`（docs/02 §5.1 P2b）。"""
    return RedirectResponse(f"/hardware?{urlencode({'node': node_id})}", status_code=307)


@router.get("/models", response_class=HTMLResponse)
def page_models(
    request: Request,
    project: str | None = None,
    kind: str | None = None,
    archive_state: str | None = None,
    model_family: str | None = None,
) -> HTMLResponse:
    issues = PageIssues()
    filters = {
        "project": project,
        "kind": kind,
        "archive_state": archive_state,
        "model_family": model_family,
    }
    assets = norm_assets(
        call(
            "list_assets",
            kind=kind or None,
            project=project or None,
            archive_state=archive_state or None,
            limit=200,
            cursor=None,
            issues=issues,
            default=None,
        )
    )
    jobs_raw = call("list_archive_jobs", limit=50, issues=issues, default=None)
    jobs = norm_archive_jobs(jobs_raw)
    stats_raw = call("get_stats", window="24h", issues=issues, default=None)
    usage = usage_from_scopes(
        call("archive_usage", issues=issues, default=None),
        as_mapping(jobs_raw).get("usage"),
        stats_raw,
    )

    families: dict[str, list[dict]] = {}
    for asset in assets:
        families.setdefault(asset["model_family"] or "未标注模型族", []).append(asset)

    ctx = base_context(issues, active_nav="models", title="模型归档")
    ctx.update(
        {
            "assets": assets,
            "archive_jobs": jobs,
            "archive_usage": usage,
            "filters": filters,
            "families": families,
            "archived_bytes": _sum_nums(a["size_bytes"] for a in assets if a["archive_state"] == "archived"),
            "pending_jobs": [j for j in jobs if j["state"] in {"queued", "leased", "running", "verifying"}],
        }
    )
    return render("pages/models.html", ctx)


@router.get("/datasets", response_class=HTMLResponse)
def page_datasets(
    request: Request,
    role: str | None = None,
    q: str | None = None,
    tag: str | None = None,
    cursor: str | None = None,
    limit: int = 50,
) -> HTMLResponse:
    issues = PageIssues()
    limit = max(1, min(int(limit or 50), 500))
    filters = {"role": role, "q": q, "tag": tag, "limit": limit}
    payload = call(
        "list_datasets",
        role=role or None,
        q=q or None,
        tag=tag or None,
        limit=limit,
        cursor=cursor or None,
        issues=issues,
        default=None,
    )
    datasets = norm_datasets(payload)
    data = as_mapping(payload)
    next_cursor = data.get("next_cursor")
    grouped: dict[str, list[dict]] = {}
    for ds in datasets:
        grouped.setdefault(ds["role"], []).append(ds)
    ctx = base_context(issues, active_nav="datasets", title="数据集")
    ctx.update(
        {
            "datasets": datasets,
            "next_cursor": next_cursor,
            "filters": filters,
            "grouped": grouped,
        }
    )
    return render("pages/datasets.html", ctx)


@router.get("/datasets/{dataset_id}", response_class=HTMLResponse)
def page_dataset_detail(request: Request, dataset_id: str, file: str | None = None) -> HTMLResponse:
    issues = PageIssues()
    raw = call("get_dataset", dataset_id, issues=issues, default=None)
    dataset = norm_dataset_detail(raw)

    files = []
    files_available = False
    files_reason = None
    if dataset is not None:
        inline = dataset.get("files_inline") or []
        if inline:
            files = [
                {
                    "path": f.get("path") or f.get("relpath") or f.get("name"),
                    "size_bytes": num(f.get("size_bytes")),
                    "mtime_ms": ms_from(f.get("mtime_ms") or f.get("mtime")),
                    "type": f.get("type") or "file",
                }
                for f in (as_mapping(i) for i in inline)
                if f
            ]
            files_available = True
        else:
            listed = call("list_dataset_files", dataset_id, limit=500, issues=None, default=None)
            if listed is not None:
                files = [
                    {
                        "path": f.get("path") or f.get("relpath") or f.get("name"),
                        "size_bytes": num(f.get("size_bytes")),
                        "mtime_ms": ms_from(f.get("mtime_ms") or f.get("mtime")),
                        "type": f.get("type") or "file",
                    }
                    for f in (as_mapping(i) for i in as_list(as_mapping(listed).get("files") or listed))
                    if f
                ]
                files_available = bool(files)
            elif dataset.get("files_available_flag") is not None:
                files_available = bool(dataset.get("files_available_flag"))
            else:
                files_reason = "服务端未提供文件清单接口（store.list_dataset_files 不存在），只展示元信息。"

    meta_preview = {
        "available": dataset is not None,
        "kind": "json",
        "language": "json",
        "text": dataset.get("meta_preview_text") if dataset else "",
        "truncated": False,
        "total_bytes": len((dataset or {}).get("meta_preview_text") or ""),
        "source": "dataset.meta",
        "file": file,
    }
    ctx = base_context(issues, active_nav="datasets", title=(dataset or {}).get("name") or "数据集不存在")
    ctx.update(
        {
            "dataset": dataset,
            "files": files,
            "files_available": files_available,
            "files_reason": files_reason,
            "meta_preview": meta_preview,
            "selected_file": file,
        }
    )
    return render("pages/dataset_detail.html", ctx)


# --------------------------------------------------------------------------- #
# 7. HTMX 片段路由（局部刷新，绝不整页刷新）
# --------------------------------------------------------------------------- #


@router.get("/fragments/run-cards", response_class=HTMLResponse)
def frag_run_cards(request: Request, status: str | None = "running", limit: int = 12) -> HTMLResponse:
    issues = PageIssues()
    limit = max(1, min(int(limit or 12), 100))
    payload = call(
        "list_runs",
        status=status or None,
        sort="started_at",
        order="desc",
        limit=limit,
        issues=issues,
        default=None,
    )
    runs, _c, _t = _norm_runs(payload)
    if status in (None, "", "active"):
        runs = [r for r in runs if r["status"] in {"running", "stale"}]
    return render("fragments/run_cards.html", {"runs": runs, "page_errors": list(issues)})


@router.get("/fragments/runs/{run_id}/metrics")
def frag_run_metrics(
    request: Request,
    run_id: str,
    streams: str = "train,val",
    from_step: int | None = None,
    to_step: int | None = None,
    max_points: int = 2000,
    decimation: str = "minmax",
) -> Response:
    issues = PageIssues()
    stream_list = tuple(s.strip() for s in (streams or "train,val").split(",") if s.strip())
    payload = call(
        "get_run_metrics",
        run_id,
        streams=stream_list,
        metrics=None,
        from_step=from_step,
        to_step=to_step,
        max_points=max(1, min(int(max_points or 2000), 20000)),
        decimation=decimation,
        issues=issues,
        default=None,
    )
    metrics = norm_series(payload)
    ctx = {"run_id": run_id, "metrics": metrics, "page_errors": list(issues)}
    return render_json_template("fragments/run_metrics.html", ctx)


@router.get("/fragments/runs/{run_id}/events", response_class=HTMLResponse)
def frag_run_events(request: Request, run_id: str, kind: str | None = None, limit: int = 200) -> HTMLResponse:
    issues = PageIssues()
    kinds = [k for k in (kind or "").split(",") if k] or None
    events = norm_events(
        call("get_run_events", run_id, kinds=kinds, limit=max(1, min(int(limit or 200), 1000)), issues=issues, default=None)
    )
    return render("fragments/event_list.html", {"events": events, "run_id": run_id, "page_errors": list(issues)})


@router.get("/fragments/runs/{run_id}/assets", response_class=HTMLResponse)
def frag_run_assets(request: Request, run_id: str, kind: str | None = None) -> HTMLResponse:
    issues = PageIssues()
    assets = norm_assets(call("get_run_assets", run_id, kind=kind or None, include_archived=True, issues=issues, default=None))
    return render("fragments/asset_table.html", {"assets": assets, "run_id": run_id, "page_errors": list(issues)})


@router.get("/fragments/runs/{run_id}/incremental")
def frag_run_incremental(
    request: Request,
    run_id: str,
    since_seq: int = 0,
    max_points: int = 2000,
    include: str = "metrics,events,hw,counters",
) -> Response:
    """契约 §5-Q9 的 web-ui 本地等价物。

    前端默认轮询 `/api/v1/runs/{id}/incremental`（契约 §4）；该端点返回 404/405 时
    回退到这里（例如 server-core 的 Q9 尚未就绪）。返回体形状与 Q9 一致。
    """
    issues = PageIssues()
    includes = tuple(i.strip() for i in (include or "").split(",") if i.strip())
    payload = call(
        "get_run_incremental",
        run_id,
        since_seq=max(0, int(since_seq or 0)),
        max_points=max(1, min(int(max_points or 2000), 20000)),
        include=includes or ("metrics", "events", "hw", "counters"),
        issues=issues,
        default=None,
    )
    if payload is None:
        return JSONResponse(
            status_code=503,
            content={
                "error": {
                    "code": "incremental_unavailable",
                    "message": "增量接口暂不可用",
                    "detail": {"issues": list(issues)},
                }
            },
        )
    body = norm_incremental(payload)
    body["page_issues"] = list(issues)
    return JSONResponse(content=body, headers={"Cache-Control": "no-store"})


@router.get("/fragments/hw-matrix", response_class=HTMLResponse)
def frag_hw_matrix(request: Request, node: str | None = None, run_id: str | None = None) -> HTMLResponse:
    issues = PageIssues()
    nodes = norm_nodes(call("list_nodes", issues=issues, default=None))
    selected = node or (nodes[0]["node_id"] if nodes else None)
    hw_latest = norm_hw_latest(
        call("list_nodes_hw_latest", node_ids=[selected] if selected else None, issues=issues, default=None)
    )
    hw_series = {"nodes": [], "gaps": [], "bucket_s": "raw"}
    if run_id:
        hw_series = norm_hw_series(
            call(
                "get_run_hw",
                run_id,
                node_id=selected,
                cards=None,
                metrics=None,
                from_ts_ms=None,
                to_ts_ms=None,
                bucket_s="raw",
                max_points=1200,
                issues=None,
                default=None,
            )
        )
    freshness = metric_freshness(hw_series, nodes_latest=hw_latest)
    ctx = {
        "nodes": nodes,
        "hw_latest": hw_latest,
        "selected_node": selected,
        "freshness": freshness,
        "freshness_map": freshness_map(freshness),
        "tier_notes": HW_TIER_NOTES,
        "page_errors": list(issues),
    }
    return render("fragments/hw_matrix.html", ctx)


@router.get("/fragments/archive/jobs/{job_id}", response_class=HTMLResponse)
def frag_archive_job(request: Request, job_id: str) -> HTMLResponse:
    issues = PageIssues()
    job = None
    raw = call("get_archive_job", job_id, issues=issues, default=None)
    jobs = norm_archive_jobs([raw] if raw is not None else [])
    jobs = [j for j in jobs if j["job_id"]]
    job = jobs[0] if jobs else None
    return render("fragments/archive_job_row.html", {"job": job, "page_errors": list(issues)})


@router.post("/fragments/archive/jobs")
async def post_archive_job(request: Request) -> Response:
    """一键存档的本地回退路径（主路径是服务端 M1 `POST /api/v1/archive/jobs`）。

    前端先打 M1；若 M1 未就绪（404/405）则回退到这里，直接走冻结的
    `store.create_archive_job()`，保证界面在 server-core 完成前后都能用。
    """
    issues = PageIssues()
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"error": {"code": "invalid_json", "message": "请求体不是合法 JSON"}})
    if not isinstance(body, Mapping) or not body.get("asset_id"):
        return JSONResponse(
            status_code=400,
            content={"error": {"code": "invalid_schema", "message": "缺少 asset_id"}},
        )
    job = call(
        "create_archive_job",
        asset_id=body.get("asset_id"),
        target_root=body.get("target_root"),
        method=body.get("method") or "auto",
        verify=body.get("verify") or "manifest",
        delete_source=bool(body.get("delete_source")),
        bwlimit_kbps=body.get("bwlimit_kbps"),
        actor=body.get("actor") or "ui",
        issues=issues,
        default=None,
    )
    if job is None:
        return JSONResponse(
            status_code=503,
            content={"error": {"code": "archive_unavailable", "message": "归档服务暂不可用", "detail": {"issues": list(issues)}}},
        )
    if isinstance(job, Mapping) and job.get("error"):
        err = as_mapping(job.get("error"))
        code = str(err.get("code") or "internal_error")
        status = 409 if code in {"insufficient_space", "conflict_client_run_id"} else 400
        return JSONResponse(status_code=status, content={"error": dict(err)})
    jobs = norm_archive_jobs([job])
    return JSONResponse(status_code=201, content=jobs[0] if jobs else dict(as_mapping(job)))


# --------------------------------------------------------------------------- #
# 8. 静态资源（本地内置；无 CDN、无构建步骤）
# --------------------------------------------------------------------------- #

_STATIC_TYPES = {
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
    ".woff2": "font/woff2",
    ".map": "application/json; charset=utf-8",
}


@router.get("/static/{file_path:path}")
def static_file(file_path: str) -> Response:
    base = STATIC_DIR.resolve()
    target = (base / file_path).resolve()
    if not str(target).startswith(str(base) + os.sep) and target != base:
        return PlainTextResponse("not found", status_code=404)
    if not target.is_file():
        return PlainTextResponse("not found", status_code=404)
    media_type = _STATIC_TYPES.get(target.suffix.lower()) or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
    # vendored 资源内容不变，可长缓存；自有 js/css 短缓存便于迭代。
    # ⚠️ 整个站由 nginx `auth_basic` 保护（F12），因此**必须**用 `private`：
    #    `public` 会让共享缓存/中间代理存下"只有授权用户才能看"的内容。
    max_age = 604800 if "vendor" in target.parts else 300
    return FileResponse(
        target,
        media_type=media_type,
        headers={"Cache-Control": f"private, max-age={max_age}"},
    )


@router.get("/favicon.ico")
def favicon() -> Response:
    target = STATIC_DIR / "favicon.svg"
    if target.is_file():
        return FileResponse(target, media_type="image/svg+xml")
    return Response(status_code=204)
