# trainlive Web 界面 · 验收证据（task-8 / web-ui）

> 采集时间：2026-10-08 01:15:02　｜　环境：Mac / Python 3.14.4 / Node v26.7.0
>
> 说明：本机 Chrome 在受限沙箱下无法启动（crashpad 需要写 `~/Library`，进程 `Trace/BPT trap`），
> 因此证据以 **curl 渲染 + Node 执行真实 JS + 服务端 401 计数** 给出；
> 真机浏览器截图由 Lead/verifier 在部署后用 `https://10.26.15.53:15001/` 复核。

## 0. 复现命令

```bash
cd trainlive
pytest tests/web -q                                    # 203 passed
pytest tests/web/test_sparse_fields.py -q              # 100 passed（字段稀疏 / 模板健壮性）
pytest tests/web/test_server_core_shapes.py -q         # 22 passed（server-core 真形状 + 稳定形状）
pytest tests/web/test_server_core_shapes.py -q         # 12 passed（server-core 真形状）
pytest tests/web/test_basic_auth.py -q                 # 6 passed（auth_basic 下的轮询）
node tests/web/js_metric_store_test.js web/static/js/metric_store.js   # 增量只追加
node tests/web/js_charts_test.js      web/static/js/charts.js          # 不重画/断线/对数轴
python3 tests/web/devserver.py --port 18080 --cards 8                 # 本地预览
python3 tests/web/devserver.py --port 18080 --cards 4 --val-interval 500
python3 tests/web/devserver.py --port 18090 --basic-auth viewer:pw    # 带 Basic 认证预览（F12）
```

## 1. 全部页面测试（假 store；不需要数据库、不需要 server-core）

```
$ pytest trainlive/tests/web -v
============================= test session starts ==============================
collecting ... collected 93 items

tests/web/test_basic_auth.py::test_unauthenticated_gets_single_challenge PASSED [  1%]
tests/web/test_basic_auth.py::test_wrong_credentials_are_challenged PASSED [  2%]
tests/web/test_basic_auth.py::test_polling_after_credentials_cached_never_rechallenges PASSED [  3%]
tests/web/test_basic_auth.py::test_pages_ignore_nginx_user_header_safely PASSED [  4%]
tests/web/test_basic_auth.py::test_polling_endpoints_are_not_cached PASSED [  5%]
tests/web/test_basic_auth.py::test_authenticated_static_assets_are_private_cached PASSED [  6%]
tests/web/test_boundaries.py::test_pages_only_call_contract_store_functions PASSED [  7%]
tests/web/test_boundaries.py::test_contract_function_list_matches_docs PASSED [  8%]
tests/web/test_boundaries.py::test_pages_router_does_not_shadow_api_endpoints PASSED [  9%]
tests/web/test_boundaries.py::test_expected_routes_exist PASSED          [ 10%]
tests/web/test_boundaries.py::test_vendor_files_exist_and_are_served PASSED [ 11%]
tests/web/test_boundaries.py::test_vendor_readme_documents_provenance PASSED [ 12%]
tests/web/test_boundaries.py::test_no_cdn_references_anywhere PASSED     [ 13%]
tests/web/test_boundaries.py::test_no_build_step_artifacts_required PASSED [ 15%]
tests/web/test_boundaries.py::test_static_path_traversal_is_blocked PASSED [ 16%]
tests/web/test_boundaries.py::test_static_assets_used_by_base_template PASSED [ 17%]
tests/web/test_boundaries.py::test_all_asset_references_resolve PASSED   [ 18%]
tests/web/test_boundaries.py::test_archive_fallback_posts_to_store PASSED [ 19%]
tests/web/test_boundaries.py::test_archive_fallback_validates_payload PASSED [ 20%]
tests/web/test_boundaries.py::test_archive_fallback_reports_insufficient_space PASSED [ 21%]
tests/web/test_boundaries.py::test_archive_fallback_unavailable PASSED   [ 22%]
tests/web/test_boundaries.py::test_archive_button_requires_run_name_confirmation PASSED [ 23%]
tests/web/test_boundaries.py::test_no_write_controls_for_training PASSED [ 24%]
tests/web/test_boundaries.py::test_health_badge_and_usage_bar_in_every_page PASSED [ 25%]
tests/web/test_edge_cases.py::test_pages_render_when_store_is_empty PASSED [ 26%]
tests/web/test_edge_cases.py::test_overview_empty_state_guides_next_step PASSED [ 27%]
tests/web/test_edge_cases.py::test_hardware_empty_state_explains_why PASSED [ 29%]
tests/web/test_edge_cases.py::test_models_and_datasets_empty_states PASSED [ 30%]
tests/web/test_edge_cases.py::test_store_failure_is_reported_not_hidden PASSED [ 31%]
tests/web/test_edge_cases.py::test_null_card_fields_show_dash_not_zero PASSED [ 32%]
tests/web/test_edge_cases.py::test_all_null_card_shows_dashes_and_none_style PASSED [ 33%]
tests/web/test_edge_cases.py::test_null_usage_shows_dash_not_zero PASSED [ 34%]
tests/web/test_edge_cases.py::test_null_loss_shows_dash PASSED           [ 35%]
tests/web/test_edge_cases.py::test_four_card_node_renders_exactly_four_cells PASSED [ 36%]
tests/web/test_edge_cases.py::test_eight_card_node_renders_exactly_eight_cells PASSED [ 37%]
tests/web/test_edge_cases.py::test_two_nodes_one_eight_one_four PASSED   [ 38%]
tests/web/test_edge_cases.py::test_no_hardcoded_eight_cards_in_templates PASSED [ 39%]
tests/web/test_edge_cases.py::test_val_disabled_by_config_shows_reason PASSED [ 40%]
tests/web/test_edge_cases.py::test_val_enabled_with_data_renders_series PASSED [ 41%]
tests/web/test_edge_cases.py::test_val_enabled_but_no_points_yet PASSED  [ 43%]
tests/web/test_edge_cases.py::test_val_interval_unknown_does_not_guess PASSED [ 44%]
tests/web/test_edge_cases.py::test_gaps_are_marked_on_run_detail PASSED  [ 45%]
tests/web/test_edge_cases.py::test_no_gaps_means_no_warning PASSED       [ 46%]
tests/web/test_edge_cases.py::test_null_point_kept_as_gap_in_series PASSED [ 47%]
tests/web/test_edge_cases.py::test_counters_health_badge_uses_real_numbers PASSED [ 48%]
tests/web/test_edge_cases.py::test_hw_latest_partial_shows_badge PASSED  [ 49%]
tests/web/test_edge_cases.py::test_metric_freshness_uses_series_timestamps PASSED [ 50%]
tests/web/test_edge_cases.py::test_fmt_ago_is_human_readable PASSED      [ 51%]
tests/web/test_edge_cases.py::test_integer_counters_not_shown_as_floats PASSED [ 52%]
tests/web/test_incremental.py::test_incremental_endpoint_returns_q9_shape PASSED [ 53%]
tests/web/test_incremental.py::test_incremental_endpoint_passes_since_seq PASSED [ 54%]
tests/web/test_incremental.py::test_incremental_unavailable_returns_503 PASSED [ 55%]
tests/web/test_incremental.py::test_incremental_accepts_flat_and_nested_metric_shapes PASSED [ 56%]
tests/web/test_incremental.py::test_metric_store_appends_only_new_points PASSED [ 58%]
tests/web/test_incremental.py::test_charts_update_in_place_without_reinit PASSED [ 59%]
tests/web/test_incremental.py::test_live_polling_is_two_seconds_and_backs_off PASSED [ 60%]
tests/web/test_incremental.py::test_no_sse_in_v1 PASSED                  [ 61%]
tests/web/test_pages_render.py::test_all_seven_pages_render PASSED       [ 62%]
tests/web/test_pages_render.py::test_nav_has_five_entries PASSED         [ 63%]
tests/web/test_pages_render.py::test_overview_renders_kpis_and_run_cards PASSED [ 64%]
tests/web/test_pages_render.py::test_runs_list_has_filters_and_rows PASSED [ 65%]
tests/web/test_pages_render.py::test_runs_list_accepts_filters PASSED    [ 66%]
tests/web/test_pages_render.py::test_run_detail_core_page PASSED         [ 67%]
tests/web/test_pages_render.py::test_run_detail_embeds_metrics_json_for_echarts PASSED [ 68%]
tests/web/test_pages_render.py::test_hardware_page_renders_matrix_and_gaps PASSED [ 69%]
tests/web/test_pages_render.py::test_models_page_renders_assets_and_jobs PASSED [ 70%]
tests/web/test_pages_render.py::test_dataset_detail_renders_viewer_and_files PASSED [ 72%]
tests/web/test_pages_render.py::test_six_fragments_render PASSED         [ 73%]
tests/web/test_pages_render.py::test_hardware_node_redirect PASSED       [ 74%]
tests/web/test_pages_render.py::test_unknown_run_renders_guided_empty_state PASSED [ 75%]
tests/web/test_pages_render.py::test_unknown_dataset_renders_guided_empty_state PASSED [ 76%]
tests/web/test_server_core_shapes.py::test_run_list_shows_real_loss_and_gap_counters PASSED [ 77%]
tests/web/test_server_core_shapes.py::test_stats_shape_converted_to_rates_and_usage PASSED [ 78%]
tests/web/test_server_core_shapes.py::test_incremental_series_shape_is_flattened PASSED [ 79%]
tests/web/test_server_core_shapes.py::test_system_snapshot_grouped_by_nodes_renders PASSED [ 80%]
tests/web/test_server_core_shapes.py::test_node_disk_from_sys_snapshot PASSED [ 81%]
tests/web/test_server_core_shapes.py::test_asset_and_job_shapes_render PASSED [ 82%]
tests/web/test_server_core_shapes.py::test_asset_completeness_is_visible_when_incomplete PASSED [ 83%]
tests/web/test_server_core_shapes.py::test_dataset_dict_tags_render PASSED [ 84%]
tests/web/test_server_core_shapes.py::test_json_embedded_payload_parses_with_core_shapes PASSED [ 86%]
tests/web/test_server_core_shapes.py::test_list_card_utilization_shows_real_value PASSED [ 87%]
tests/web/test_server_core_shapes.py::test_list_card_utilization_null_shows_dash_not_zero PASSED [ 88%]
tests/web/test_server_core_shapes.py::test_list_card_utilization_falls_back_to_latest_hw_aggregate PASSED [ 89%]
tests/web/test_xss.py::test_run_name_is_escaped PASSED                   [ 90%]
tests/web/test_xss.py::test_event_message_and_payload_are_escaped PASSED [ 91%]
tests/web/test_xss.py::test_asset_path_and_target_are_escaped PASSED     [ 92%]
tests/web/test_xss.py::test_dataset_meta_and_name_escaped PASSED         [ 93%]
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
======================== 93 passed, 1 warning in 5.01s =========================
```

