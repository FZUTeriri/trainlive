"""边界与降级：空态、null 显示 `—`、变长卡数、val_interval、缺口。

这些用例对应四条"做错就是 bug"的实机纪律：
1. val loss 不存在 ⇒ 明确说"未启用验证（val_interval=0）"，**不画 0、不画空线**；
2. 卡数变长（QWEN6 = 4 卡），**不得硬编码 8**；
3. 采不到的字段是 `null` ⇒ 显示 `—`，**不得显示 0**；
4. 有缺口就标出来，**不假装曲线连续**。
"""

from __future__ import annotations

import json

from fakes import make_cards, make_hw_latest, make_hw_series, make_metrics, make_node, make_run


def _embedded_json(html: str, element_id: str):
    marker = f'id="{element_id}"'
    index = html.index(marker)
    start = html.index(">", index) + 1
    end = html.index("</script>", start)
    return json.loads(html[start:end])


# --------------------------------------------------------------------------- #
# 空态
# --------------------------------------------------------------------------- #


def test_pages_render_when_store_is_empty(empty_client):
    """store 什么都没实现（= 首次部署 / 服务端未就绪）：页面仍然 200 且有引导。"""
    for path in ("/", "/runs", "/models", "/datasets"):
        response = empty_client.get(path)
        assert response.status_code == 200, path
        assert "取数失败" in response.text, f"{path} 应显式提示取数失败而不是静默空白"


def test_overview_empty_state_guides_next_step(empty_client):
    html = empty_client.get("/").text
    assert "当前没有正在运行的训练" in html
    assert "trainlive sidecar" in html  # 给出下一步命令
    assert "复制命令" in html


def test_hw_matrix_empty_state_explains_why(empty_client):
    """硬件矩阵的空态提示。原 `/hardware` 整页已移除（2026-10-16），改测卡矩阵片段。"""
    html = empty_client.get("/fragments/hw-matrix").text
    assert "暂无硬件采样数据" in html


def test_models_and_datasets_empty_states(empty_client):
    models = empty_client.get("/models").text
    assert "还没有可归档的产物" in models
    datasets = empty_client.get("/datasets").text
    assert "还没有登记数据集" in datasets
    assert "tlive-dataset-add" in datasets


def test_store_failure_is_reported_not_hidden(client, fake_store):
    fake_store.raises("list_runs", RuntimeError("db is down"))
    html = client.get("/runs").text
    assert "取数失败" in html
    assert "db is down" in html
    assert "没有匹配的 run" in html  # 视图退化为空态，但没有 500


# --------------------------------------------------------------------------- #
# null ⇒ `—`，绝不显示 0
# --------------------------------------------------------------------------- #


def test_null_card_fields_show_dash_not_zero(client, fake_store):
    fake_store.returns("list_nodes_hw_latest", make_hw_latest(8, null_fields=True))
    fake_store.returns("get_run_hw_latest", make_hw_latest(8, null_fields=True))
    html = client.get("/fragments/hw-matrix").text
    assert "功耗 —" in html, "null 功耗必须显示 —"
    assert "功耗 0W" not in html and "功耗 0.0W" not in html
    assert "AICore —" in html or "AICore 88%" in html


def test_all_null_card_shows_dashes_and_none_style(client, fake_store):
    blank = [
        {
            "card_id": index,
            "npu_id": index,
            "health": None,
            "util_pct": None,
            "aicore_pct": None,
            "aivector_pct": None,
            "hbm_bw_pct": None,
            "ctrlcpu_pct": None,
            "hbm_used_mb": None,
            "hbm_total_mb": None,
            "hbm_used_pct": None,
            "temp_celsius": None,
            "power_watts": None,
            "freq_mhz": None,
        }
        for index in range(4)
    ]
    payload = {"cp0": {"node_id": "cp0", "age_s": None, "interval_s": None, "partial": True, "cards": blank, "host": {}}}
    fake_store.returns("list_nodes_hw_latest", payload)
    html = client.get("/fragments/hw-matrix").text
    assert "cc-none" in html
    assert "卡 0" in html
    # 所有读数都是 —，且没有假装成 0
    assert ">—<" in html or "—%" in html
    assert "0.0W" not in html


def test_null_usage_shows_dash_not_zero(client, fake_store):
    fake_store.returns("get_stats", {"window": "24h"})  # 没有容量字段
    html = client.get("/models").text
    assert "服务端未提供容量数据" in html
    assert "0.00 B" not in html


def test_null_loss_shows_dash(client, fake_store):
    fake_store.returns("get_run_metrics", {"streams": {}})
    html = client.get("/runs/01J8ZQ7K3M9WQ2V0").text
    assert "还没有指标数据" in html


# --------------------------------------------------------------------------- #
# 变长卡数（F2）
# --------------------------------------------------------------------------- #


