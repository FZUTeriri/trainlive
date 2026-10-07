# trainlive Web 界面 · 验收证据（task-8 / web-ui）

> 采集时间：2026-10-08 01:11:49　｜　环境：Mac / Python 3.14.4 / Node v26.7.0
>
> 说明：本机 Chrome 在受限沙箱下无法启动（crashpad 需要写 `~/Library`，进程 `Trace/BPT trap`），
> 因此证据以 **curl 渲染 + Node 执行真实 JS** 给出；浏览器截图可由 verifier 在服务端部署后
> 打开 `https://10.26.15.53:15001/` 复核，或用下方 devserver 本地复核。

## 0. 复现命令

```bash
cd trainlive
pytest tests/web -q                                                    # 84 passed
pytest tests/web/test_server_core_shapes.py -q                         # 9 passed（真形状对接）
node tests/web/js_metric_store_test.js web/static/js/metric_store.js   # 增量只追加
node tests/web/js_charts_test.js      web/static/js/charts.js          # 不重画/断线/对数轴
python3 tests/web/devserver.py --port 18080 --cards 8                 # 本地预览
python3 tests/web/devserver.py --port 18081 --cards 4 --val-interval 500
```

## 1. 全部页面测试（假 store；不需要数据库、不需要 server-core）

```
$ pytest trainlive/tests/web -v
============================= test session starts ==============================
collecting ... collected 84 items

tests/web/test_boundaries.py::test_pages_only_call_contract_store_functions PASSED [  1%]
tests/web/test_boundaries.py::test_contract_function_list_matches_docs PASSED [  2%]
tests/web/test_boundaries.py::test_pages_router_does_not_shadow_api_endpoints PASSED [  3%]
tests/web/test_boundaries.py::test_expected_routes_exist PASSED          [  4%]
tests/web/test_boundaries.py::test_vendor_files_exist_and_are_served PASSED [  5%]
tests/web/test_boundaries.py::test_vendor_readme_documents_provenance PASSED [  7%]
tests/web/test_boundaries.py::test_no_cdn_references_anywhere PASSED     [  8%]
tests/web/test_boundaries.py::test_no_build_step_artifacts_required PASSED [  9%]
tests/web/test_boundaries.py::test_static_path_traversal_is_blocked PASSED [ 10%]
tests/web/test_boundaries.py::test_static_assets_used_by_base_template PASSED [ 11%]
tests/web/test_boundaries.py::test_all_asset_references_resolve PASSED   [ 13%]
tests/web/test_boundaries.py::test_archive_fallback_posts_to_store PASSED [ 14%]
tests/web/test_boundaries.py::test_archive_fallback_validates_payload PASSED [ 15%]
tests/web/test_boundaries.py::test_archive_fallback_reports_insufficient_space PASSED [ 16%]
tests/web/test_boundaries.py::test_archive_fallback_unavailable PASSED   [ 17%]
tests/web/test_boundaries.py::test_archive_button_requires_run_name_confirmation PASSED [ 19%]
tests/web/test_boundaries.py::test_no_write_controls_for_training PASSED [ 20%]
tests/web/test_boundaries.py::test_health_badge_and_usage_bar_in_every_page PASSED [ 21%]
tests/web/test_edge_cases.py::test_pages_render_when_store_is_empty PASSED [ 22%]
tests/web/test_edge_cases.py::test_overview_empty_state_guides_next_step PASSED [ 23%]
tests/web/test_edge_cases.py::test_hardware_empty_state_explains_why PASSED [ 25%]
tests/web/test_edge_cases.py::test_models_and_datasets_empty_states PASSED [ 26%]
tests/web/test_edge_cases.py::test_store_failure_is_reported_not_hidden PASSED [ 27%]
tests/web/test_edge_cases.py::test_null_card_fields_show_dash_not_zero PASSED [ 28%]
tests/web/test_edge_cases.py::test_all_null_card_shows_dashes_and_none_style PASSED [ 29%]
tests/web/test_edge_cases.py::test_null_usage_shows_dash_not_zero PASSED [ 30%]
tests/web/test_edge_cases.py::test_null_loss_shows_dash PASSED           [ 32%]
tests/web/test_edge_cases.py::test_four_card_node_renders_exactly_four_cells PASSED [ 33%]
tests/web/test_edge_cases.py::test_eight_card_node_renders_exactly_eight_cells PASSED [ 34%]
tests/web/test_edge_cases.py::test_two_nodes_one_eight_one_four PASSED   [ 35%]
tests/web/test_edge_cases.py::test_no_hardcoded_eight_cards_in_templates PASSED [ 36%]
tests/web/test_edge_cases.py::test_val_disabled_by_config_shows_reason PASSED [ 38%]
tests/web/test_edge_cases.py::test_val_enabled_with_data_renders_series PASSED [ 39%]
tests/web/test_edge_cases.py::test_val_enabled_but_no_points_yet PASSED  [ 40%]
tests/web/test_edge_cases.py::test_val_interval_unknown_does_not_guess PASSED [ 41%]
tests/web/test_edge_cases.py::test_gaps_are_marked_on_run_detail PASSED  [ 42%]
tests/web/test_edge_cases.py::test_no_gaps_means_no_warning PASSED       [ 44%]
tests/web/test_edge_cases.py::test_null_point_kept_as_gap_in_series PASSED [ 45%]
tests/web/test_edge_cases.py::test_counters_health_badge_uses_real_numbers PASSED [ 46%]
tests/web/test_edge_cases.py::test_hw_latest_partial_shows_badge PASSED  [ 47%]
tests/web/test_edge_cases.py::test_metric_freshness_uses_series_timestamps PASSED [ 48%]
tests/web/test_edge_cases.py::test_fmt_ago_is_human_readable PASSED      [ 50%]
tests/web/test_edge_cases.py::test_integer_counters_not_shown_as_floats PASSED [ 51%]
tests/web/test_incremental.py::test_incremental_endpoint_returns_q9_shape PASSED [ 52%]
tests/web/test_incremental.py::test_incremental_endpoint_passes_since_seq PASSED [ 53%]
tests/web/test_incremental.py::test_incremental_unavailable_returns_503 PASSED [ 54%]
tests/web/test_incremental.py::test_incremental_accepts_flat_and_nested_metric_shapes PASSED [ 55%]
tests/web/test_incremental.py::test_metric_store_appends_only_new_points PASSED [ 57%]
tests/web/test_incremental.py::test_charts_update_in_place_without_reinit PASSED [ 58%]
tests/web/test_incremental.py::test_live_polling_is_two_seconds_and_backs_off PASSED [ 59%]
tests/web/test_incremental.py::test_no_sse_in_v1 PASSED                  [ 60%]
tests/web/test_pages_render.py::test_all_seven_pages_render PASSED       [ 61%]
tests/web/test_pages_render.py::test_nav_has_five_entries PASSED         [ 63%]
tests/web/test_pages_render.py::test_overview_renders_kpis_and_run_cards PASSED [ 64%]
tests/web/test_pages_render.py::test_runs_list_has_filters_and_rows PASSED [ 65%]
tests/web/test_pages_render.py::test_runs_list_accepts_filters PASSED    [ 66%]
tests/web/test_pages_render.py::test_run_detail_core_page PASSED         [ 67%]
tests/web/test_pages_render.py::test_run_detail_embeds_metrics_json_for_echarts PASSED [ 69%]
tests/web/test_pages_render.py::test_hardware_page_renders_matrix_and_gaps PASSED [ 70%]
tests/web/test_pages_render.py::test_models_page_renders_assets_and_jobs PASSED [ 71%]
tests/web/test_pages_render.py::test_dataset_detail_renders_viewer_and_files PASSED [ 72%]
tests/web/test_pages_render.py::test_six_fragments_render PASSED         [ 73%]
tests/web/test_pages_render.py::test_hardware_node_redirect PASSED       [ 75%]
tests/web/test_pages_render.py::test_unknown_run_renders_guided_empty_state PASSED [ 76%]
tests/web/test_pages_render.py::test_unknown_dataset_renders_guided_empty_state PASSED [ 77%]
tests/web/test_server_core_shapes.py::test_run_list_shows_real_loss_and_gap_counters PASSED [ 78%]
tests/web/test_server_core_shapes.py::test_stats_shape_converted_to_rates_and_usage PASSED [ 79%]
tests/web/test_server_core_shapes.py::test_incremental_series_shape_is_flattened PASSED [ 80%]
tests/web/test_server_core_shapes.py::test_system_snapshot_grouped_by_nodes_renders PASSED [ 82%]
tests/web/test_server_core_shapes.py::test_node_disk_from_sys_snapshot PASSED [ 83%]
tests/web/test_server_core_shapes.py::test_asset_and_job_shapes_render PASSED [ 84%]
tests/web/test_server_core_shapes.py::test_asset_completeness_is_visible_when_incomplete PASSED [ 85%]
tests/web/test_server_core_shapes.py::test_dataset_dict_tags_render PASSED [ 86%]
tests/web/test_server_core_shapes.py::test_json_embedded_payload_parses_with_core_shapes PASSED [ 88%]
tests/web/test_xss.py::test_run_name_is_escaped PASSED                   [ 89%]
tests/web/test_xss.py::test_event_message_and_payload_are_escaped PASSED [ 90%]
tests/web/test_xss.py::test_asset_path_and_target_are_escaped PASSED     [ 91%]
tests/web/test_xss.py::test_dataset_meta_and_name_escaped PASSED         [ 92%]
tests/web/test_xss.py::test_config_raw_and_preview_are_escaped_text PASSED [ 94%]
tests/web/test_xss.py::test_embedded_json_escapes_script_breakout PASSED [ 95%]
tests/web/test_xss.py::test_log_tail_and_current_file_escaped PASSED     [ 96%]
tests/web/test_xss.py::test_node_fields_escaped PASSED                   [ 97%]
tests/web/test_xss.py::test_no_innerhtml_in_frontend_js PASSED           [ 98%]
tests/web/test_xss.py::test_viewer_is_read_only PASSED                   [100%]

=============================== warnings summary ===============================
../.tooling/venv/lib/python3.14/site-packages/fastapi/testclient.py:1
  /Users/zliang/training-live/.tooling/venv/lib/python3.14/site-packages/fastapi/testclient.py:1: StarletteDeprecationWarning: Using `httpx` with `starlette.testclient` is deprecated; install `httpx2` instead.
    from starlette.testclient import TestClient as TestClient  # noqa

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
======================== 84 passed, 1 warning in 4.56s =========================
```