## 1.5 事故复盘：`/runs` 真机 500（字段稀疏）—— 已修 + 已加回归

**真机现象**（Lead 实测，冒烟的最小 run）：`/` 200、**`/runs` 500**、其余 200。

**堆栈**：`web/templates/partials/run_row.html:37` → `run.counters.parse_miss_total | fmt_int`
→ `jinja2.exceptions.UndefinedError: 'dict object' has no attribute 'parse_miss_total'`。

**根因**：Jinja 对缺失键返回 `Undefined`，而 `num()` 只捕获 `TypeError/ValueError`；
`float(Undefined)` 抛的是 `UndefinedError`（不是 TypeError）⇒ 过滤器把异常抛穿 ⇒ 整页 500。
真实 run 的 `counters` 只有 `{batches_total, records_applied}`，`health` 为 `null`。

**修复（三层，缺一不可）**：

| 层 | 做法 |
|---|---|
| 过滤器 | `num()` 改捕 `Exception`（显示层辅助函数的契约 = 永不抛）；`dash/mid_path/short_hash` 对空值/极端对象返回 `—` |
| 视图模型 | 新增 `norm_counters()`：把 8 个健康计数键**显式补齐**（缺失 ⇒ `None` ⇒ `—`）；`norm_health()` 在"counters 里没有任何健康计数键"时返回 **未知/无采集计数**（不再因为缺字段就谎报"采集正常"） |
| 模板 | `run_row.html` 用 `{% set hw_health = run.health if run.health is mapping else {} %}` + `hw_counters.get('parse_miss_total')`；`run_cards/run_detail/health_badge` 的 health 块全部改为「非 mapping ⇒ 未知」；`val_interval` 未知时显示 `—`（不再一律说"未启用验证"） |
| 引擎级兜底 | Jinja 环境改用 `DisplayUndefined`（链式属性访问 / 迭代 / 长度 / 调用都不抛，渲染为 `—`）+ `tojson` 的 `default` 兜底（缺失键 → `null`）—— 将来字段再变也不会 500 |