def test_four_card_node_renders_exactly_four_cells(client, fake_store):
    fake_store.returns("list_nodes_hw_latest", make_hw_latest(4))
    fake_store.returns("get_run_hw_latest", make_hw_latest(4))
    fake_store.returns("get_run", make_run(nodes=[{"node_id": "qwen6", "world_size": 4, "role": "trainer"}]))
    fake_store.returns("list_nodes", [make_node("qwen6", card_count=4)])
    fake_store.returns("get_run_hw", make_hw_series(card_count=4))
    fake_store.returns("get_run_system", {"latest": {"node_id": "qwen6", "accelerator": {"model": "Ascend 910B4", "count": 4}, "host": {}, "software": {}}})

    hardware = client.get("/fragments/hw-matrix").text
    assert hardware.count("data-card-id=") == 4
    assert 'data-card-count="4"' in hardware
    assert 'data-card-count="8"' not in hardware
    assert "4 卡" in hardware

    detail = client.get("/runs/01J8ZQ7K3M9WQ2V0").text
    assert detail.count("data-card-id=") == 4
    assert "1 节点 × 4 卡" in detail


def test_eight_card_node_renders_exactly_eight_cells(client):
    html = client.get("/fragments/hw-matrix").text
    assert html.count("data-card-id=") == 8
    assert 'data-card-count="8"' in html
    assert "1 节点 × 8 卡" in client.get("/runs/01J8ZQ7K3M9WQ2V0").text


def test_two_nodes_one_eight_one_four(client, fake_store):
    """多机混合卡数：矩阵与列表都要各按实际卡数渲染。"""
    fake_store.returns("list_nodes", [make_node("cp0", card_count=8), make_node("qwen6", card_count=4)])
    fake_store.returns(
        "list_nodes_hw_latest",
        {
            "cp0": make_hw_latest(8)["cp0"],
            "qwen6": {**make_hw_latest(4)["cp0"], "node_id": "qwen6"},
        },
    )
    html = client.get("/fragments/hw-matrix").text
    assert html.count("data-card-id=") == 12
    assert 'data-card-count="8"' in html and 'data-card-count="4"' in html


def test_no_hardcoded_eight_cards_in_templates(pages_module):
    """结构性断言：模板里不得出现写死 8 卡的写法（卡数必须来自数据）。"""
    templates_dir = pages_module.TEMPLATES_DIR
    offenders = []
    for path in templates_dir.rglob("*.html"):
        text = path.read_text(encoding="utf-8")
        for pattern in ("range(8)", "range(0, 8)", "range(1, 9)", "card_count = 8", "== 8 卡", "8 张卡"):
            if pattern in text:
                offenders.append(f"{path.name}: {pattern}")
    assert not offenders, f"疑似硬编码 8 卡：{offenders}"


# --------------------------------------------------------------------------- #
# val loss（F14 / F7）
# --------------------------------------------------------------------------- #


def test_val_disabled_by_config_shows_reason(client):
    """val_interval=0 ⇒ 必须显示"未启用验证（val_interval=0）"，且不产生 val 曲线。"""
    html = client.get("/runs/01J8ZQ7K3M9WQ2V0").text
    assert "未启用验证（val_interval=0）" in html
    assert 'data-tl-val-kind="disabled"' in html
    assert "不会画 0 或空线" in html or "不画 0" in html

    payload = _embedded_json(html, "tl-metrics-init")
    streams = payload["metrics"]["streams"] if "metrics" in payload else payload["streams"]
    assert "val" not in streams, "val 缺失时不得创建 val 系列（否则就画了空线）"
    assert payload["metrics"]["val_available"] is False if "metrics" in payload else payload["val_available"] is False


def test_val_enabled_with_data_renders_series(client, fake_store):
    fake_store.returns("get_run", make_run(val_interval=30))
    fake_store.returns("get_run_metrics", make_metrics(with_val=True))
    html = client.get("/runs/01J8ZQ7K3M9WQ2V0").text
    assert "data-tl-val-missing" not in html
    assert "未启用验证" not in html
    assert "0.0248" in html  # val/loss 值出现在 KPI
    payload = _embedded_json(html, "tl-metrics-init")
    metrics = payload["metrics"] if "metrics" in payload else payload
    assert metrics["val_available"] is True
    assert metrics["streams"]["val"][0]["metric"] == "val/loss"


def test_val_enabled_but_no_points_yet(client, fake_store):
    fake_store.returns("get_run", make_run(val_interval=500))
    html = client.get("/runs/01J8ZQ7K3M9WQ2V0").text
    assert "验证已启用（val_interval=500），尚无验证点" in html
    assert 'data-tl-val-kind="enabled_no_data"' in html


def test_val_interval_unknown_does_not_guess(client, fake_store):
    run = make_run()
    del run["config"]["key_params"]["val_interval"]
    fake_store.returns("get_run", run)
    html = client.get("/runs/01J8ZQ7K3M9WQ2V0").text
    assert 'data-tl-val-kind="unknown"' in html
    assert "无验证数据" in html