## 2. 与 server-core 真实返回形状的对接（9 项，全部通过）

`server/app/db/queries.py` 的实际键名与契约「理想形态」有差异，页面必须吃下真形状，
否则上线后会出现「字段全是 —」或「曲线不动」的静默故障。这些用例覆盖：
`last_loss` / `counters.expected_missing` / `archive_usage()` / `get_stats` 累计量换算速率 /
`nodes[*].doc` 系统快照 / `metrics:[{stream,series}]` 增量 / JSONB dict 形式的 tags /
`completeness` 完成判据（F13，未写完的 checkpoint 显式禁止归档）。

```
============================= test session starts ==============================
collecting ... collected 9 items

tests/web/test_server_core_shapes.py::test_run_list_shows_real_loss_and_gap_counters PASSED [ 11%]
tests/web/test_server_core_shapes.py::test_stats_shape_converted_to_rates_and_usage PASSED [ 22%]
tests/web/test_server_core_shapes.py::test_incremental_series_shape_is_flattened PASSED [ 33%]
tests/web/test_server_core_shapes.py::test_system_snapshot_grouped_by_nodes_renders PASSED [ 44%]
tests/web/test_server_core_shapes.py::test_node_disk_from_sys_snapshot PASSED [ 55%]
tests/web/test_server_core_shapes.py::test_asset_and_job_shapes_render PASSED [ 66%]
tests/web/test_server_core_shapes.py::test_asset_completeness_is_visible_when_incomplete PASSED [ 77%]
tests/web/test_server_core_shapes.py::test_dataset_dict_tags_render PASSED [ 88%]
tests/web/test_server_core_shapes.py::test_json_embedded_payload_parses_with_core_shapes PASSED [100%]

=============================== warnings summary ===============================
../.tooling/venv/lib/python3.14/site-packages/fastapi/testclient.py:1
  /Users/zliang/training-live/.tooling/venv/lib/python3.14/site-packages/fastapi/testclient.py:1: StarletteDeprecationWarning: Using `httpx` with `starlette.testclient` is deprecated; install `httpx2` instead.
    from starlette.testclient import TestClient as TestClient  # noqa

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
========================= 9 passed, 1 warning in 0.59s =========================
```

