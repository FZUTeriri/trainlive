"""六个页面（契约 §4）都能整页渲染，且关键内容出现。

`/hardware` 已于 2026-10-16 从本应用**移除**（改为 nginx 前缀反代到宿主机原生
NPU 监控看板，见 deploy/config/nginx.conf），故不在此列表中。

这些用例用假 store 渲染，**在 server-core 完成之前就能跑**。
"""

from __future__ import annotations

import json

PAGES = [
    ("/", "总览"),
    ("/runs", "训练 Run"),
    ("/runs/01J8ZQ7K3M9WQ2V0", "训练曲线"),
    ("/models", "模型 / 产物归档"),
    ("/datasets", "数据集"),
    ("/datasets/3b4c5d6e7f80491a9b2c3d4e5f6a7b8c", "元信息查看器"),
]


def test_all_pages_render(client):
    for path, marker in PAGES:
        response = client.get(path)
        assert response.status_code == 200, f"{path} 渲染失败：{response.status_code}"
        assert marker in response.text, f"{path} 缺少关键内容 {marker!r}"
        assert "text/html" in response.headers["content-type"]
        assert response.headers.get("Cache-Control") == "no-store"


def test_nav_has_five_entries(client):
    html = client.get("/").text
    for label in ("总览", "训练", "硬件", "模型", "数据集"):
        assert f">{label}<" in html, f"导航缺少 {label}"


def test_overview_renders_kpis_and_run_cards(client):
    html = client.get("/").text
    assert "运行中" in html
    assert "qwen36-35b-verify-20261008" in html
    # KPI：上报吞吐、归档容量
    assert "上报吞吐" in html
    assert "归档容量" in html
    # 顶栏水位用了真实的 /share 数字（412 GB / 1 TiB ≈ 37.5%）
    assert "37.5%" in html
    assert "1.00 TB" in html


def test_runs_list_has_filters_and_rows(client):
    html = client.get("/runs").text
    for label in ("项目", "状态", "节点", "搜索", "排序"):
        assert label in html
    assert "qwen36-35b-verify-20261008" in html
    assert "tl-compare" in html  # 可对比勾选
    # 顶层上下文键 runs / next_cursor / filters / projects 都被用到
    assert 'name="project"' in html


def test_runs_list_accepts_filters(client):
    response = client.get("/runs", params={"project": "qwen3.6-35b-verify", "status": "running", "limit": 10})
    assert response.status_code == 200
    assert 'value="qwen3.6-35b-verify" selected' in response.text


def test_run_detail_core_page(client):
    html = client.get("/runs/01J8ZQ7K3M9WQ2V0").text
    # ① 三张曲线图 + 同一 step 轴 + 框选缩放 + 对数轴
    assert 'id="tl-chart-loss"' in html
    assert 'id="tl-chart-lr"' in html
    assert 'id="tl-chart-grad"' in html
    assert "框选缩放" in html
    assert 'data-tl-log-toggle="loss"' in html
    # ② 系统配置快照 ③ 超参 + YAML 只读查看器 ④ 事件时间线 ⑤ 产物 + 一键存档
    assert "系统配置快照" in html
    assert "Ascend 910B4" in html
    assert "关键超参" in html
    assert 'data-tl-viewer' in html and "train_iters: 5000" in html
    assert "checkpoint.saved" in html or "权重已落盘" in html
    assert "一键存档" in html
    # 实时增量刷新：2 s 轮询 + 主/备 URL
    # 注意：这两个属性是 **API 根路径**，`/runs/{id}/incremental` 由前端 incrementalUrl() 去拼。
    # 曾经把它写成完整 URL ⇒ 前端再拼一次 ⇒ 404，曲线只在首屏有数据、之后静默停更（见 test_incremental.py）。
    assert 'data-tl-live="run"' in html
    assert 'data-incremental-url="/api/v1"' in html
    assert 'data-incremental-fallback="/fragments"' in html