# --------------------------------------------------------------------------- #
# 缺口
# --------------------------------------------------------------------------- #


def test_gaps_are_marked_on_run_detail(client, fake_store):
    fake_store.returns("get_run_hw", make_hw_series(card_count=8, with_gap=True))
    html = client.get("/runs/01J8ZQ7K3M9WQ2V0").text
    assert "硬件采样存在 1 处缺口" in html
    assert "缺 12 点" in html
    assert "不做插值" in html
    hw = _embedded_json(html, "tl-hw-init")
    assert len(hw["gaps"]) == 1
    assert hw["gaps"][0]["missing_samples"] == 12


def test_no_gaps_means_no_warning(client, fake_store):
    fake_store.returns("get_run_hw", make_hw_series(card_count=8, with_gap=False))
    html = client.get("/runs/01J8ZQ7K3M9WQ2V0").text
    assert "处缺口" not in html


def test_null_point_kept_as_gap_in_series(client, fake_store):
    """Q3 里的 null 点必须原样传到前端（ECharts connectNulls:false 才会断线）。"""
    fake_store.returns("get_run_metrics", make_metrics(with_gap=True))
    html = client.get("/runs/01J8ZQ7K3M9WQ2V0").text
    payload = _embedded_json(html, "tl-metrics-init")
    metrics = payload["metrics"] if "metrics" in payload else payload
    points = metrics["streams"]["train"][0]["points"]
    assert points[2][1] is None
    assert points[2][0] == 3  # step 保留，前端在 step=3 处断线


def test_counters_health_badge_uses_real_numbers(client, fake_store):
    run = make_run()
    run["counters"]["records_dropped_total"] = 40
    run["expected_missing"] = {"metrics": 200}
    fake_store.returns("get_run", run)
    html = client.get("/runs/01J8ZQ7K3M9WQ2V0").text
    # 丢点/缺口合计 240，占比 ≥1% ⇒ 红
    assert "采集异常" in html
    assert "缺口 200 点" in html


def test_hw_latest_partial_shows_badge(client, fake_store):
    fake_store.returns("get_run_hw_latest", make_hw_latest(8, partial=True))
    html = client.get("/runs/01J8ZQ7K3M9WQ2V0").text
    assert "部分采样" in html


def test_metric_freshness_uses_series_timestamps(client, fake_store):
    """指标族新鲜度必须来自时序点的 ts（Q5 的 x 轴就是 ts_ms），不是"最新样本的年龄"。"""
    from fakes import now_ms  # noqa: PLC0415  (测试辅助)

    just_now = now_ms() - 30_000          # 30 s 前 ⇒ T1/T2 都算新鲜
    long_ago = now_ms() - 7200_000        # 2 h 前 ⇒ T3 长尾字段也过期
    fake_store.returns(
        "get_run_hw",
        {
            "nodes": {
                "cp0": {
                    "interval_s": 5.0,
                    "series": [
                        {"card": 0, "metric": "util_pct", "points": [[just_now, 93]]},
                        {"card": 1, "metric": "util_pct", "points": [[just_now, 91]]},
                        {"card": 0, "metric": "ctrlcpu_pct", "points": [[long_ago, 7]]},
                    ],
                    "aggregate": [],
                    "gaps": [],
                }
            },
            "gaps": [],
        },
    )
    # 卡矩阵片段需要在 query 里带 run_id 才会去取时序点（Q5），新鲜度正是从时序点 ts 算的
    html = client.get("/fragments/hw-matrix?run_id=01J8ZQ7K3M9WQ2V0").text
    assert "30 秒前" in html, "利用率的新鲜度应来自时序点（30 秒前）"
    assert "fresh-stale" in html, "2 h 未更新的 T3 字段应标记为过期"
    assert "2 小时前" in html, "长龄应显示成人话（不被格式化成 7,200.0 s）"
    # 不同指标族的新鲜度可以不同 —— 这正是要展示的信息
    assert "T2" in html and "真实利用率" in html and "CtrlCPU" in html


def test_fmt_ago_is_human_readable(pages_module):
    """`fmt_ago` 把秒数变成人话（避免 5,498.1 s 前 这种读不懂的显示）。"""
    ago = pages_module.fmt_ago
    assert ago(None) == "—"
    assert ago(0) == "0 秒前"
    assert ago(12.4) == "12 秒前"
    assert ago(90) == "1.5 分钟前"
    assert ago(5498.1) == "1.5 小时前"
    assert ago(172800) == "2 天前"


def test_integer_counters_not_shown_as_floats(client):
    """计数值不能显示成 137.0000（事件 payload / 系统快照都会遇到）。"""
    html = client.get("/runs/01J8ZQ7K3M9WQ2V0").text
    assert "137.0000" not in html
    assert "3.0000" not in html
