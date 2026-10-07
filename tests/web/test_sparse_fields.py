"""字段稀疏（真实冒烟 run）不得让页面 500 —— 模板与过滤器的健壮性责任。

**事故背景（真机 E2E）**：首次冒烟的最小 run，`counters` 只有 `{batches_total, records_applied}`，
`/runs` 直接 500：

```
web/templates/partials/run_row.html:37
  title="... {{ run.counters.parse_miss_total | fmt_int }} ..."
→ jinja2.exceptions.UndefinedError: 'dict object' has no attribute 'parse_miss_total'
```

根因：Jinja 对缺失键返回 `Undefined`，而 `num()` 只捕获 `TypeError/ValueError`，
`float(Undefined)` 抛的是 `UndefinedError`（不是 TypeError）⇒ 过滤器把异常抛穿 ⇒ 500。

因此本文件覆盖三件事：
1. **过滤器**对 `None` / `Undefined` / 空串 / 非数字 / 容器 / 任意对象**永不抛异常**，显示 `—`；
2. **7 个页面 + 7 个片段**在"字段稀疏"数据下全部 200；
3. 变体：`counters` 整个缺失、`health` 为 `{}`、`health` 为 `None`、`nodes/config/key_params` 缺失。
"""

from __future__ import annotations

import jinja2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fakes import now_ms

#: 真机冒烟的最小 run：1 个 batch、无 hw、无 finish、counters 只有两个键、health 为 null
MINIMAL_RUN = {
    "run_id": "min-smoke-0001",
    "run_name": "smoke-min",
    "project": "default",
    "status": "running",
    "counters": {"batches_total": 1, "records_applied": 1},
    "health": None,
}

PAGES = [
    "/",
    "/runs",
    "/runs/min-smoke-0001",
    "/hardware",
    "/models",
    "/datasets",
]

FRAGMENTS = [
    "/fragments/run-cards?status=running&limit=12",
    "/fragments/run-cards?limit=12",
    "/fragments/runs/min-smoke-0001/events?limit=50",
    "/fragments/runs/min-smoke-0001/assets",
    "/fragments/runs/min-smoke-0001/metrics",
    "/fragments/runs/min-smoke-0001/incremental?since_seq=0",
    "/fragments/hw-matrix",
    "/fragments/hw-matrix?node=cp0",
    "/fragments/archive/jobs/whatever",
]


def sparse_store() -> dict:
    """最稀疏但仍合法的 store 返回（首次冒烟现场）。"""
    return {
        "list_projects": [],
        "list_runs": {"runs": [MINIMAL_RUN]},
        "get_run": MINIMAL_RUN,
        "get_run_metrics": {},
        "get_run_events": {},
        "get_run_hw_latest": None,
        "get_run_hw": {},
        "get_run_system": None,
        "get_run_config_raw": None,
        "get_run_assets": [],
        "get_run_incremental": {"next_seq": 1},
        "list_nodes": [],
        "list_nodes_hw_latest": {},
        "list_assets": {},
        "list_datasets": {},
        "get_dataset": None,
        "list_archive_jobs": {},
        "get_archive_job": None,
        "get_stats": {},
        "archive_usage": {},
        "create_archive_job": {},
    }


@pytest.fixture()
def sparse_client(seeded):
    import app.pages as pages

    seeded(**sparse_store())
    app = FastAPI()
    app.include_router(pages.router)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client
    pages._ENV = None


# --------------------------------------------------------------------------- #
# 1. 过滤器：永不抛异常
# --------------------------------------------------------------------------- #

NASTY = [
    None,
    jinja2.Undefined(name="missing"),
    "",
    "   ",
    "abc",
    [],
    {},
    [1, 2, 3],
    {"a": 1},
    object(),
    True,
    float("nan"),
    float("inf"),
]

FILTERS = [
    "fmt_bytes",
    "fmt_num",
    "fmt_int",
    "fmt_pct",
    "fmt_temp",
    "fmt_duration",
    "fmt_duration_ms",
    "fmt_ago",
    "fmt_ts_utc",
    "ts_tag",
    "dash",
    "mid_path",
    "short_hash",
    "status_label",
    "status_class",
    "archive_label",
    "severity_class",
    "event_label",
]


@pytest.mark.parametrize("filter_name", FILTERS)
def test_filters_never_raise_on_garbage(pages_module, filter_name):
    filter_fn = pages_module.templates().filters[filter_name]
    for value in NASTY:
        try:
            result = filter_fn(value)
        except Exception as exc:  # noqa: BLE001 - 这里就是要断言"不抛"
            pytest.fail(f"{filter_name}({value!r}) 抛出 {type(exc).__name__}: {exc}")
        assert result is not None, f"{filter_name}({value!r}) 返回 None"