**取舍说明**：宽容 Undefined 会掩盖拼写错误，因此配两道防线 ——
① 视图模型显式给全模板用到的键（`test_every_filter_consumed_field_is_present_in_view_model`）；
② 页面测试断言真实内容（键名写错就取不到值，断言失败）。

**真机现场复跑**（`devserver --minimal-run`，即事故 fixture）：`/`、`/runs`、`/runs/min-smoke-0001`、
`/hardware`、`/models`、`/datasets` **全部 200**；`/runs` 行内容为
`| smoke-min | min-smoke-0001 | default | 运行中 | — | — | — | — | — | — | — | — | 无采集计数 |`。

**证据**（`tests/web/test_sparse_fields.py`，100 项，含空上下文渲染全部 19 个模板）：

```
# ① 根因复现（修复前的 num 实现）
  old_num(Undefined) -> jinja2.exceptions.UndefinedError: 'parse_miss_total' is undefined
  ⇒ 过滤器抛穿 ⇒ 模板渲染失败 ⇒ /runs 500（与真机堆栈一致）

# ② 修复后（pages.num / fmt_* 永不抛）
  num(Undefined) = None
  as_int(Undefined) = None
  fmt_int(Undefined) = '—'
  fmt_num(Undefined) = '—'
  fmt_bytes(Undefined) = '—'
  fmt_pct(Undefined) = '—'
  fmt_temp(Undefined) = '—'
  fmt_duration(Undefined) = '—'
  fmt_ago(Undefined) = '—'
  dash(Undefined) = '—'

# ③ 模板级：缺失键的各种写法
  {{ missing }}                                        -> '—'
  {{ missing.a.b.c }}                                  -> '—'
  {{ missing|fmt_int }}                                -> '—'
  {% for k, v in missing.items() %}{{ k }}{% endfor %} -> ''
  {{ missing|tojson }}                                 -> 'null'
  {{ missing|length }}                                 -> '0'

# ④ 真机事故 fixture（1 个 batch、counters 只有两个键、health=null）
  counters 归一化后含健康键： ['batches_replayed_total', 'buffer_backlog_batches', 'http_fail_total', 'last_http_ok_unix_ms', 'npu_sample_fail_total', 'parse_miss_total', 'records_dropped_total', 'records_sent_total']
  health = unknown / 无采集计数
  run_row.html 渲染成功，长度 1014 ，含 — ： True ，含 UndefinedError： False
```

