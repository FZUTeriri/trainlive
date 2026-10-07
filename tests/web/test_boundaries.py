"""边界与"红线"检查：store 契约白名单、本地内置资源、不抢 server-core 的端点、
一键存档回退路径、路径穿越防护。
"""

from __future__ import annotations

import re

PAGES = ["/", "/runs", "/runs/01J8ZQ7K3M9WQ2V0", "/hardware", "/models", "/datasets"]


# --------------------------------------------------------------------------- #
# 取数只走契约 §3 的冻结接口
# --------------------------------------------------------------------------- #


def test_pages_only_call_contract_store_functions(client, fake_store, pages_module):
    for path in PAGES + ["/runs/01J8ZQ7K3M9WQ2V0", "/datasets/3b4c5d6e7f80491a9b2c3d4e5f6a7b8c"]:
        client.get(path)
    used = fake_store.used_functions()
    allowed = (
        set(pages_module.CONTRACT_STORE_FUNCTIONS)
        | set(pages_module.OPTIONAL_STORE_FUNCTIONS)
        | set(pages_module.APPENDED_STORE_FUNCTIONS)
    )
    extra = used - allowed
    assert not extra, f"页面调用了契约之外的取数函数：{sorted(extra)}"


def test_contract_function_list_matches_docs(pages_module):
    """`CONTRACT_STORE_FUNCTIONS` 必须与 docs/03 §3 的清单逐字对应（防漂移）。"""
    doc = (pages_module.WEB_ROOT.parent / "docs" / "03-api-contract.md").read_text(encoding="utf-8")
    documented = set(re.findall(r"^def ([a-z_]+)\(", doc, flags=re.MULTILINE))
    assert documented, "未能从契约中解析出 store 函数清单"
    assert set(pages_module.CONTRACT_STORE_FUNCTIONS) == documented, (
        "store 白名单与契约不一致："
        f"仅在代码中={sorted(set(pages_module.CONTRACT_STORE_FUNCTIONS) - documented)}，"
        f"仅在契约中={sorted(documented - set(pages_module.CONTRACT_STORE_FUNCTIONS))}"
    )


def test_pages_router_does_not_shadow_api_endpoints(pages_module):
    """pages.py 不得注册 `/api/v1/**` 路由 —— Q1–Q15 由 server-core 实现（契约 §1/§4）。"""
    api_paths = []
    for route in pages_module.router.routes:
        path = getattr(route, "path", "")
        if path.startswith("/api/"):
            api_paths.append(path)
    assert api_paths == [], f"pages.py 抢注了 API 路由：{api_paths}"


def test_expected_routes_exist(pages_module):
    paths = {getattr(route, "path", "") for route in pages_module.router.routes}
    for path in (
        "/",
        "/runs",
        "/runs/{run_id}",
        "/hardware",
        "/models",
        "/datasets",
        "/datasets/{dataset_id}",
        "/static/{file_path:path}",
        "/fragments/run-cards",
        "/fragments/runs/{run_id}/metrics",
        "/fragments/runs/{run_id}/events",
        "/fragments/runs/{run_id}/assets",
        "/fragments/runs/{run_id}/incremental",
        "/fragments/hw-matrix",
        "/fragments/archive/jobs/{job_id}",
    ):
        assert path in paths, f"缺少路由 {path}"


# --------------------------------------------------------------------------- #
# 资源本地内置（vendored），无 CDN、无构建步骤
# --------------------------------------------------------------------------- #


VENDOR_FILES = ["htmx.min.js", "echarts.min.js", "codemirror6.bundle.js"]


def test_vendor_files_exist_and_are_served(client, pages_module):
    vendor_dir = pages_module.STATIC_DIR / "vendor"
    for name in VENDOR_FILES:
        path = vendor_dir / name
        assert path.is_file(), f"缺少 vendored 资源 {name}"
        assert path.stat().st_size > 20_000, f"{name} 体积异常（可能没下载成功）"
        response = client.get(f"/static/vendor/{name}")
        assert response.status_code == 200
        assert "text/javascript" in response.headers["content-type"]
        assert "max-age=604800" in response.headers.get("Cache-Control", "")


def test_vendor_readme_documents_provenance(pages_module):
    text = (pages_module.STATIC_DIR / "vendor" / "VENDOR.md").read_text(encoding="utf-8").lower()
    raw = (pages_module.STATIC_DIR / "vendor" / "VENDOR.md").read_text(encoding="utf-8")
    for name in VENDOR_FILES:
        assert name in raw, f"VENDOR.md 未记录 {name}"
    assert "sha256" in text or "sha-256" in text, "VENDOR.md 必须记录校验和"
    assert "本地内置" in raw or "vendored" in text


