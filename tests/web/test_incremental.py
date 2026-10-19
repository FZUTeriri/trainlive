"""增量刷新：服务端端点形状 + 前端"只追加新点"的 Node 证据。

对应验收标准第 ④ 条：**图表增量刷新有可验证证据（轮询两次后只追加新点）**。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
WEB_DIR = TESTS_DIR.parents[1] / "web"
NODE = shutil.which("node")


# --------------------------------------------------------------------------- #
# 服务端：/fragments/runs/{id}/incremental 返回契约 §5-Q9 形状（Q9 的 web-ui 等价物）
# --------------------------------------------------------------------------- #


def test_incremental_endpoint_returns_q9_shape(client):
    response = client.get("/fragments/runs/01J8ZQ7K3M9WQ2V0/incremental", params={"since_seq": 0})
    assert response.status_code == 200
    assert "application/json" in response.headers["content-type"]
    body = response.json()
    for key in ("next_seq", "server_ts_unix_ms", "run", "metrics", "events", "hw_latest", "assets"):
        assert key in body, f"缺少 Q9 字段 {key}"
    assert body["next_seq"] == 412
    assert body["run"]["last_step"] == 138
    assert [m["metric"] for m in body["metrics"]] == ["train/loss", "train/lr"]
    # 逐卡数据必须是数组（卡数变长）
    assert len(body["hw_latest"]["nodes"][0]["cards"]) == 8


def test_run_detail_passes_api_root_not_full_incremental_url(client):
    """回归：模板必须给前端传 **API 根路径**，由 `incrementalUrl()` 去拼增量端点。

    历史 bug（2026-10-19 浏览器实测发现）：模板写成完整 URL
    `{{ api_base }}/runs/{id}/incremental`，前端 helper 又拼一次
    ⇒ `/api/v1/runs/{id}/incremental/runs/{id}/incremental` ⇒ **404**，
    曲线只在首屏有数据、之后**静默停止刷新**（前端不弹任何错，最难发现的一类）。
    """
    run_id = "01J8ZQ7K3M9WQ2V0"
    html = client.get(f"/runs/{run_id}").text
    found = dict(re.findall(r'data-incremental-(url|fallback)="([^"]*)"', html))
    assert set(found) == {"url", "fallback"}, f"模板缺少增量属性：{found}"

    for name, base in found.items():
        assert "/incremental" not in base, (
            f"data-incremental-{name} 是完整 URL（{base}）：前端会再拼一次路径，必然 404"
        )

    # ① 主通道：`/api/v1` 前缀由 main.py 挂载；测试里的 client 只挂了页面路由，
    #    故这里对**路由表**断言 —— 等价于证明 /api/v1/runs/{id}/incremental 真的存在。
    from app.api import query as api_query  # noqa: PLC0415

    assert "/runs/{run_id}/incremental" in {r.path for r in api_query.router.routes}

    # ② 备通道：真发一次 GET，证明拼出来的 URL 能取到数据（端到端，不是字符串比对）。
    composed = found["fallback"].rstrip("/") + f"/runs/{run_id}/incremental"
    response = client.get(composed, params={"since_seq": 0})
    assert response.status_code == 200, f"{composed} 不可用（{response.status_code}）"
    assert response.json()["next_seq"] == 412


def test_incremental_endpoint_passes_since_seq(client, fake_store):
    seen = {}

    def spy(run_id, *, since_seq=0, max_points=2000, include=("metrics", "events", "hw", "counters")):
        seen["since_seq"] = since_seq
        seen["max_points"] = max_points
        seen["include"] = tuple(include)
        return {"next_seq": since_seq + 1, "metrics": [], "events": [], "assets": []}

    fake_store.func("get_run_incremental", spy)
    response = client.get(
        "/fragments/runs/01J8ZQ7K3M9WQ2V0/incremental",
        params={"since_seq": 411, "max_points": 500, "include": "metrics,counters"},
    )
    assert response.status_code == 200
    assert seen == {"since_seq": 411, "max_points": 500, "include": ("metrics", "counters")}
    assert response.json()["next_seq"] == 412


def test_incremental_unavailable_returns_503(empty_client):
    response = empty_client.get("/fragments/runs/x/incremental")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "incremental_unavailable"


def test_incremental_accepts_flat_and_nested_metric_shapes(client, fake_store):
    """兼容三种 metrics 形状：Q9 扁平记录 / Q3 嵌套 streams / 带 points 的 series。"""
    fake_store.returns(
        "get_run_incremental",
        {
            "next_seq": 9,
            "metrics": [
                {"stream": "train", "metric": "train/loss", "step": 10, "value": 0.5, "ts_ms": 1791387061000},
                {"metric": "train/lr", "points": [[10, 9.9e-6, 1791387061000]]},
                {"streams": {"val": [{"metric": "val/loss", "points": [[30, 0.02, 1791387161000]]}]}},
            ],
            "events": [],
        },
    )
    body = client.get("/fragments/runs/01J8ZQ7K3M9WQ2V0/incremental").json()
    got = {(m["stream"], m["metric"]) for m in body["metrics"]}
    assert got == {("train", "train/loss"), ("train", "train/lr"), ("val", "val/loss")}


# --------------------------------------------------------------------------- #
# 前端：Node 下跑真实 JS，证明"只追加"
# --------------------------------------------------------------------------- #


def _run_node(script: str, *args: str) -> subprocess.CompletedProcess:
    if NODE is None:
        pytest.skip("node 不可用，跳过前端 JS 单测")
    return subprocess.run(
        [NODE, str(TESTS_DIR / script), *args],
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_metric_store_appends_only_new_points():
    proc = _run_node("js_metric_store_test.js", str(WEB_DIR / "static" / "js" / "metric_store.js"))
    assert proc.returncode == 0, f"Node 断言失败：\nstdout={proc.stdout}\nstderr={proc.stderr}"
    body = json.loads(proc.stdout)
    assert body["ok"] is True, body["failures"]
    evidence = body["evidence"]
    assert evidence["poll1_added"] == 4
    assert evidence["poll2_added"] == 2, "第二次轮询只应追加 2 个新点"
    assert evidence["replay_added"] == 0, "重放同一批不得产生重复点"
    assert evidence["train_loss_points"] == 4
    assert evidence["prefix_unchanged"] is True, "已渲染的点不得被重建"
    assert evidence["cursor_after"] == 101, "since_seq 游标必须前进"


def test_charts_update_in_place_without_reinit():
    proc = _run_node("js_charts_test.js", str(WEB_DIR / "static" / "js" / "charts.js"))
    assert proc.returncode == 0, f"Node 断言失败：\nstdout={proc.stdout}\nstderr={proc.stderr}"
    body = json.loads(proc.stdout)
    assert body["ok"] is True, body["failures"]
    evidence = body["evidence"]
    assert evidence["init_calls"] == 1, "整条生命周期只能 init 一次（否则就是重画闪烁）"
    assert evidence["append_notMerge"] is False, "增量必须走 setOption 合并更新"
    assert evidence["connectNulls"] is False, "缺口必须断线"
    assert evidence["null_point_preserved"] is True
    assert evidence["points_after_two_polls"] == 5
    # 派生序列（EMA）：同一 metric 出两条线，且增量结果 == 整段重算
    assert evidence["ema_series_ids"] == ["train/loss", "train/loss#ema0.25"], \
        "同一 metric 的原始值与平均值必须占用两个不同的 series id"
    assert evidence["ema_values"] == [1.0, 1.25, 1.9375], "EMA 口径应为 a*x+(1-a)*prev"
    assert evidence["ema_incremental_matches_recompute"] is True, \
        "增量 append 后的 EMA 必须与整段重算逐点一致（否则曲线会随轮询漂移）"
    assert evidence["value_label_on_sparse_series"] is True, "valueLabel 应生成点旁数值标注"


def test_loss_chart_declares_raw_ema_and_val_series(pages_module):
    """loss 图必须同时声明：train 原始值、train EMA 平均值、val 验证点。

    这是"train loss 和 validation loss 画在一张图上、有原始值有平均值"的静态证据
    （渲染后的实际效果由 e2e/浏览器验证覆盖）。
    """
    live = (pages_module.STATIC_DIR / "js" / "live.js").read_text(encoding="utf-8")
    charts = (pages_module.STATIC_DIR / "js" / "charts.js").read_text(encoding="utf-8")
    tpl = (pages_module.TEMPLATES_DIR / "pages" / "run_detail.html").read_text(encoding="utf-8")

    # live.js 声明的三条序列
    assert "LOSS_SERIES" in live, "live.js 应集中声明 loss 图的序列构成"
    assert "smooth: 0.25" in live, "缺少 EMA 平均值序列（smooth 派生）"
    assert "train/loss#ema" in live, "EMA 派生序列必须自带独立 key，否则会覆盖原始值序列"
    assert "metric: 'val/loss'" in live, "缺少 val/loss 序列"
    assert "valueLabel: true" in live and "dashed: false" in live, \
        "val 点应画成实线圆点并带数值标注"

    # charts.js 提供派生能力
    assert "computeEma" in charts and "isDerived" in charts, "charts.js 未实现派生序列"

    # 模板把两个 metric 交给同一张图，且不再有独立 val 图
    assert 'data-tl-series="train/loss,val/loss"' in tpl
    assert "tl-chart-val" not in tpl


def test_charts_resize_with_container_and_sparse_val_series():
    """bug 修复回归：曲线**随容器**自适应 + 稀疏 val/loss 序列的建/不建语义。

    用户报告："所有的四个训练曲线应该可以自适应窗口宽度，现在它还不能自适应窗口宽度"。
    这里证明：容器自身变宽（不触发 window.resize）时 ECharts 也跟随；
    且 val 无数据时**不创建系列**（不画空线/0 线），迟到 val 点可新建系列
    —— 合并到 loss 图后这两条语义不变（val 只是同图的第三条线）。
    """
    proc = _run_node("js_charts_resize_test.js", str(WEB_DIR / "static" / "js" / "charts.js"))
    assert proc.returncode == 0, f"Node 断言失败：\nstdout={proc.stdout}\nstderr={proc.stderr}"
    body = json.loads(proc.stdout)
    assert body["ok"] is True, body["failures"]
    evidence = body["evidence"]
    assert evidence["loss_size"]["canvasWidth"] == 1024, \
        "容器变宽后 canvas 未跟随（尺寸自适应未生效）"
    assert evidence["lr_size"]["canvasWidth"] == 1500, "各图应各自独立自适应"
    assert evidence["resize_observer_count"] >= 4, "应给每张图挂 ResizeObserver"
    assert evidence["val_empty_series"] == 0, "val 无数据时不得创建系列（不画空线/0 线）"
    assert evidence["late_val_points"] == 1, "迟到的首个 val 点应能新建系列"
    assert evidence["val_points"] == 2


def test_run_detail_merges_train_and_val_loss(pages_module):
    """模板断言：训练页 **3 张**曲线图，且 train/loss 与 val/loss **合并在一张图上**。

    历史：val/loss 曾是独立的第 4 张图（本用例原名 test_run_detail_has_four_metric_charts）。
    2026-10-19 按用户要求合并：原始值 + EMA 平均值 + 验证点画在同一张图上便于直接对比。
    """
    text = (pages_module.TEMPLATES_DIR / "pages" / "run_detail.html").read_text(encoding="utf-8")
    for el_id in ("tl-chart-loss", "tl-chart-lr", "tl-chart-grad"):
        assert el_id in text, f"缺少图表容器 {el_id}"
    assert "tl-chart-val" not in text, "val/loss 不应再有独立图表容器（已并入 loss 图）"
    # 同一张 loss 图同时接收两个 metric（原始值/平均值由 charts.js 派生，模板只声明数据源）
    assert 'id="tl-chart-loss" data-tl-chart="loss" data-tl-series="train/loss,val/loss"' in text, \
        "loss 图必须同时承载 train/loss 与 val/loss"
    # 无 val 数据时：不画 0/空线，也不再用占位块替换整张图（否则 train loss 也看不到），只在图下说明
    assert "data-tl-val-note" in text, "无 val 数据时应在图下给出说明"
    assert "chart-inactive" not in text, "合并后不应再用 chart-inactive 占位替换整张图"


def test_app_js_wires_all_chart_controls(pages_module):
    """回归：对数轴/重置缩放的映射表必须覆盖模板里出现的**每一个**图表。

    原实现把 `{loss, lr, grad_norm}` 硬编码在 app.js 里，新增图表会让按钮**静默失效**。
    这里改成"以模板为准"的双向一致性断言，避免以后增删图表时再次漏改。
    """
    tpl = (pages_module.TEMPLATES_DIR / "pages" / "run_detail.html").read_text(encoding="utf-8")
    app = (pages_module.STATIC_DIR / "js" / "app.js").read_text(encoding="utf-8")
    assert "CHART_EL" in app, "应使用集中映射表，避免再次硬编码漏图"

    keys = set(re.findall(r'data-tl-(?:log-toggle|chart-reset)="([^"]+)"', tpl))
    assert keys, "模板里应至少有对数轴/重置缩放按钮"
    for key in sorted(keys):
        assert re.search(r"\b" + re.escape(key) + r"\s*:", app), \
            f"CHART_EL 缺少 {key} —— 该图的对数轴/重置按钮会静默失效"

    for el_id in sorted(set(re.findall(r"'(tl-chart-[a-z]+)'", app))):
        assert f'id="{el_id}"' in tpl, f"CHART_EL 指向的 {el_id} 在模板里根本不存在"


# --------------------------------------------------------------------------- #
# 轮询策略的静态约束（契约 §4/§5.3：2 s 轮询、无 SSE）
# --------------------------------------------------------------------------- #


def test_live_polling_is_two_seconds_and_backs_off(pages_module):
    text = (pages_module.STATIC_DIR / "js" / "live.js").read_text(encoding="utf-8")
    assert "POLL_MS = 2000" in text
    assert "HIDDEN_MS = 30000" in text, "页面隐藏时应降频到 30 s"
    assert "MAX_BACKOFF_MS = 30000" in text
    assert "setInterval" not in text, "轮询用 setTimeout 链，避免请求堆叠"


def test_no_sse_in_v1(pages_module):
    for path in (pages_module.TEMPLATES_DIR.rglob("*.html")):
        text = path.read_text(encoding="utf-8")
        assert "EventSource" not in text, f"{path.name} 不应使用 SSE（契约 §4：v1 用轮询）"
    live = (pages_module.STATIC_DIR / "js" / "live.js").read_text(encoding="utf-8")
    assert "EventSource" not in live