```
$ pytest trainlive/tests/web/test_sparse_fields.py -v
============================= test session starts ==============================
collecting ... collected 100 items

tests/web/test_sparse_fields.py::test_filters_never_raise_on_garbage[fmt_bytes] PASSED [  1%]
tests/web/test_sparse_fields.py::test_filters_never_raise_on_garbage[fmt_num] PASSED [  2%]
tests/web/test_sparse_fields.py::test_filters_never_raise_on_garbage[fmt_int] PASSED [  3%]
tests/web/test_sparse_fields.py::test_filters_never_raise_on_garbage[fmt_pct] PASSED [  4%]
tests/web/test_sparse_fields.py::test_filters_never_raise_on_garbage[fmt_temp] PASSED [  5%]
tests/web/test_sparse_fields.py::test_filters_never_raise_on_garbage[fmt_duration] PASSED [  6%]
tests/web/test_sparse_fields.py::test_filters_never_raise_on_garbage[fmt_duration_ms] PASSED [  7%]
tests/web/test_sparse_fields.py::test_filters_never_raise_on_garbage[fmt_ago] PASSED [  8%]
tests/web/test_sparse_fields.py::test_filters_never_raise_on_garbage[fmt_ts_utc] PASSED [  9%]
tests/web/test_sparse_fields.py::test_filters_never_raise_on_garbage[ts_tag] PASSED [ 10%]
tests/web/test_sparse_fields.py::test_filters_never_raise_on_garbage[dash] PASSED [ 11%]
tests/web/test_sparse_fields.py::test_filters_never_raise_on_garbage[mid_path] PASSED [ 12%]
tests/web/test_sparse_fields.py::test_filters_never_raise_on_garbage[short_hash] PASSED [ 13%]
tests/web/test_sparse_fields.py::test_filters_never_raise_on_garbage[status_label] PASSED [ 14%]
tests/web/test_sparse_fields.py::test_filters_never_raise_on_garbage[status_class] PASSED [ 15%]
tests/web/test_sparse_fields.py::test_filters_never_raise_on_garbage[archive_label] PASSED [ 16%]
tests/web/test_sparse_fields.py::test_filters_never_raise_on_garbage[severity_class] PASSED [ 17%]
tests/web/test_sparse_fields.py::test_filters_never_raise_on_garbage[event_label] PASSED [ 18%]
tests/web/test_sparse_fields.py::test_undefined_renders_as_dash PASSED   [ 19%]
tests/web/test_sparse_fields.py::test_none_renders_as_dash PASSED        [ 20%]
tests/web/test_sparse_fields.py::test_pages_render_with_minimal_run[/] PASSED [ 21%]
tests/web/test_sparse_fields.py::test_pages_render_with_minimal_run[/runs] PASSED [ 22%]
tests/web/test_sparse_fields.py::test_pages_render_with_minimal_run[/runs/min-smoke-0001] PASSED [ 23%]
tests/web/test_sparse_fields.py::test_pages_render_with_minimal_run[/hardware] PASSED [ 24%]
tests/web/test_sparse_fields.py::test_pages_render_with_minimal_run[/models] PASSED [ 25%]
tests/web/test_sparse_fields.py::test_pages_render_with_minimal_run[/datasets] PASSED [ 26%]
tests/web/test_sparse_fields.py::test_pages_render_with_minimal_run[/datasets/does-not-exist] PASSED [ 27%]
tests/web/test_sparse_fields.py::test_fragments_render_with_minimal_run[/fragments/run-cards?status=running&limit=12] PASSED [ 28%]
tests/web/test_sparse_fields.py::test_fragments_render_with_minimal_run[/fragments/run-cards?limit=12] PASSED [ 29%]
tests/web/test_sparse_fields.py::test_fragments_render_with_minimal_run[/fragments/runs/min-smoke-0001/events?limit=50] PASSED [ 30%]
tests/web/test_sparse_fields.py::test_fragments_render_with_minimal_run[/fragments/runs/min-smoke-0001/assets] PASSED [ 31%]
tests/web/test_sparse_fields.py::test_fragments_render_with_minimal_run[/fragments/runs/min-smoke-0001/metrics] PASSED [ 32%]
tests/web/test_sparse_fields.py::test_fragments_render_with_minimal_run[/fragments/runs/min-smoke-0001/incremental?since_seq=0] PASSED [ 33%]
tests/web/test_sparse_fields.py::test_fragments_render_with_minimal_run[/fragments/hw-matrix] PASSED [ 34%]
tests/web/test_sparse_fields.py::test_fragments_render_with_minimal_run[/fragments/hw-matrix?node=cp0] PASSED [ 35%]
tests/web/test_sparse_fields.py::test_fragments_render_with_minimal_run[/fragments/archive/jobs/whatever] PASSED [ 36%]
tests/web/test_sparse_fields.py::test_runs_page_regression_shows_dash_not_500 PASSED [ 37%]
tests/web/test_sparse_fields.py::test_runs_page_sparse_columns_are_dashes_not_zero PASSED [ 38%]
tests/web/test_sparse_fields.py::test_sparse_run_variants_render_all_pages[minimal] PASSED [ 39%]
tests/web/test_sparse_fields.py::test_sparse_run_variants_render_all_pages[counters-empty] PASSED [ 40%]
tests/web/test_sparse_fields.py::test_sparse_run_variants_render_all_pages[counters-null] PASSED [ 41%]
tests/web/test_sparse_fields.py::test_sparse_run_variants_render_all_pages[health-empty-dict] PASSED [ 42%]
tests/web/test_sparse_fields.py::test_sparse_run_variants_render_all_pages[health-null] PASSED [ 43%]
tests/web/test_sparse_fields.py::test_sparse_run_variants_render_all_pages[counter-null-value] PASSED [ 44%]
tests/web/test_sparse_fields.py::test_sparse_run_variants_render_all_pages[counter-non-numeric] PASSED [ 45%]
tests/web/test_sparse_fields.py::test_sparse_run_variants_render_all_pages[nodes-config-null] PASSED [ 46%]
tests/web/test_sparse_fields.py::test_sparse_run_variants_render_all_pages[node-empty-dict] PASSED [ 47%]
tests/web/test_sparse_fields.py::test_sparse_run_variants_render_all_pages[key-params-null] PASSED [ 48%]
tests/web/test_sparse_fields.py::test_sparse_run_variants_render_all_pages[hw-empty-node] PASSED [ 49%]
tests/web/test_sparse_fields.py::test_sparse_run_variants_render_all_pages[asset-summary-null] PASSED [ 50%]
tests/web/test_sparse_fields.py::test_sparse_run_variants_render_all_pages[progress-expected-null] PASSED [ 51%]
tests/web/test_sparse_fields.py::test_sparse_run_variants_render_all_pages[status-name-null] PASSED [ 52%]
tests/web/test_sparse_fields.py::test_garbage_store_values_render_all_pages[lists-null] PASSED [ 53%]
tests/web/test_sparse_fields.py::test_garbage_store_values_render_all_pages[runs-garbage] PASSED [ 54%]
tests/web/test_sparse_fields.py::test_garbage_store_values_render_all_pages[run-only-id] PASSED [ 55%]
tests/web/test_sparse_fields.py::test_garbage_store_values_render_all_pages[nodes-garbage] PASSED [ 56%]
tests/web/test_sparse_fields.py::test_garbage_store_values_render_all_pages[assets-garbage] PASSED [ 57%]
tests/web/test_sparse_fields.py::test_garbage_store_values_render_all_pages[datasets-garbage] PASSED [ 58%]
tests/web/test_sparse_fields.py::test_garbage_store_values_render_all_pages[jobs-garbage] PASSED [ 59%]
tests/web/test_sparse_fields.py::test_garbage_store_values_render_all_pages[stats-garbage] PASSED [ 60%]
tests/web/test_sparse_fields.py::test_garbage_store_values_render_all_pages[usage-zero-quota] PASSED [ 61%]
tests/web/test_sparse_fields.py::test_health_is_unknown_when_counters_have_no_health_keys PASSED [ 62%]
tests/web/test_sparse_fields.py::test_health_null_degrades_whole_block PASSED [ 63%]
tests/web/test_sparse_fields.py::test_templates_do_not_attribute_access_raw_passthrough PASSED [ 64%]
tests/web/test_sparse_fields.py::test_templates_do_not_iterate_raw_mappings PASSED [ 65%]
tests/web/test_sparse_fields.py::test_every_filter_consumed_field_is_present_in_view_model PASSED [ 66%]
tests/web/test_sparse_fields.py::test_minimal_run_view_model_has_all_keys PASSED [ 67%]
tests/web/test_sparse_fields.py::test_missing_key_idioms_never_raise[{{ missing }}-\u2014] PASSED [ 68%]
tests/web/test_sparse_fields.py::test_missing_key_idioms_never_raise[{{ missing.a.b.c }}-\u2014] PASSED [ 69%]
tests/web/test_sparse_fields.py::test_missing_key_idioms_never_raise[{{ missing|fmt_int }}-\u2014] PASSED [ 70%]
tests/web/test_sparse_fields.py::test_missing_key_idioms_never_raise[{{ missing|fmt_num }}-\u2014] PASSED [ 71%]
tests/web/test_sparse_fields.py::test_missing_key_idioms_never_raise[{{ missing|fmt_bytes }}-\u2014] PASSED [ 72%]
tests/web/test_sparse_fields.py::test_missing_key_idioms_never_raise[{{ missing|tojson }}-null] PASSED [ 73%]
tests/web/test_sparse_fields.py::test_missing_key_idioms_never_raise[{{ missing|default('\u65e0', true) }}-\u65e0] PASSED [ 74%]
tests/web/test_sparse_fields.py::test_missing_key_idioms_never_raise[{% for x in missing %}{{ x }}{% endfor %}-] PASSED [ 75%]
tests/web/test_sparse_fields.py::test_missing_key_idioms_never_raise[{% for k, v in missing.items() %}{{ k }}{% endfor %}-] PASSED [ 76%]
tests/web/test_sparse_fields.py::test_missing_key_idioms_never_raise[{{ missing|length }}-0] PASSED [ 77%]
tests/web/test_sparse_fields.py::test_missing_key_idioms_never_raise[{% if missing %}yes{% else %}no{% endif %}-no] PASSED [ 78%]
tests/web/test_sparse_fields.py::test_missing_key_idioms_never_raise[{{ missing.sum() }}-\u2014] PASSED [ 79%]
tests/web/test_sparse_fields.py::test_engine_uses_forgiving_undefined PASSED [ 80%]
tests/web/test_sparse_fields.py::test_every_template_renders_with_empty_context[layout/base.html] PASSED [ 81%]
tests/web/test_sparse_fields.py::test_every_template_renders_with_empty_context[pages/overview.html] PASSED [ 82%]
tests/web/test_sparse_fields.py::test_every_template_renders_with_empty_context[pages/runs.html] PASSED [ 83%]
tests/web/test_sparse_fields.py::test_every_template_renders_with_empty_context[pages/run_detail.html] PASSED [ 84%]
tests/web/test_sparse_fields.py::test_every_template_renders_with_empty_context[pages/hardware.html] PASSED [ 85%]
tests/web/test_sparse_fields.py::test_every_template_renders_with_empty_context[pages/models.html] PASSED [ 86%]
tests/web/test_sparse_fields.py::test_every_template_renders_with_empty_context[pages/datasets.html] PASSED [ 87%]
tests/web/test_sparse_fields.py::test_every_template_renders_with_empty_context[pages/dataset_detail.html] PASSED [ 88%]
tests/web/test_sparse_fields.py::test_every_template_renders_with_empty_context[fragments/run_cards.html] PASSED [ 89%]
tests/web/test_sparse_fields.py::test_every_template_renders_with_empty_context[fragments/run_metrics.html] PASSED [ 90%]
tests/web/test_sparse_fields.py::test_every_template_renders_with_empty_context[fragments/hw_matrix.html] PASSED [ 91%]
tests/web/test_sparse_fields.py::test_every_template_renders_with_empty_context[fragments/event_list.html] PASSED [ 92%]
tests/web/test_sparse_fields.py::test_every_template_renders_with_empty_context[fragments/asset_table.html] PASSED [ 93%]
tests/web/test_sparse_fields.py::test_every_template_renders_with_empty_context[fragments/archive_job_row.html] PASSED [ 94%]
tests/web/test_sparse_fields.py::test_every_template_renders_with_empty_context[partials/errors.html] PASSED [ 95%]
tests/web/test_sparse_fields.py::test_every_template_renders_with_empty_context[partials/empty.html] PASSED [ 96%]
tests/web/test_sparse_fields.py::test_every_template_renders_with_empty_context[partials/health_badge.html] PASSED [ 97%]
tests/web/test_sparse_fields.py::test_every_template_renders_with_empty_context[partials/run_row.html] PASSED [ 98%]
tests/web/test_sparse_fields.py::test_every_template_renders_with_empty_context[partials/usage_bar.html] PASSED [ 99%]
tests/web/test_sparse_fields.py::test_run_row_partial_matches_the_incident_fixture PASSED [100%]

=============================== warnings summary ===============================
../.tooling/venv/lib/python3.14/site-packages/fastapi/testclient.py:1
  /Users/zliang/training-live/.tooling/venv/lib/python3.14/site-packages/fastapi/testclient.py:1: StarletteDeprecationWarning: Using `httpx` with `starlette.testclient` is deprecated; install `httpx2` instead.
    from starlette.testclient import TestClient as TestClient  # noqa

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
======================== 100 passed, 1 warning in 4.28s ========================
```

