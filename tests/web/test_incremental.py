"""增量刷新：服务端端点形状 + 前端"只追加新点"的 Node 证据。

对应验收标准第 ④ 条：**图表增量刷新有可验证证据（轮询两次后只追加新点）**。
"""

from __future__ import annotations

import json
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
    assert evidence["init_calls"] == 1, "整个生命周期只能 init 一次（否则就是重画闪烁）"
    assert evidence["append_notMerge"] is False, "增量必须走 setOption 合并更新"
    assert evidence["connectNulls"] is False, "缺口必须断线"
    assert evidence["null_point_preserved"] is True
    assert evidence["points_after_two_polls"] == 5


def test_charts_resize_with_container_and_fourth_metric():
    """bug 修复回归：曲线**随容器**自适应 + 第 4 个指标 val/loss 独立成图。

    用户报告："所有的四个训练曲线应该可以自适应窗口宽度，现在它还不能自适应窗口宽度"。
    这里证明：容器自身变宽（不触发 window.resize）时 ECharts 也跟随；
    且 val 无数据时**不创建系列**（不画空线/0 线），迟到 val 点可新建系列。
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


def test_run_detail_has_four_metric_charts(pages_module):
    """模板断言：训练页必须有 **4 张**曲线图，且 val/loss 是独立第 4 张。"""
    text = (pages_module.TEMPLATES_DIR / "pages" / "run_detail.html").read_text(encoding="utf-8")
    for el_id in ("tl-chart-loss", "tl-chart-val", "tl-chart-lr", "tl-chart-grad"):
        assert el_id in text, f"缺少图表容器 {el_id}"
    # val/loss 必须自己成图，而不是和 train/loss 挤在同一张
    assert 'id="tl-chart-loss" data-tl-chart="loss" data-tl-series="train/loss"' in text, \
        "loss 图不应再同时承载 val/loss"
    assert 'id="tl-chart-val" data-tl-chart="val_loss" data-tl-series="val/loss"' in text, \
        "val/loss 必须是独立的第 4 张图"
    # 无 val 数据时的占位（契约：不画 0、不画空线）
    assert "chart-inactive" in text and "chart-empty" in text


def test_app_js_wires_fourth_chart_controls(pages_module):
    """bug 修复回归：对数轴/重置缩放的映射必须覆盖第 4 张图。

    原实现把 `{loss, lr, grad_norm}` **硬编码**在 app.js 里，
    新增第 4 张图会让它的两个按钮**静默失效**（点了没反应）。
    """
    text = (pages_module.STATIC_DIR / "js" / "app.js").read_text(encoding="utf-8")
    assert "val_loss" in text, "app.js 未把 val_loss 映射到图表元素 ⇒ 第 4 张图的按钮会失效"
    assert "tl-chart-val" in text, "app.js 未引用第 4 张图的元素 id"
    assert "CHART_EL" in text, "应使用集中映射表，避免再次硬编码漏图"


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