def test_undefined_renders_as_dash(pages_module):
    undefined = jinja2.Undefined(name="missing_field")
    assert pages_module.fmt_int(undefined) == "—"
    assert pages_module.fmt_num(undefined) == "—"
    assert pages_module.fmt_bytes(undefined) == "—"
    assert pages_module.fmt_pct(undefined) == "—"
    assert pages_module.fmt_temp(undefined) == "—"
    assert pages_module.fmt_duration(undefined) == "—"
    assert pages_module.fmt_ago(undefined) == "—"
    assert pages_module.dash(undefined) == "—"


def test_none_renders_as_dash(pages_module):
    for name in ("fmt_int", "fmt_num", "fmt_bytes", "fmt_pct", "fmt_temp", "fmt_duration", "fmt_duration_ms", "fmt_ago"):
        assert getattr(pages_module, name)(None) == "—", name
    assert pages_module.dash(None) == "—"


# --------------------------------------------------------------------------- #
# 2. 最小 run：所有页面与片段都必须 200（回归主用例）
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("path", PAGES + ["/datasets/does-not-exist"])
def test_pages_render_with_minimal_run(sparse_client, path):
    response = sparse_client.get(path)
    assert response.status_code == 200, f"{path} 在最小 run 下返回 {response.status_code}"


@pytest.mark.parametrize("path", FRAGMENTS)
def test_fragments_render_with_minimal_run(sparse_client, path):
    response = sparse_client.get(path)
    assert response.status_code in (200, 503), f"{path} 返回 {response.status_code}"


def test_runs_page_regression_shows_dash_not_500(sparse_client):
    """事故复现点：`/runs` 必须 200，且稀疏列显示 `—`。"""
    response = sparse_client.get("/runs")
    assert response.status_code == 200
    html = response.text
    assert "smoke-min" in html
    assert "UndefinedError" not in html and "Traceback" not in html
    assert "—" in html, "稀疏字段应显示 —"


def test_runs_page_sparse_columns_are_dashes_not_zero(sparse_client):
    """关键列（loss / val / 进度 / 拓扑 / 利用率 / 产物）在无数据时都显示 `—`。"""
    html = sparse_client.get("/runs").text
    row = html.split("smoke-min", 1)[1].split("</tr>", 1)[0]
    assert "未启用验证" not in row, "val_interval 未知时不能断言『未启用验证』——应为 —"
    assert "0.0%" not in row and ">0<" not in row
    assert row.count("—") >= 5, f"稀疏列显示 — 的数量不足：{row}"


# --------------------------------------------------------------------------- #
# 3. 变体：counters / health / nodes / config 各种缺失
# --------------------------------------------------------------------------- #


def _client(seeded, **overrides):
    import app.pages as pages

    data = sparse_store()
    data.update(overrides)
    seeded(**data)
    app = FastAPI()
    app.include_router(pages.router)
    client = TestClient(app, raise_server_exceptions=False)
    return client, pages


@pytest.mark.parametrize(
    "run_override",
    [
        pytest.param({}, id="minimal"),
        pytest.param({"counters": {}}, id="counters-empty"),
        pytest.param({"counters": None}, id="counters-null"),
        pytest.param({"health": {}}, id="health-empty-dict"),
        pytest.param({"health": None}, id="health-null"),
        pytest.param({"counters": {"parse_miss_total": None}}, id="counter-null-value"),
        pytest.param({"counters": {"parse_miss_total": "abc"}}, id="counter-non-numeric"),
        pytest.param({"nodes": None, "config": None}, id="nodes-config-null"),
        pytest.param({"nodes": [{}]}, id="node-empty-dict"),
        pytest.param({"config": {"key_params": None}}, id="key-params-null"),
        pytest.param({"latest_hw": {"nodes": {"cp0": {}}}}, id="hw-empty-node"),
        pytest.param({"asset_summary": None}, id="asset-summary-null"),
        pytest.param({"progress": None, "expected": None}, id="progress-expected-null"),
        pytest.param({"status": None, "run_name": None}, id="status-name-null"),
    ],
)
def test_sparse_run_variants_render_all_pages(seeded, run_override):
    run = dict(MINIMAL_RUN)
    run.update(run_override)
    run.pop("run_id_keep", None)
    client, pages = _client(seeded, list_runs={"runs": [run]}, get_run=run)
    try:
        for path in PAGES:
            response = client.get(path)
            assert response.status_code == 200, f"{run_override} ⇒ {path} 返回 {response.status_code}"
    finally:
        pages._ENV = None