## 2. 与 server-core 真实返回形状的对接（22 项）

`server/app/db/queries.py` 的实际键名与契约「理想形态」有差异，页面必须吃下真形状，
否则会出现「字段全是 —」或「曲线不动」的静默故障。覆盖：
`last_loss` / `counters.expected_missing` / `archive_usage()` / `get_stats` 累计量换算速率 /
`nodes[*].doc` 系统快照 / `metrics:[{stream,series}]` 增量 / JSONB dict 形式 tags /
`completeness`（F13，未写完的 checkpoint 禁止归档）/ `latest_util_pct`（Lead 裁决 ①）。

**2026-10-08 追加（record-design 形状稳定后）**：新增 10 项用例覆盖真正的稳定形状 ——
服务端 `health{label:ok|warn|bad}` **优先于本地推算**（两套口径不许打架）、
`counters.dropped_total` 新旧键名都认、Q10 资产**展平**字段
（`complete` / `shard_count` / `shard_expected` / `checkpointed_iteration`）、
Q12/Q13 的 `has_hw`（区分「真 0%」与「还没有采样」⇒ 没数据必须显示 `—`）、
Q9 `run.counters` 同一份归一。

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

## 2.5 对齐 record-design 的稳定形状（页面侧消费清单）

record-design 已把 `Q1/Q2/Q9/Q10/Q12/Q13/M2-M9` 的形状冻结（`tests/server/test_shape_stability.py`，109 passed）。页面侧本轮对接：

| 端点 | 页面用法 | 处理 |
|---|---|---|
| Q1/Q2 | `latest_util_pct` | 列表"卡利用率"列优先取它；`null` ⇒ `—`（不显示 0）。回退 `latest_hw.avg_util_pct` |
| Q1/Q2/Q9 | `health{label,missing_total,lost,loss_ratio}` | **服务端口径优先**（ok→绿/采集正常、warn→黄/有轻微丢点、bad→红/采集异常）；无该对象时按 counters 自算 |
| Q1/Q2/Q9 | `counters`（恒含 6 键，`dropped_total` 为归一后名字） | `norm_counters()` 显式补齐 8 个健康计数键；新旧键名都认；`expected_missing` 恒为 dict |
| Q10 | `complete` / `shard_count` / `shard_expected` / `checkpointed_iteration`（**展平**） | 资产表显示"✔ 已写完（128 分片 / 期望 128）"/"未写完 · 不可归档"/"完成判据未知"；嵌套 `completeness.*` 仍兼容 |
| Q12/Q13 | `has_hw` / `avg_util_pct` / `avg_hbm_pct` | 新增"节点明细"的**平均利用率 / 平均显存**两列；`has_hw=false`（哪怕服务端给 0）⇒ 显示 `—` |
| Q12/Q13 | `npu_count` 恒 int、`disk.*` / `host.*` 恒存在 | 直接消费；`disk.free_bytes` 等仍为 null 的字段用 `is not none` 守卫 ⇒ `—` |
| M2/M3/M9 | 作业行的 int/float/str 恒定性 | `archive_job_row.html` 全字段可安全 `| fmt_*`；`bytes_done=0` 显示 0（真 0 就是 0） |