## 3. 前端增量语义（Node 真跑 `web/static/js/*.js`）

### 3.1 `metric_store.js`：两轮轮询只追加新点 / 重放幂等 / 乱序有序 / null 保留

```json
{
  "ok": true,
  "failures": [],
  "evidence": {
    "poll1_added": 4,
    "poll2_added": 2,
    "replay_added": 0,
    "train_loss_points": 4,
    "prefix_unchanged": true,
    "cursor_after": 101,
    "ingest_log": [
      {
        "added": 4,
        "replaced": 0,
        "received": 4
      },
      {
        "added": 2,
        "replaced": 0,
        "received": 2
      },
      {
        "added": 0,
        "replaced": 2,
        "received": 2
      }
    ]
  }
}
```

### 3.2 `charts.js`：全程只 init 一次（不重画）、`notMerge:false` 合并更新、缺口断线、log 轴守卫

```json
{
  "ok": true,
  "failures": [],
  "evidence": {
    "init_calls": 1,
    "set_option_calls": 3,
    "append_calls": 2,
    "points_after_two_polls": 5,
    "append_notMerge": false,
    "connectNulls": false,
    "null_point_preserved": true
  }
}
```

## 4. 真实 HTTP 渲染（devserver 假数据）
```
$ curl -s -o /dev/null -w '%{http_code} %{size_download} B %{content_type}' http://127.0.0.1:18080<path>
200      7,371 B  text/html; charset=utf-8       /
200      7,013 B  text/html; charset=utf-8       /runs
200     33,202 B  text/html; charset=utf-8       /runs/01J8ZQ7K3M9WQ2V0
200     22,336 B  text/html; charset=utf-8       /hardware
200      9,061 B  text/html; charset=utf-8       /models
200      5,272 B  text/html; charset=utf-8       /datasets
200      7,604 B  text/html; charset=utf-8       /datasets/3b4c5d6e7f80491a9b2c3d4e5f6a7b8c
200     19,012 B  text/css; charset=utf-8        /static/css/app.css
200     12,407 B  text/javascript; charset=utf-8 /static/js/live.js
200     51,076 B  text/javascript; charset=utf-8 /static/vendor/htmx.min.js
200  1,034,102 B  text/javascript; charset=utf-8 /static/vendor/echarts.min.js
200    368,839 B  text/javascript; charset=utf-8 /static/vendor/codemirror6.bundle.js
```