def test_no_cdn_references_anywhere(pages_module):
    """校园网内不能依赖外网：模板/JS/CSS 里不得出现任何 CDN 域名。"""
    bad = ("cdn.", "unpkg.com", "jsdelivr", "googleapis", "cdnjs", "esm.sh", "bootcdn", "staticfile")
    offenders = []
    for path in list(pages_module.TEMPLATES_DIR.rglob("*.html")) + list(
        (pages_module.STATIC_DIR / "js").glob("*.js")
    ) + [pages_module.STATIC_DIR / "css" / "app.css"]:
        text = path.read_text(encoding="utf-8").lower()
        for token in bad:
            if token in text:
                offenders.append(f"{path.name}: {token}")
    assert not offenders, f"发现外网 CDN 引用：{offenders}"


def test_no_build_step_artifacts_required(pages_module):
    """仓库里不应出现 npm/Vite 构建配置（资源是预构建产物，直接提交）。"""
    root = pages_module.WEB_ROOT
    for name in ("package.json", "vite.config.js", "webpack.config.js", "node_modules"):
        assert not (root / name).exists(), f"web/ 下不应有构建步骤痕迹：{name}"


def test_static_path_traversal_is_blocked(client):
    for attempt in (
        "/static/../server/app/pages.py",
        "/static/..%2fserver%2fapp%2fpages.py",
        "/static/%2e%2e/%2e%2e/etc/passwd",
    ):
        response = client.get(attempt)
        assert response.status_code == 404, f"{attempt} 未被拦截（返回 {response.status_code}）"


def test_static_assets_used_by_base_template(client):
    html = client.get("/").text
    for asset in (
        "/static/css/app.css",
        "/static/vendor/htmx.min.js",
        "/static/vendor/echarts.min.js",
        "/static/vendor/codemirror6.bundle.js",
        "/static/js/metric_store.js",
        "/static/js/charts.js",
        "/static/js/live.js",
        "/static/js/viewer.js",
        "/static/js/app.js",
    ):
        assert asset in html, f"base 模板未引用 {asset}"
        assert client.get(asset).status_code == 200


def test_all_asset_references_resolve(client, pages_module):
    """模板里引用的每个 /static 路径都必须真实存在（避免 404 白屏）。"""
    referenced = set()
    for path in pages_module.TEMPLATES_DIR.rglob("*.html"):
        referenced.update(re.findall(r'["\'](/static/[^"\']+)["\']', path.read_text(encoding="utf-8")))
    assert referenced, "模板中未发现静态资源引用"
    for url in sorted(referenced):
        assert client.get(url).status_code == 200, f"{url} 无法访问"


# --------------------------------------------------------------------------- #
# 一键存档：主路径 M1，本地回退 /fragments/archive/jobs
# --------------------------------------------------------------------------- #


def test_archive_fallback_posts_to_store(client, fake_store):
    response = client.post(
        "/fragments/archive/jobs",
        json={"asset_id": "2a3b4c5d6e7f48099a1b2c3d4e5f6a7b", "target_root": "/share/users/liangzhu/trainlive-archive/artifacts"},
    )
    assert response.status_code == 201
    body = response.json()
    assert body["job_id"] == "aj-new"
    assert "create_archive_job" in fake_store.used_functions()


def test_archive_fallback_validates_payload(client):
    response = client.post("/fragments/archive/jobs", json={"target_root": "/x"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_schema"


def test_archive_fallback_reports_insufficient_space(client, fake_store):
    fake_store.returns("create_archive_job", {"error": {"code": "insufficient_space", "message": "剩余空间不足"}})
    response = client.post("/fragments/archive/jobs", json={"asset_id": "abc"})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "insufficient_space"


def test_archive_fallback_unavailable(empty_client):
    response = empty_client.post("/fragments/archive/jobs", json={"asset_id": "abc"})
    assert response.status_code == 503


def test_archive_button_requires_run_name_confirmation(client, pages_module):
    """UI 纪律：删除源目录必须勾选 + 输入 run 名（默认不勾）。"""
    html = client.get("/runs/01J8ZQ7K3M9WQ2V0").text
    assert "data-run-name=" in html
    js = (pages_module.STATIC_DIR / "js" / "app.js").read_text(encoding="utf-8")
    assert "delete_source: deleteBox.checked" in js
    assert "必须在二次确认框里输入完整 run 名" in js
    assert "delete_source: true" not in js, "不得默认删除源目录"
    assert 'confirmInput.disabled = true' in js, "二次确认输入框默认禁用"


# --------------------------------------------------------------------------- #
# 顶栏 / 导航 / 只读纪律
# --------------------------------------------------------------------------- #


def test_no_write_controls_for_training(client):
    """v1 只读：不得出现启动/停止训练、编辑配置的入口。"""
    for path in PAGES:
        html = client.get(path).text
        for forbidden in ("启动训练", "停止训练", "保存配置", "编辑训练"):
            assert forbidden not in html, f"{path} 出现写操作入口：{forbidden}"


def test_health_badge_and_usage_bar_in_every_page(client):
    for path in PAGES:
        html = client.get(path).text
        assert "采集健康" in html, f"{path} 缺少采集健康角标"
        assert "归档容量" in html, f"{path} 缺少归档容量水位"
