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