def test_run_detail_embeds_metrics_json_for_echarts(client):
    html = client.get("/runs/01J8ZQ7K3M9WQ2V0").text
    payload = _extract_json(html, "tl-metrics-init")
    metrics = payload["metrics"] if "metrics" in payload else payload
    assert "train" in metrics["streams"]
    names = [s["metric"] for s in metrics["streams"]["train"]]
    assert names == ["train/loss", "train/lr", "train/grad_norm"]  # 顺序稳定：loss 在最前
    loss_points = metrics["streams"]["train"][0]["points"]
    assert loss_points[2][1] is None, "缺口点必须原样保留 None（前端据此断线）"


def test_hw_matrix_fragment_renders_matrix_and_freshness(client):
    """卡矩阵与三级通道新鲜度改由 `/fragments/hw-matrix` 承载。

    原先这些断言打在 `/hardware` 整页上；该页已移除，但**矩阵模板本身还在**
    （run_detail 里内嵌使用），所以改测片段路由，覆盖不丢。
    注：原页面的"采样缺口"区块随整页一并删除，故不再断言。
    """
    html = client.get("/fragments/hw-matrix").text
    assert "cardgrid" in html
    assert html.count("data-card-id=") == 8  # CP0 8 卡
    # 三级通道的新鲜度提示（F3 v1.1）
    assert "各指标族的最后更新时间" in html
    assert "T1" in html and "T2" in html and "T3" in html
    assert "npu-smi info watch" in html


def test_models_page_renders_assets_and_jobs(client):
    html = client.get("/models").text
    assert "iter_0000010" in html
    assert "Qwen3.6-35B-A3B" in html  # 模型族分组
    assert "130.80 GB" in html  # 140445001728 B（1024 进制，docs/02 §5.6）
    assert "aj-01J8ZQ" in html
    assert "Content-addressable" not in html  # 中文界面
    assert "内容寻址" in html


def test_dataset_detail_renders_viewer_and_files(client):
    html = client.get("/datasets/3b4c5d6e7f80491a9b2c3d4e5f6a7b8c").text
    assert "mock_vl_tiny_train" in html
    assert "元信息" in html
    assert 'data-tl-viewer' in html
    assert "mllm-chat-jsonl-in-json" in html
    assert "images" in html and "messages" in html


def test_six_fragments_render(client):
    """契约 §4 要求的 6 个片段都要能独立渲染（HTMX 轮询目标）。"""
    checks = [
        ("/fragments/run-cards?status=running&limit=12", "rcard"),
        ("/fragments/runs/01J8ZQ7K3M9WQ2V0/events?limit=200", "timeline"),
        ("/fragments/runs/01J8ZQ7K3M9WQ2V0/assets", "一键存档"),
        ("/fragments/hw-matrix?node=cp0", "cardgrid"),
    ]
    for path, marker in checks:
        response = client.get(path)
        assert response.status_code == 200, path
        assert marker in response.text, f"{path} 缺少 {marker}"

    # run_metrics.html 返回 JSON（契约 §4 明确要求）
    metrics = client.get("/fragments/runs/01J8ZQ7K3M9WQ2V0/metrics")
    assert metrics.status_code == 200
    assert "application/json" in metrics.headers["content-type"]
    body = metrics.json()
    assert body["run_id"] == "01J8ZQ7K3M9WQ2V0"
    assert body["metrics"]["streams"]["train"]

    # archive_job_row.html：作业行
    job = client.get("/fragments/archive/jobs/aj-01J8ZQ")
    assert job.status_code == 200
    assert "jobrow" in job.text and "传输中" in job.text


def test_unknown_run_renders_guided_empty_state(client, fake_store):
    fake_store.returns("get_run", None)
    response = client.get("/runs/does-not-exist")
    assert response.status_code == 200
    assert "Run 不存在" in response.text


def test_unknown_dataset_renders_guided_empty_state(client, fake_store):
    fake_store.returns("get_dataset", None)
    response = client.get("/datasets/nope")
    assert response.status_code == 200
    assert "数据集不存在" in response.text


def _extract_json(html: str, element_id: str):
    marker = f'id="{element_id}"'
    index = html.index(marker)
    start = html.index(">", index) + 1
    end = html.index("</script>", start)
    return json.loads(html[start:end])