@pytest.mark.parametrize(
    "store_override",
    [
        pytest.param({"list_projects": None, "list_runs": None}, id="lists-null"),
        pytest.param({"list_runs": {"runs": [None, 1, "x", {}]}}, id="runs-garbage"),
        pytest.param({"get_run": {"run_id": "x"}}, id="run-only-id"),
        pytest.param({"list_nodes": [None, {}, {"node_id": "cp0"}]}, id="nodes-garbage"),
        pytest.param({"list_assets": {"assets": [None, {}, {"asset_id": "a"}]}}, id="assets-garbage"),
        pytest.param({"list_datasets": {"datasets": [None, {}, {"dataset_id": "d"}]}}, id="datasets-garbage"),
        pytest.param({"list_archive_jobs": {"jobs": [None, {}, {"job_id": "j"}]}}, id="jobs-garbage"),
        pytest.param({"get_stats": {"share": None, "usage": "x"}}, id="stats-garbage"),
        pytest.param({"archive_usage": {"quota_bytes": 0, "archived_bytes": None}}, id="usage-zero-quota"),
    ],
)
def test_garbage_store_values_render_all_pages(seeded, store_override):
    client, pages = _client(seeded, **store_override)
    try:
        for path in PAGES:
            response = client.get(path)
            assert response.status_code == 200, f"{store_override} ⇒ {path} 返回 {response.status_code}"
    finally:
        pages._ENV = None


def test_health_is_unknown_when_counters_have_no_health_keys(seeded):
    """`counters` 只有 batches_total/records_applied ⇒ 采集健康应为"未知"，不能谎报"采集正常"。"""
    client, pages = _client(seeded)
    try:
        html = client.get("/runs").text
        assert "无采集计数" in html or "未知" in html
        assert "采集正常" not in html
    finally:
        pages._ENV = None


def test_health_null_degrades_whole_block(seeded):
    """`health` 为 None 时整块降级（不取属性、不抛异常）。"""
    run = dict(MINIMAL_RUN, health=None)
    client, pages = _client(seeded, list_runs={"runs": [run]}, get_run=run)
    try:
        for path in ("/runs", "/runs/min-smoke-0001", "/"):
            response = client.get(path)
            assert response.status_code == 200
            assert "hl-unknown" in response.text or "—" in response.text
    finally:
        pages._ENV = None


# --------------------------------------------------------------------------- #
# 4. 静态扫查：模板里"直接取属性 + 过滤器/迭代"的同类风险点
# --------------------------------------------------------------------------- #

#: 只对**原始透传结构**（未经视图模型归一化）做属性直取才有风险
RAW_PASSTHROUGH = ("run.counters.", "run.raw.", "asset.raw.", "dataset.raw.", "node.raw.", "job.raw.")


def test_templates_do_not_attribute_access_raw_passthrough(pages_module):
    """模板不得对原始透传 dict 做 `.key` 直取（缺失即 Undefined；`.items()` 更会直接抛）。"""
    offenders = []
    for path in pages_module.TEMPLATES_DIR.rglob("*.html"):
        for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            for pattern in RAW_PASSTHROUGH:
                if pattern in line:
                    offenders.append(f"{path.relative_to(pages_module.TEMPLATES_DIR)}:{line_no}: {line.strip()[:100]}")
    assert not offenders, "模板对原始 dict 做属性直取（应改用 .get()）：\n" + "\n".join(offenders)


def test_templates_do_not_iterate_raw_mappings(pages_module):
    """`x.items()` / `x.values()` 在 x 缺失时抛 UndefinedError —— 只允许对视图模型已保证的 dict 使用。"""
    allowed = {
        "run.key_params.items()",
        "run.launcher.env_redacted.items()",
        "families.items()",
        "grouped.items()",
        "STATUS_LABELS.items()",
        "ARCHIVE_STATE_LABELS.items()",
        "freshness_map.get",
    }
    offenders = []
    for path in pages_module.TEMPLATES_DIR.rglob("*.html"):
        text = path.read_text(encoding="utf-8")
        for token in (".items()", ".values()", ".keys()"):
            start = 0
            while True:
                idx = text.find(token, start)
                if idx < 0:
                    break
                start = idx + 1
                head = text[max(0, idx - 60): idx + len(token)]
                if not any(a in head for a in allowed):
                    line_no = text[:idx].count("\n") + 1
                    offenders.append(f"{path.relative_to(pages_module.TEMPLATES_DIR)}:{line_no}: …{head[-60:]}")
    assert not offenders, "模板中可能对缺失 mapping 迭代：\n" + "\n".join(offenders)


