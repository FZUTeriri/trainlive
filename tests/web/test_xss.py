"""XSS / 转义：所有用户数据（run 名、路径、事件消息、数据集元信息、文件内容）
都必须转义；文件预览与元信息查看器严格只读，绝不把服务端文本当 HTML 渲染。
"""

from __future__ import annotations

from fakes import make_archive_job, make_asset, make_dataset, make_events, make_node, make_run

INJECTION = "<script>alert(1)</script>"
INJECTION_ATTR = '" onmouseover="alert(1)" x="'
JSON_BREAKOUT = "</script><script>alert(2)</script>"


def _assert_escaped(html: str, *, context: str) -> None:
    assert INJECTION not in html, f"{context}：注入被原样输出（XSS）"
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html, f"{context}：期望看到转义后的文本"


def test_run_name_is_escaped(client, fake_store):
    fake_store.returns("get_run", make_run(run_name=INJECTION, project=INJECTION))
    fake_store.returns("list_runs", {"runs": [make_run(run_name=INJECTION, project=INJECTION)], "next_cursor": None})
    for path in ("/", "/runs", "/runs/01J8ZQ7K3M9WQ2V0"):
        html = client.get(path).text
        _assert_escaped(html, context=f"{path} run 名")


def test_event_message_and_payload_are_escaped(client, fake_store):
    fake_store.returns(
        "get_run_events",
        {
            "events": [
                {
                    "event_id": "e1",
                    "kind": "note",
                    "severity": "info",
                    "step": 1,
                    "ts_unix_ms": 1791387061000,
                    "message": INJECTION,
                    "payload": {"text": INJECTION, "attr": INJECTION_ATTR},
                }
            ]
        },
    )
    html = client.get("/runs/01J8ZQ7K3M9WQ2V0").text
    _assert_escaped(html, context="事件消息")
    assert INJECTION_ATTR not in html, "payload 值不得原样进入属性"


def test_asset_path_and_target_are_escaped(client, fake_store):
    asset = make_asset(path=INJECTION, manifest_sha256=INJECTION)
    asset["archive"]["target_path"] = INJECTION
    fake_store.returns("get_run_assets", {"assets": [asset]})
    fake_store.returns("list_assets", {"assets": [asset]})
    for path in ("/runs/01J8ZQ7K3M9WQ2V0", "/models"):
        html = client.get(path).text
        assert INJECTION not in html, f"{path} 资产路径未转义"
        assert "&lt;script&gt;" in html


def test_dataset_meta_and_name_escaped(client, fake_store):
    dataset = make_dataset(name=INJECTION, path=INJECTION)
    dataset["meta"] = {"source": INJECTION, "note": INJECTION}
    dataset["schema"] = {"format": INJECTION, "fields": [{"name": INJECTION, "type": INJECTION, "desc": INJECTION}]}
    fake_store.returns("list_datasets", {"datasets": [dataset], "next_cursor": None})
    fake_store.returns("get_dataset", dataset)
    for path in ("/datasets", "/datasets/3b4c5d6e7f80491a9b2c3d4e5f6a7b8c"):
        html = client.get(path).text
        assert INJECTION not in html, f"{path} 数据集字段未转义"
        assert "&lt;script&gt;" in html


def test_config_raw_and_preview_are_escaped_text(client, fake_store):
    """YAML 原文进 `<pre>`，必须转义；同时不得破坏内嵌 JSON。"""
    fake_store.returns("get_run_config_raw", f"note: {INJECTION}\nbreak: {JSON_BREAKOUT}\n")
    html = client.get("/runs/01J8ZQ7K3M9WQ2V0").text
    assert INJECTION not in html
    assert JSON_BREAKOUT not in html, "JSON 内嵌必须转义 </script>（Jinja tojson 会输出 \\u003c）"
    assert "\\u003c/script\\u003e" in html or "&lt;/script&gt;" in html


def test_embedded_json_escapes_script_breakout(client, fake_store):
    """把 `</script>` 注入 metric 名，内嵌 JSON 仍必须可解析且不截断文档。"""
    run = make_run(run_name=JSON_BREAKOUT)
    fake_store.returns("get_run", run)
    fake_store.returns(
        "get_run_metrics",
        {"streams": {"train": [{"metric": JSON_BREAKOUT, "unit": "", "points": [[1, 1.0, 1791387061000]]}]}},
    )
    html = client.get("/runs/01J8ZQ7K3M9WQ2V0").text
    assert JSON_BREAKOUT not in html
    import json

    start = html.index('id="tl-metrics-init"')
    start = html.index(">", start) + 1
    end = html.index("</script>", start)
    payload = json.loads(html[start:end])
    metrics = payload["metrics"] if "metrics" in payload else payload
    assert metrics["streams"]["train"][0]["metric"] == JSON_BREAKOUT  # 数据本身没丢，只是被安全转义


def test_log_tail_and_current_file_escaped(client, fake_store):
    job = make_archive_job(current_file=INJECTION, log_tail=[INJECTION], error=INJECTION)
    fake_store.returns("list_archive_jobs", {"jobs": [job]})
    fake_store.returns("get_archive_job", job)
    for path in ("/models", "/fragments/archive/jobs/aj-01J8ZQ"):
        html = client.get(path).text
        assert INJECTION not in html, f"{path} 作业字段未转义"


def test_node_fields_escaped(client, fake_store):
    node = make_node("cp0")
    node["hostname"] = INJECTION
    fake_store.returns("list_nodes", [node])
    # 原 `/hardware` 页已移除；节点主机名现在由总览页的节点表渲染，改测总览页。
    html = client.get("/").text
    _assert_escaped(html, context="节点主机名")


def test_no_innerhtml_in_frontend_js(pages_module):
    """前端 JS 不得用 innerHTML 写入服务端数据（只用 textContent / createElement）。

    允许 htmx 的 `swap: 'innerHTML'`（它换入的是**服务端已转义**的片段），
    禁止的是把服务端字符串直接赋给 `.innerHTML`。
    """
    import re

    pattern = re.compile(r"\.(inner|outer)HTML\s*(\+?=)|insertAdjacentHTML\s*\(")
    offenders = []
    for path in (pages_module.STATIC_DIR / "js").glob("*.js"):
        for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = line.strip()
            if stripped.startswith(("*", "//", "/*")):
                continue  # 注释里出现"绝不 innerHTML"是说明，不是用法
            if pattern.search(line):
                offenders.append(f"{path.name}:{line_no}: {stripped[:80]}")
    assert not offenders, f"前端出现 innerHTML 赋值（XSS 风险）：{offenders}"


def test_viewer_is_read_only(pages_module):
    """CodeMirror 查看器必须显式关闭编辑能力。"""
    text = (pages_module.STATIC_DIR / "js" / "viewer.js").read_text(encoding="utf-8")
    assert "EditorState.readOnly.of(true)" in text
    assert "EditorView.editable.of(false)" in text
    assert '"editable"' not in text or "editable.of(false)" in text