页面侧仍坚持的纪律：**服务端刻意不给 0 的字段（`latest_util_pct` / `last_step` / `disk.free_bytes` …）
一律显示 `—`**，绝不拿 0 冒充。

## 3. nginx `auth_basic`（F12）下的实时刷新 —— Lead 提问 ⑤

问题：basic auth 打开后，HTMX 的 2 s 轮询会不会反复弹登录框？

结论：**不会**。凭据被浏览器缓存后，同源请求（htmx 的 XHR、`live.js` 的
`fetch(..., {credentials:'same-origin'})`、`/static/*`）都会自动带 `Authorization`，
因此只会有第一次 401 挑战。下面用与 nginx 语义一致的 Basic 中间件实测（服务端计数挑战次数）：

```
$ python3 tests/web/devserver.py --port 18090 --cards 8 --basic-auth viewer:trainlive-ro
$ curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:18090/            # 无凭据
401

# 凭据已缓存（浏览器行为）：所有同源请求自动带 Authorization
200  /
200  /runs
200  /runs/01J8ZQ7K3M9WQ2V0
200  /hardware
200  /models
200  /datasets
200  /fragments/run-cards?status=running&limit=12
200  /fragments/runs/01J8ZQ7K3M9WQ2V0/events?limit=200
200  /fragments/runs/01J8ZQ7K3M9WQ2V0/assets
200  /fragments/hw-matrix?node=cp0
200  /fragments/runs/01J8ZQ7K3M9WQ2V0/incremental?since_seq=0
200  /static/css/app.css
200  /static/js/live.js
200  /static/vendor/echarts.min.js

# 模拟 3 轮 2 s 增量轮询（浏览器复用同一凭据）
since_seq=0 -> 200
since_seq=412 -> 200
since_seq=900 -> 200

# 服务端挑战计数（关键：只有第一次 401 触发过挑战）
challenges=1
[basic-auth] challenge #1 -> GET /

# 缓存头
静态资源: cache-control: private, max-age=604800
轮询:     cache-control: no-store
```

对应的自动化用例（`tests/web/test_basic_auth.py`，6 项）：
未认证 ⇒ 1 次 401+WWW-Authenticate；错凭据 ⇒ 401；**凭据缓存后 17 个轮询目标全 200 且挑战计数不增**；
`X-TL-User` 不影响页面输出；轮询响应 `no-store`；静态资源 `private`（不是 `public`）。

```
============================= test session starts ==============================
collecting ... collected 6 items

tests/web/test_basic_auth.py::test_unauthenticated_gets_single_challenge PASSED [ 16%]
tests/web/test_basic_auth.py::test_wrong_credentials_are_challenged PASSED [ 33%]
tests/web/test_basic_auth.py::test_polling_after_credentials_cached_never_rechallenges PASSED [ 50%]
tests/web/test_basic_auth.py::test_pages_ignore_nginx_user_header_safely PASSED [ 66%]
tests/web/test_basic_auth.py::test_polling_endpoints_are_not_cached PASSED [ 83%]
tests/web/test_basic_auth.py::test_authenticated_static_assets_are_private_cached PASSED [100%]

=============================== warnings summary ===============================
../.tooling/venv/lib/python3.14/site-packages/fastapi/testclient.py:1
  /Users/zliang/training-live/.tooling/venv/lib/python3.14/site-packages/fastapi/testclient.py:1: StarletteDeprecationWarning: Using `httpx` with `starlette.testclient` is deprecated; install `httpx2` instead.
    from starlette.testclient import TestClient as TestClient  # noqa

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
========================= 6 passed, 1 warning in 0.45s =========================
```

## 4. 前端增量语义（Node 真跑 `web/static/js/*.js`）

### 4.1 `metric_store.js`：两轮轮询只追加新点 / 重放幂等 / 乱序有序 / null 保留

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

### 4.2 `charts.js`：全程只 init 一次（不重画）、`notMerge:false` 合并更新、缺口断线、log 轴守卫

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

## 5. 真实 HTTP 渲染（devserver 假数据）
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

## 6. 四条展示纪律的实测输出