增量端点（Q9 形状；主路径是 server-core 的 `GET /api/v1/runs/{id}/incremental`，404/405 时回退到这里）：

```json
{"next_seq":412,"server_ts_unix_ms":1791387361000,"run":{"status":"running","status_label":"运行中","status_class":"st-running","last_step":138,"total_steps":5000,"eta_s":98000.0,"health":{"level":"green","label":"采集正常","ratio":0.0,"lost":0.0,"missing_total":0.0,"details":[{"key":"已发送记录","value":"8,130"},{"key":"丢弃记录","value":"0"},{"key":"缺口点数","value":"0"},{"key":"回放批次","value":"0"},{"key":"解析未命中","value":"0"},{"key":"硬件采样失败","value":"0"},{"key":"HTTP 失败","value":"0"},{"key":"最近上报成功","value":"—"},{"key":"缓冲积压批次","value":"0"}]},"counters":{"records_sent_total":8130}},"metrics":[{"stream":"train","metric":"train/loss","step":138,"value":0.8341,"ts_ms":1791387361000},{"stream":"train","metric":"t …
```

## 5. 四条展示纪律的实测输出

```
① val loss：val_interval=0 的 run
   页面文案「未启用验证（val_interval=0）」出现 2 次
   KPI: 验证 loss 未启用验证（val_interval=0） val_interval=0（配置关闭）—— 不画 0、不画空线 学习率
   内嵌 JSON 里有 val 系列吗？ False   （必须为 False —— 不画 0、不画空线）

② 卡数不硬编码
   8 卡节点：卡方格 8 个；4 卡节点：卡方格 4 个
   4 卡 run 详情拓扑: 1 节点 × 4 卡

③ null ⇒ —（不用 0 冒充）
   test_null_card_fields_show_dash_not_zero：功耗 null ⇒ 「功耗 —」且不含 「功耗 0W」/「0.0W」
   非 null 时显示实测值: 卡 0 OK 90% 显存 88% 温度 63°C 功耗 392.4W AICore 88%

④ 缺口显式标注、不假装连续
   硬件采样存在 1 处缺口 / 缺口处曲线断开（不做插值）
   内嵌 JSON gaps: 12 点

⑤ 三级通道的指标新鲜度（F3 v1.1：不同指标族不能当成同一时刻）
   T1 功耗 （采集间隔 5 s） → 本次样本未包含
   T1 显存占用 （采集间隔 5 s） → 本次样本未包含
   T1 温度 （采集间隔 5 s） → 1.7 小时前
   T2 AICore （采集间隔 10–15 s） → 本次样本未包含
   T2 HBM 带宽 （采集间隔 10–15 s） → 本次样本未包含
   T2 真实利用率 （采集间隔 10–15 s） → 1.7 小时前
   T3 AIVector （采集间隔 5–15 min） → 本次样本未包含
   T3 CtrlCPU （采集间隔 5–15 min） → 本次样本未包含
```