def test_every_filter_consumed_field_is_present_in_view_model(pages_module):
    """页面上下文里的关键 dict 必须**显式包含**模板用到的键（防止再次出现 Undefined 事故）。"""
    from fakes import make_hw_latest, make_metrics, make_run

    run = pages_module.norm_run(make_run())
    assert run is not None
    # 模板在 run_row.html 里用到的键必须存在（值可为 None，但键必须在）
    for key in (
        "run_id", "run_name", "project", "status", "status_class", "started_at_unix_ms",
        "duration_s", "last_step", "total_steps", "progress_pct", "loss", "val_loss",
        "val_enabled", "nodes_label", "avg_util_pct", "asset_count", "asset_total_bytes",
        "health", "counters",
    ):
        assert key in run, f"run 视图模型缺少模板要用的键 {key}"
    # counters 必须是包含全部健康计数的 dict（缺失键 ⇒ Undefined ⇒ 事故）
    for key in (
        "records_sent_total", "records_dropped_total", "batches_replayed_total",
        "parse_miss_total", "npu_sample_fail_total", "http_fail_total", "last_http_ok_unix_ms",
    ):
        assert key in run["counters"], f"counters 视图模型缺少 {key}"
    assert isinstance(run["health"], dict)

    metrics = pages_module.norm_series(make_metrics())
    assert "streams" in metrics and "val_available" in metrics
    hw = pages_module.norm_hw_latest(make_hw_latest(8))
    assert hw["nodes"] and "cards" in hw["nodes"][0]


def test_minimal_run_view_model_has_all_keys(pages_module):
    run = pages_module.norm_run(MINIMAL_RUN)
    assert run is not None
    assert isinstance(run["counters"], dict)
    assert set(run["counters"]) >= {"parse_miss_total", "http_fail_total", "last_http_ok_unix_ms"}
    assert run["health"]["level"] in {"unknown", "green", "yellow", "red"}
    assert run["val_enabled"] is None  # 没有 config ⇒ 未知，不能断言"未启用"


# --------------------------------------------------------------------------- #
# 5. 宽容 Undefined（纵深防御）：任何缺失键都不得把页面打成 500
# --------------------------------------------------------------------------- #

UNDEFINED_IDIOMS = [
    ("{{ missing }}", "—"),
    ("{{ missing.a.b.c }}", "—"),
    ("{{ missing|fmt_int }}", "—"),
    ("{{ missing|fmt_num }}", "—"),
    ("{{ missing|fmt_bytes }}", "—"),
    ("{{ missing|tojson }}", "null"),
    ("{{ missing|default('无', true) }}", "无"),
    ("{% for x in missing %}{{ x }}{% endfor %}", ""),
    ("{% for k, v in missing.items() %}{{ k }}{% endfor %}", ""),
    ("{{ missing|length }}", "0"),
    ("{% if missing %}yes{% else %}no{% endif %}", "no"),
    ("{{ missing.sum() }}", "—"),
]


@pytest.mark.parametrize("template,expected", UNDEFINED_IDIOMS)
def test_missing_key_idioms_never_raise(pages_module, template, expected):
    """缺失键的常见写法（属性链 / 迭代 / 过滤 / tojson / 索引）都不得抛异常。"""
    env = pages_module.templates()
    out = env.from_string(template).render()
    assert expected in out, f"{template} ⇒ {out!r}（期望包含 {expected!r}）"


def test_engine_uses_forgiving_undefined(pages_module):
    env = pages_module.templates()
    assert env.undefined is pages_module.DisplayUndefined
    assert issubclass(pages_module.DisplayUndefined, jinja2.ChainableUndefined)


@pytest.mark.parametrize(
    "template_name",
    [
        "layout/base.html",
        "pages/overview.html",
        "pages/runs.html",
        "pages/run_detail.html",
        "pages/hardware.html",
        "pages/models.html",
        "pages/datasets.html",
        "pages/dataset_detail.html",
        "fragments/run_cards.html",
        "fragments/run_metrics.html",
        "fragments/hw_matrix.html",
        "fragments/event_list.html",
        "fragments/asset_table.html",
        "fragments/archive_job_row.html",
        "partials/errors.html",
        "partials/empty.html",
        "partials/health_badge.html",
        "partials/run_row.html",
        "partials/usage_bar.html",
    ],
)
def test_every_template_renders_with_empty_context(pages_module, template_name):
    """**空上下文**下每个模板都要能渲染（partial 必须可独立渲染，Lead 要求 ③）。"""
    env = pages_module.templates()
    try:
        body = env.get_template(template_name).render()
    except Exception as exc:  # noqa: BLE001
        pytest.fail(f"{template_name} 在空上下文下抛 {type(exc).__name__}: {exc}")
    assert isinstance(body, str)


def test_run_row_partial_matches_the_incident_fixture(pages_module):
    """事故现场（真实冒烟 run）直接渲染 partial：必须成功且显示 `—`。"""
    env = pages_module.templates()
    run = pages_module.norm_run(MINIMAL_RUN)
    body = env.get_template("partials/run_row.html").render(run=run)
    assert "smoke-min" in body
    assert "UndefinedError" not in body
    assert "—" in body
    assert "未启用验证" not in body, "val_interval 未知时不得断言『未启用验证』"