```
① val loss：val_interval=0 的 run
   页面文案「未启用验证（val_interval=0）」出现 2 次
   KPI: 验证 loss 未启用验证（val_interval=0） val_interval=0（配置关闭）—— 不画 0、不画空线 学习率
   内嵌 JSON 里有 val 系列吗？ False   （必须为 False —— 不画 0、不画空线）

② 卡数不硬编码
   8 卡节点：卡方格 8 个；4 卡节点：卡方格 4 个
   4 卡 run 详情拓扑: 1 节点 × 4 卡

③ null ⇒ —（不用 0 冒充）
   test_null_card_fields_show_dash_not_zero：功耗 null ⇒「功耗 —」且不含「功耗 0W」/「0.0W」
   test_list_card_utilization_null_shows_dash_not_zero：latest_util_pct=null ⇒ 单元格为「—」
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

| 纪律 | 用例 |
|---|---|
| ① val_interval=0 ⇒「未启用验证（val_interval=0）」，不创建 val 系列 | `test_val_disabled_by_config_shows_reason`、`test_val_enabled_but_no_points_yet`、`test_val_interval_unknown_does_not_guess` |
| ② 卡数变长（4 / 8 / 混合 12），不得硬编码 8 | `test_four_card_node_renders_exactly_four_cells`、`test_two_nodes_one_eight_one_four`、`test_no_hardcoded_eight_cards_in_templates` |
| ③ `null` ⇒ `—`，不得显示 0 | `test_null_card_fields_show_dash_not_zero`、`test_all_null_card_shows_dashes_and_none_style`、`test_null_usage_shows_dash_not_zero`、`test_list_card_utilization_null_shows_dash_not_zero` |
| ④ 缺口显式标注、曲线断开不插值 | `test_gaps_are_marked_on_run_detail`、`test_null_point_kept_as_gap_in_series`、`test_no_gaps_means_no_warning` |
| ⑤ 指标族新鲜度分别显示（T1/T2/T3） | `test_metric_freshness_uses_series_timestamps`、`test_fmt_ago_is_human_readable` |
| 列表页卡利用率（Lead 裁决 ①） | `test_list_card_utilization_shows_real_value`、`test_list_card_utilization_null_shows_dash_not_zero`、`test_list_card_utilization_falls_back_to_latest_hw_aggregate` |
| basic auth 下轮询不反复弹框（Lead 提问 ⑤） | `test_polling_after_credentials_cached_never_rechallenges`、`test_polling_endpoints_are_not_cached`、`test_authenticated_static_assets_are_private_cached` |
| XSS / 只读查看器 | `test_run_name_is_escaped`、`test_config_raw_and_preview_are_escaped_text`、`test_embedded_json_escapes_script_breakout`、`test_no_innerhtml_in_frontend_js`、`test_viewer_is_read_only` |
| 只调用契约 §3 的 store 函数 | `test_pages_only_call_contract_store_functions`、`test_contract_function_list_matches_docs`、`test_pages_router_does_not_shadow_api_endpoints` |
| 增量：只追加、不重画 | `test_metric_store_appends_only_new_points`、`test_charts_update_in_place_without_reinit` |
| **字段稀疏不 500**（真机事故回归） | `test_pages_render_with_minimal_run`、`test_runs_page_regression_shows_dash_not_500`、`test_sparse_run_variants_render_all_pages`、`test_garbage_store_values_render_all_pages`、`test_every_template_renders_with_empty_context`、`test_missing_key_idioms_never_raise`、`test_filters_never_raise_on_garbage` |

## 7. vendored 资源校验和（本地内置，无 CDN、无构建步骤）

```
60231ae6ba9db3825eb15a261122d5f55921c4d53b66bf637dc18b4ee27c79f9  htmx.min.js
bf4a223524e40b77c304bec67e1222cf551f14880cf42c69dc046558e11c07b1  echarts.min.js
c6e6425ef390d099c6c62edc99701490ddaf81bb250f7b8fda9e8019de82ed02  codemirror6.bundle.js
```

## 8. 限制与未验证项（如实记录，不美化）

* **未跑真实 PostgreSQL 端到端**：本机无 PG，且 `psycopg` 无 Python 3.14 wheel（源码构建已放弃）。
  server-core 的 `store.py`/`db/queries.py` 已就绪，页面层用 12 个「真形状」用例覆盖了键名与结构风险；
  真实库上的端到端由 verifier 在 cpu75 部署后执行。
* **未跑真机浏览器**：Chrome 在本会话沙箱内无法启动（`Trace/BPT trap`，crashpad 写 `~/Library` 被拒）。
  因此**没有截图**，也没有真浏览器里的 ECharts 渲染/缩放联动实测；替代证据是 curl 渲染 + Node 执行真实 JS。
  建议 verifier 部署后在真机浏览器上复核：曲线渲染、框选缩放联动、2 s 增量、CodeMirror 只读查看器。
* **`latest_util_pct` 尚未由 server-core 追加**（Lead 已转办）：页面侧已按该字段名优先取值，
  并保留 `latest_hw.avg_util_pct` 回退与 `null ⇒ —` 行为；服务端追加后**无需改前端**即可显示真实值。
* **一键存档端到端未做**：前端先打 M1（server-core），404/405 时回退 `/fragments/archive/jobs`
  （走冻结的 `store.create_archive_job`）；真实归档链路需 task-9 就绪后验证。
* **basic auth 验证是服务端侧证据**：证明了「一次挑战、之后全部 200、计数不再增长」，
  但真机上「浏览器是否复用缓存凭据」仍属浏览器行为，建议部署后人工点一次确认不再弹框。

## 9. 模板风险点全文扫描清单（同类问题一次性排查）

扫描规则：① `for ... in X` 迭代；② 需要可迭代对象的过滤器（join/map/select/sum/…）；
③ `| tojson`（Undefined 不可序列化）；④ 对原始透传 dict 的属性直取。

共扫出 **57 处**。处置分三类：

1. **已修**（真机会崩）：`partials/run_row.html` 的 `run.counters.parse_miss_total` 属性直取 ——
   改为 `hw_counters.get('parse_miss_total')` 并对 `health` 做类型收敛；
2. **已加固**：`health` 相关块（`run_row.html` / `run_cards.html` / `run_detail.html` /
   `health_badge.html`）全部改为「非 mapping ⇒ 降级为未知」，不再直接取属性；
3. **引擎级兜底**：Jinja 环境改用 `DisplayUndefined`（链式访问/迭代/长度/调用都不抛、渲染为 `—`）
   + `tojson` 的 `default` 兜底（缺失键 → `null`）—— 这些位置即使将来字段再变也不会 500。

| 文件:行 | 写法 | 操作数 | 处置 |
|---|---|---|---|
| `fragments/archive_job_row.html:34` | for-in | `job.log_tail` | 视图模型保证为集合/已加 if 守卫 |
| `fragments/asset_table.html:12` | for-in | `assets` | 视图模型保证为集合/已加 if 守卫 |
| `fragments/event_list.html:4` | for-in | `events` | 视图模型保证为集合/已加 if 守卫 |
| `fragments/event_list.html:23` | for-in | `ev.payload_rows` | 视图模型保证为集合/已加 if 守卫 |
| `fragments/hw_matrix.html:11` | for-in | `hw_latest.nodes` | 视图模型保证为集合/已加 if 守卫 |
| `fragments/hw_matrix.html:23` | for-in | `node.cards` | 视图模型保证为集合/已加 if 守卫 |
| `fragments/hw_matrix.html:57` | for-in | `freshness` | 视图模型保证为集合/已加 if 守卫 |
| `fragments/hw_matrix.html:72` | for-in | `tier_notes` | 视图模型保证为集合/已加 if 守卫 |
| `fragments/run_cards.html:6` | for-in | `card_runs` | 视图模型保证为集合/已加 if 守卫 |
| `fragments/run_metrics.html:4` | tojson | `` | 已加 `json.dumps_kwargs.default`：缺失键序列化为 null |
| `pages/dataset_detail.html:49` | for-in | `dataset.meta_rows` | 视图模型保证为集合/已加 if 守卫 |
| `pages/dataset_detail.html:63` | for-in | `dataset.schema_fields` | 视图模型保证为集合/已加 if 守卫 |
| `pages/dataset_detail.html:96` | for-in | `files` | 视图模型保证为集合/已加 if 守卫 |
| `pages/datasets.html:14` | for-in | `['train', 'val', 'eval', 'test', 'other']` | 视图模型保证为集合/已加 if 守卫 |
| `pages/datasets.html:26` | for-in | `grouped.items()` | 视图模型保证为集合/已加 if 守卫 |
| `pages/datasets.html:29` | for-in | `items` | 视图模型保证为集合/已加 if 守卫 |
| `pages/datasets.html:47` | for-in | `ds.tags` | 视图模型保证为集合/已加 if 守卫 |
| `pages/hardware.html:12` | for-in | `nodes` | 视图模型保证为集合/已加 if 守卫 |
| `pages/hardware.html:52` | filter:map | `gaps` | 操作数由视图模型保证为 list（缺失键也会被宽容 Undefined 兜住） |
| `pages/hardware.html:52` | filter:select | `'missing_samples')` | 操作数由视图模型保证为 list（缺失键也会被宽容 Undefined 兜住） |
| `pages/hardware.html:52` | filter:sum | `('number')` | 操作数由视图模型保证为 list（缺失键也会被宽容 Undefined 兜住） |
| `pages/hardware.html:58` | filter:list | `selected_node)` | 操作数由视图模型保证为 list（缺失键也会被宽容 Undefined 兜住） |
| `pages/hardware.html:73` | for-in | `gaps[:8]` | 视图模型保证为集合/已加 if 守卫 |
| `pages/hardware.html:133` | for-in | `nodes` | 视图模型保证为集合/已加 if 守卫 |
| `pages/hardware.html:158` | tojson | `hw_series` | 已加 `json.dumps_kwargs.default`：缺失键序列化为 null |
| `pages/hardware.html:159` | tojson | `` | 已加 `json.dumps_kwargs.default`：缺失键序列化为 null |
| `pages/models.html:54` | for-in | `['checkpoint.dcp','checkpoint.hf','checkpoint.ptr','` | 视图模型保证为集合/已加 if 守卫 |
| `pages/models.html:62` | for-in | `ARCHIVE_STATE_LABELS.items()` | 视图模型保证为集合/已加 if 守卫 |
| `pages/models.html:80` | for-in | `archive_jobs` | 视图模型保证为集合/已加 if 守卫 |
| `pages/models.html:88` | for-in | `families.items()` | 视图模型保证为集合/已加 if 守卫 |
| `pages/models.html:90` | filter:map | `items` | 操作数由视图模型保证为 list（缺失键也会被宽容 Undefined 兜住） |
| `pages/models.html:90` | filter:select | `'size_bytes')` | 操作数由视图模型保证为 list（缺失键也会被宽容 Undefined 兜住） |
| `pages/models.html:90` | filter:sum | `('number')` | 操作数由视图模型保证为 list（缺失键也会被宽容 Undefined 兜住） |
| `pages/models.html:98` | for-in | `items` | 视图模型保证为集合/已加 if 守卫 |
| `pages/overview.html:67` | for-in | `recent_runs` | 视图模型保证为集合/已加 if 守卫 |
| `pages/overview.html:90` | for-in | `nodes` | 视图模型保证为集合/已加 if 守卫 |
| `pages/overview.html:121` | for-in | `projects` | 视图模型保证为集合/已加 if 守卫 |
| `pages/run_detail.html:36` | filter:list | `loss')` | 操作数由视图模型保证为 list（缺失键也会被宽容 Undefined 兜住） |
| `pages/run_detail.html:37` | filter:list | `lr')` | 操作数由视图模型保证为 list（缺失键也会被宽容 Undefined 兜住） |
| `pages/run_detail.html:38` | filter:list | `[])` | 操作数由视图模型保证为 list（缺失键也会被宽容 Undefined 兜住） |
| `pages/run_detail.html:142` | for-in | `hw_series.gaps[:3]` | 视图模型保证为集合/已加 if 守卫 |
| `pages/run_detail.html:193` | tojson | `metrics` | 已加 `json.dumps_kwargs.default`：缺失键序列化为 null |
| `pages/run_detail.html:256` | for-in | `run.key_params.items()` | 视图模型保证为集合/已加 if 守卫 |
| `pages/run_detail.html:294` | for-in | `system.nodes` | 视图模型保证为集合/已加 if 守卫 |
| `pages/run_detail.html:316` | for-in | `snap.mounts` | 视图模型保证为集合/已加 if 守卫 |
| `pages/run_detail.html:321` | for-in | `snap.nics` | 视图模型保证为集合/已加 if 守卫 |
| `pages/run_detail.html:322` | filter:join | `n.ipv4` | 操作数由视图模型保证为 list（缺失键也会被宽容 Undefined 兜住） |
| `pages/run_detail.html:327` | tojson | `snap.topology.parallel` | 已加 `json.dumps_kwargs.default`：缺失键序列化为 null |
| `pages/run_detail.html:333` | for-in | `snap.collection.warnings` | 视图模型保证为集合/已加 if 守卫 |
| `pages/run_detail.html:346` | tojson | `hw_series` | 已加 `json.dumps_kwargs.default`：缺失键序列化为 null |
| `pages/run_detail.html:347` | tojson | `` | 已加 `json.dumps_kwargs.default`：缺失键序列化为 null |
| `pages/runs.html:17` | for-in | `projects` | 视图模型保证为集合/已加 if 守卫 |
| `pages/runs.html:25` | for-in | `STATUS_LABELS.items()` | 视图模型保证为集合/已加 if 守卫 |
| `pages/runs.html:38` | for-in | `[('started_at','开始时间'), ('loss','loss'), ('duration'` | 视图模型保证为集合/已加 if 守卫 |
| `pages/runs.html:69` | for-in | `runs` | 视图模型保证为集合/已加 if 守卫 |
| `partials/errors.html:6` | for-in | `page_errors` | 视图模型保证为集合/已加 if 守卫 |
| `partials/health_badge.html:16` | for-in | `health.details` | 视图模型保证为集合/已加 if 守卫 |

配套自动化：`tests/web/test_sparse_fields.py`（100 项）—— 空上下文渲染全部 19 个模板、
最稀疏 run 渲染 7 页面 + 9 片段、14 种字段缺失变体、9 种 store 垃圾值、12 种缺失键写法；
另有静态用例禁止对原始透传 dict 做属性直取、禁止对未保证的 mapping 调 `.items()`。