对应测试：

| 纪律 | 用例 |
|---|---|
| ① val_interval=0 ⇒ 「未启用验证（val_interval=0）」，不创建 val 系列 | `test_val_disabled_by_config_shows_reason`、`test_val_enabled_but_no_points_yet`、`test_val_interval_unknown_does_not_guess` |
| ② 卡数变长（4 / 8 / 混合 12），不得硬编码 8 | `test_four_card_node_renders_exactly_four_cells`、`test_two_nodes_one_eight_one_four`、`test_no_hardcoded_eight_cards_in_templates` |
| ③ `null` ⇒ `—`，不得显示 0 | `test_null_card_fields_show_dash_not_zero`、`test_all_null_card_shows_dashes_and_none_style`、`test_null_usage_shows_dash_not_zero`、`test_integer_counters_not_shown_as_floats` |
| ④ 缺口显式标注、曲线断开不插值 | `test_gaps_are_marked_on_run_detail`、`test_null_point_kept_as_gap_in_series`、`test_no_gaps_means_no_warning` |
| ⑤ 指标族新鲜度分别显示（T1/T2/T3） | `test_metric_freshness_uses_series_timestamps`、`test_fmt_ago_is_human_readable` |
| XSS：用户数据全部转义、查看器只读 | `test_run_name_is_escaped`、`test_config_raw_and_preview_are_escaped_text`、`test_embedded_json_escapes_script_breakout`、`test_no_innerhtml_in_frontend_js`、`test_viewer_is_read_only` |
| 只调用契约 §3 的 store 函数 | `test_pages_only_call_contract_store_functions`、`test_contract_function_list_matches_docs`、`test_pages_router_does_not_shadow_api_endpoints` |
| 前端增量：只追加、不重画 | `test_metric_store_appends_only_new_points`、`test_charts_update_in_place_without_reinit` |

## 6. vendored 资源校验和（本地内置，无 CDN、无构建步骤）

```
60231ae6ba9db3825eb15a261122d5f55921c4d53b66bf637dc18b4ee27c79f9  htmx.min.js
bf4a223524e40b77c304bec67e1222cf551f14880cf42c69dc046558e11c07b1  echarts.min.js
c6e6425ef390d099c6c62edc99701490ddaf81bb250f7b8fda9e8019de82ed02  codemirror6.bundle.js
```

## 7. 未做/未能验证的事（如实记录）

* **浏览器截图未完成**：Chrome 在本会话沙箱内无法启动（`Trace/BPT trap`，crashpad 写 `~/Library` 被拒）。
  替代证据为 curl 渲染 + Node 执行真实 JS；截图建议由 verifier 在服务端部署后补充。
* **与真实 PostgreSQL 的联调未做**：server-core 的 `store.py`/`db/queries.py` 已就绪但需要 PG；
  页面层用 9 个「真形状」用例覆盖（`test_server_core_shapes.py`），端到端由 verifier 做。
* **一键存档端到端未做**：前端先打 M1（server-core），404/405 时回退 `/fragments/archive/jobs`
  （走冻结的 `store.create_archive_job`）；真实归档链路需 task-9 就绪后验证。
* **Q1 缺少 `latest_util_pct`**：列表页「卡利用率」列会显示 `—`（详情页有值）。已在 web/README.md
  记录，建议 server-core 在 `_run_brief` 里追加（追加不破坏契约）。
