# tests/server —— 最近一次完整运行记录（task-6 验收证据）

| 项 | 值 |
|---|---|
| 时间 | 2026-10-08（UTC+8） |
| 运行位置 | cpu75 上的一次性容器（**aarch64 / linux**，与部署环境同架构） |
| PostgreSQL | `PostgreSQL 16.1 (Debian 16.1-1.pgdg120+1) on aarch64-unknown-linux-gnu` |
| Python | 3.12.15（`python:3.12-slim`） |
| 测试库 | `docker run --rm -d -p 127.0.0.1:15432:5432 repo.swanlab.cn/self-hosted/postgres:16.1`（**未占 5432**，用完即删） |
| 结论 | **93 passed, 0 failed**（会话开始时从零 DROP + 跑 `migrations/001..003` 建 schema） |

## 1. 原始输出（摘要）

```
$ docker run --rm --network trainlive-testnet -v /tmp/trainlive-srv:/srv -w /srv \
    -e TRAINLIVE_TEST_DSN=postgresql://trainlive:trainlive@pgtest:5432/trainlive \
    trainlive-testenv:local python -m pytest tests/server -q

........................................................................ [ 77%]
.....................                                                    [100%]
93 passed, 1 warning in 10.31s
```

唯一 warning 来自 `starlette/testclient.py` 对 `anyio.abc.BlockingPortal` 的 DeprecationWarning（三方库，与本项目代码无关）。

## 2. 四项硬性验收用例（task-6 要求专门用例）

| 要求 | 用例 | 结果 |
|---|---|---|
| 幂等重放 | `test_ingest.py::test_idempotent_replay_does_not_duplicate`（同 `batch_id` 两次 → `duplicate=true`、行数不变、`ingest_batches` 仍 1 行） | PASSED |
| 变长卡数（禁硬编码 8） | `test_ingest.py::test_variable_card_count[4]` / `[8]`（存储、Q6、Q5 三处都按实际卡数） | PASSED |
| 归档空间闸门 | `test_archive.py::test_m1_insufficient_space_gate`（`409 insufficient_space` 且不入队、不改资产状态） | PASSED |
| 路径白名单逃逸 | `test_datasets_files.py::test_m15_whitelist_blocks_traversal_and_symlink`（`..` / 绝对路径 / 符号链接 → `403 path_not_allowed`） | PASSED |
| 契约逐字一致 | `test_store_contract.py`（**从 docs/03 §3 解析签名**后与 `store.py` 比对） | 24 PASSED |

## 3. 性能基线（同一次运行 `-s` 打印）

```
1000 条 hw.sample（8 卡/条）单批写入      1121 ms（→ 1000 行 hw_samples + 251 行 hw_rollup_1m）
Q1  全库 5001 runs, limit=50                 4 ms
Q1  project 过滤（5000 runs）                7 ms
Q2  run 详情                                 3 ms
Q3  5000 点 → 2000 点（minmax 降采样）       20 ms
```

## 4. 真实容器内 `uvicorn` 启动 + `O1 /healthz`

```
$ docker run --rm -d --name trainlive-api-smoke --network trainlive-testnet \
    -p 127.0.0.1:18001:8000 -v /tmp/trainlive-srv:/srv -w /srv/server \
    -e TRAINLIVE_DB_DSN=postgresql://trainlive:trainlive@pgtest:5432/trainlive \
    trainlive-testenv:local uvicorn app.main:app --host 0.0.0.0 --port 8000
$ curl -s -w "\nHTTP %{http_code}\n" http://127.0.0.1:18001/healthz
{"ok":true,"db":"ok","version":"0.1.0","uptime_s":0.4,"server_ts_unix_ms":1791392532029}
HTTP 200
```

启动日志：
```
INFO trainlive.main migrations applied: (up to date)
INFO:     Application startup complete.
INFO:     Uvicorn running on http://0.0.0.0:8000
```

## 5. `pages.router` 一次性注册的验证（与 web-ui 的接口）

在 `/tmp` 的副本里放一个桩 `server/app/pages.py`（定义 `router` + `/__pages_probe`），
**不动 `main.py`**，重启 uvicorn：

```
$ curl -s http://127.0.0.1:18001/__pages_probe
{"pages_router":"registered"} HTTP 200
INFO trainlive.main pages router registered (1 routes)
```

**与 web-ui 真实实现的联合验证**（web-ui 的 `server/app/pages.py` 93 KB + `web/templates/` 已在库时）：

```
$ python -m pytest tests/server -q
93 passed, 1 warning in 11.09s        ← 页面路由注册不影响任何 API 测试

$ uvicorn app.main:app  (cwd=/srv, PYTHONPATH=/srv/server)
INFO trainlive.main pages router registered (18 routes)
$ curl http://127.0.0.1:18001/healthz
{"ok":true,"db":"ok","version":"0.1.0","uptime_s":0.4,"server_ts_unix_ms":1791392693039}
$ for p in / /runs /hardware /models /datasets; do curl -o /dev/null -w "$p %{http_code}\n" ...; done
/ 200 · /runs 200 · /hardware 200 · /models 200 · /datasets 200
```

→ 服务端 + 页面 + 真实 PG 三者联调通过；`pages.py` 不存在时 API 照常启动（`try/except` + 一条 info 日志）。

## 6. 本次运行发现并修复的真实缺陷（都有对应用例）

| # | 缺陷 | 现象 | 修复 |
|---|---|---|---|
| 1 | `jsonb_set('{}', '{expected_missing,hw}', …, true)` **不会创建中间路径** | 缺口计数永远为空（`expected_missing` 丢失） | 改为显式拼装嵌套对象后写回顶层键（`bump_expected_missing`） |
| 2 | 分钟聚合 `n_samples` 用 `len(cards)` 计数 | 4 卡机一分钟只采 1 次却记 4 个样本 | 改为 `+1`（一次采样 = 一个样本） |
| 3 | `assets` 表缺 `srv_seq` | `GET /runs/{id}/incremental` 直接 500（`column "srv_seq" does not exist`） | 新增 `migrations/003_assets_srv_seq.sql` 并在写入/归档状态变更时推进游标 |
| 4 | `list_models` 的 `LIKE 'checkpoint%'` | psycopg3 报 `only '%s','%b','%t' are allowed as placeholders` | 改为参数化 `LIKE %(kind_prefix)s` |
| 5 | `Q5 bucket_s=60` 取不到值 | 聚合行存的是 `util_pct_avg/min/max`，按原始字段名取值为 `None` → 曲线空 | `_rollup_series` 支持原始字段名（取分钟均值）与 `_min/_max/_avg` |
| 6 | `M8 complete` 把字符串 error 当 dict | `TypeError: string indices must be integers` | 只有 dict 形态的 error 才转 HTTP 错误；校验失败返回 `200 + ok=false + 原因` |
| 7 | `applied` 计的是落库行数 | 一条 metrics 记录（3 个指标键）被计成 3 | 改为计**记录条数**，与 `records` 可对账 |
| 8 | `EnvelopeError` 未注册处理器 | 信封错误变成 500 | 注册异常处理器 → 400/422 + 契约错误码 |

## 7. 已裁决的语义边界（Lead 2026-10-08 同意，稍后固化进契约 §5-M1）

**归档的管理员 token 边界**：`M1 POST /archive/jobs`

| 请求 | 鉴权 | 理由 |
|---|---|---|
| `delete_source=false`（默认） | **不要求** `X-TL-Admin-Token`，由 nginx `auth_basic` 保护 | 只搬不删是可逆操作；要求 admin token 会让 UI"一键存档"直接 401 |
| `delete_source=true` | 必须 `X-TL-Admin-Token` **且** `confirm_run_name == run_name` | 删除源目录是**唯一不可逆动作**，需管理员 + 二次确认；执行前必须作业已 `done` |

代码位置：`server/app/api/archive.py` 的 `create_archive_job()` docstring；
用例：`test_archive.py::test_m1_delete_source_requires_confirmation`（无 token → 401；有 token 但未确认 → 400）。

**硬件通道的新鲜度语义（F3 v1.1 落地）**：`Q6 /runs/{id}/hw/latest`、`Q9 incremental.hw_latest`、
`Q13 /nodes/hw/latest` 三个端点都返回**字段级时间**，不是统一采样时间戳：

| 字段 | 含义 |
|---|---|
| `cards[].field_ts` | 每卡每字段的最后观测时刻（`*_unix_ms`） |
| `field_age_s` | `{card_id: {field: age_s}}` |
| `freshness` | `{metric: {age_s, ts_unix_ms, cards}}` —— **按指标族取最坏（最旧）值**，UI 直接显示"利用率 12 s 前 / HBM 带宽 8 min 前" |

用例：`test_ingest.py::test_field_level_freshness_per_channel`、`test_q6_q9_q13_expose_per_field_freshness`。

---

## 8. v1.3 归档通道与新鲜度落地（2026-10-08 追加，**99 passed**）

```
$ python -m pytest tests/server -q
99 passed, 1 warning in 11.38s

tests/server/test_archive.py::test_v13_lease_endpoint_atomic_and_resume PASSED
tests/server/test_archive.py::test_v13_link_to_restores_hardlink PASSED
tests/server/test_archive.py::test_v13_probe_is_non_destructive PASSED
tests/server/test_archive.py::test_v13_offset_mismatch_returns_409 PASSED
tests/server/test_ops_retention.py::test_o6_defers_deletion_until_rollup_exists PASSED
tests/server/test_query.py::test_q6_q9_q13_expose_per_field_freshness PASSED
```

| v1.3 要求 | 实现 | 证据（用例断言） |
|---|---|---|
| ① `link_to=<relpath>` 还原硬链接 | `Q.link_job_file()`：源必须已在本 job 内定稿、两侧路径都过 `realpath` 前缀校验、`os.link()`；空体才允许；重复调用幂等（`already=true`） | `st_ino` 相等、`st_nlink == 2`、`bytes_transferred == 0`、`files_done` 累加；源不存在 → 404、`../../etc/passwd` → 403、带体 → 400 |
| ② `probe=1` 非破坏性 | `Q.probe_job_file()`：只 `stat`，**不打开文件**；空体且无 `link_to` 也走探针 | 探测后 `.part` 字节数与内容不变；定稿后 `done=true` |
| ③ 偏移不匹配 409 | `Q.upload_job_chunk()`：`offset ∉ {0, 当前字节数}` → `409 offset_mismatch` + `detail.expected_offset` | 错偏移后 `.part` 内容逐字节不变；正确偏移可继续追加 |
| ④ `POST /archive/lease` | `Q.lease_archive_job()` + `api/archive.py`：`require_node`（Bearer）、`FOR UPDATE SKIP LOCKED`、`resume.files[{relpath,bytes_done,done}]`、无作业 `{"job":null}` | 无 token 401、node 不符 403、第二次领取 `job=null`、租约过期后续领同一作业且 `bytes_done=10`、`attempts=2` |
| ⑤ 字段级新鲜度（F3 v1.1） | `Q._freshness_summary()`；Q6/Q9/Q13 均返回 `cards[].field_ts`、`field_age_s`、`freshness{metric:{age_s,ts_unix_ms,cards}}` | T1/T2 交错场景：`power_watts` 的 ts 早于 `util_pct`，`freshness` 按指标族取最坏值 |

**应用层豁免说明**：`main.py` 顶部注释列出了需要 nginx 豁免 basic auth 的 6 条节点侧路径
（lease / files / finalize / progress / complete / blobs）——应用层对它们一律 `require_node`。
`GET /capabilities` 新增 `archive.lease_endpoint`、`archive.link_to`、`archive.probe` 供部署与验证方发现。

## 9. 保留策略的额外安全性质（负载演练发现，已在 tests/server 固化）

`run_retention` 现在保证两条性质（用例 `test_o6_defers_deletion_until_rollup_exists`）：

1. **先补聚合再删原始**：删除前确保对应分钟桶已有 `hw_rollup_1m`（补齐按
   `max_backfill_buckets` 限量，默认 5000，可用 O6 的 `max_backfill_buckets` 调整）；
2. **只删"已有聚合的桶"**：`DELETE ... WHERE EXISTS (rollup)`；预算用完时旧样本
   **留到下一次清理**（返回 `deferred_buckets`），绝不先删后补。

> 动机：旧实现是"先删原始、再为缺失桶补聚合"，一旦中途失败或预算不足就会**永久丢失历史**。

---

## 10. 响应形状稳定性（真机两次 500 的根因，**109 passed**）

真机实测：`/runs` 页面 500 —— `jinja2 UndefinedError: 'dict object' has no attribute 'parse_miss_total'`。
最小 run（只上报 1 批、无 hw、无 finish，正是首次冒烟的真实状态）返回的 `counters` 只有
`{batches_total, records_applied}`，`health` 是 `null` —— **字段时有时无 = 前端必崩**。

### 10.1 Q1 现在的实际返回（同一最小 run，实测样本）

```json
{
  "run_id": "a40e2b78-…", "status": "running",
  "duration_s": 0.013,          // running 时 = now - started（恒为数值）
  "eta_s": 0.0,                 // 列表页不逐 run 算 ETA，恒为数值（详情页给精确值）
  "latest_util_pct": null,      // 无 hw → null（UI 显示 —，**不是 0**）
  "counters": {
    "batches_total": 1, "records_applied": 1,
    "expected_missing": {},     // 恒为 dict（按 stream）
    "missing_total": 0, "dropped_total": 0, "parse_miss_total": 0
  },
  "health": {"label": "ok", "missing_total": 0, "dropped_total": 0,
             "parse_miss_total": 0, "lost": 0, "loss_ratio": 0.0}
}
```

### 10.2 落实范围（凡被模板 `| fmt_*` 消费的字段都不得缺失/为 null）

| 端点 | 保证 |
|---|---|
| **Q1/Q2** | `counters` 恒含 `expected_missing`(dict)/`missing_total`/`dropped_total`/`parse_miss_total`/`records_applied`/`batches_total`（缺失补 0；`dropped_total` 兼容客户端的 `records_dropped_total`）；`health` 恒为对象（`ok`/`warn`/`bad` + `missing_total`/`lost`/`loss_ratio`，无数据 → ok+0）；`duration_s`/`eta_s` 恒为数值 |
| **Q9** | `run.counters` 用**同一份归一逻辑**（此前是原始 JSONB，同样会缺键） |
| **Q10** | `step`/`size_bytes`/`unique_bytes`/`file_count`/`largest_file_bytes` 恒为 int/float；新增展平字段 `shard_count`/`shard_expected`/`checkpointed_iteration`/`complete`（模板 `asset_table.html` 直接取） |
| **Q12** | `npu_count` 恒为 int；`avg_util_pct`/`avg_hbm_pct` 恒为数值（+`has_hw` 区分"真 0"与"没数据"）；`disk.{free_bytes,total_bytes}`、`host.{cpu_util_pct,mem_used_pct,...}` 恒存在 |
| **Q13** | 同上（`avg_util_pct`/`avg_hbm_pct` 恒为数值，另带 `freshness` 字段级新鲜度） |
| **M2/M3/M9** | 作业行 `bytes_done/bytes_total/rate_bps/eta_s/files_done/files_total/unique_bytes` 恒为 int，`pct`/`dedup_ratio` 恒为 float，`asset_name`/`current_file` 恒为 str |

> 语义边界：**"未知"仍用 `null`（如 `latest_util_pct`、`disk.free_bytes`），但键必须存在**；
> 只有被 `| fmt_*` 直接渲染、且 0 有自然含义（未开始/未上报计数）的字段才补 0，并额外给
> `has_hw` / `freshness` 让 UI 能区分"真 0"与"没数据"。

### 10.3 新增回归测试

`tests/server/test_shape_stability.py`（7 个用例）：最小 run 的 Q1/Q2 形状、有缺口+丢弃时的
counters/health 升级、Q10 资产（含"可选字段全缺"的最小资产）、M1/M2/M3 作业行、Q12/Q13
**无 hw 节点**、Q6/Q9 无 hw 时形状。

```
$ python -m pytest tests/server -q
109 passed, 1 warning in 5.27s
```

---

## 11. 其余契约落地确认（真机 E2E 反馈）

| 项 | 状态 |
|---|---|
| `GET /api/v1/capabilities` 取不到（节点侧 401） | ✅ 已加 `Depends(require_node)`（实测：无 Bearer → **401**，带节点 token → **200**）；返回里新增 `node_id`。nginx 侧需 `location = /api/v1/capabilities { auth_basic off; }`（cpu75-infra） |
| `run.finish` 因客户端漏 `record_id` 被拒 | ✅ 服务端行为**正确，不放宽**。新增 `test_every_record_type_requires_record_base_fields`：**9/9 种记录类型**逐一对 `record_id`/`seq`/`ts`/`ts_unix_ms`/`mono_ns` 做缺失断言（防止将来为"兼容"放宽） |
| `hints` 的 T1 间隔 15 s | ✅ 保留（`TRAINLIVE_HINT_HW_INTERVAL_S`，默认 15），真机已验证生效 |
| `latest_util_pct`（列表页卡利用率） | ✅ 已加，且与 Q13 的 `avg_util_pct` **同一实现**（`avg_util_from_cards`）；无 hw 时为 `null` |

> M1 的 `delete_source` 管理员边界见 §7；字段级新鲜度（F3 v1.1）见 §8。


---

## 12. 容量修正与连接池默认值（配合 task-12，2026-10-08）

**实测单行边际成本**（`tests/load/measure_row_sizes.py`，含全部索引）：

| 对象 | 实测 | 设计估算（docs/02 §8.2） |
|---|---|---|
| `hw_samples`（8 卡 JSONB + `field_ts`） | **525 B/行** | 819 B |
| `metric_points`（窄表一行） | **364 B/行** | 200 B |
| `hw_rollup_1m` | **328 B/行** | 563 B |

**推算（3 节点、T1=5 s/T2=12 s/T3=600 s、step=45 s、7 指标）≈ 8.7 GiB/年**，
比 docs/02 §8 的 ~1.1 GiB **高约 8×**，主因是 F3 v1.1 三级通道把采样条数从 5,760 → **24,624 条/天/节点**。
根盘 106 GB 仍够十余年。

> ⚠️ **运维提示**：**`metric_points` 永久层 5.1 GiB/年将成为最大项，建议 2–3 年后复评保留策略**
> （它是"只增不减"的表；硬件层已有 90 天 + 分钟聚合阶梯）。

**连接池默认值**：`TRAINLIVE_POOL_MAX` **8 → 16**（Lead 批准）。
依据：负载演练中池上限 8 + 嵌套取连接导致 10 并发 Q9 全部等到 10 s 超时（p50 **10,028 ms**）；
修复嵌套后 p50 **11 ms**，翻倍池只是留余量（4 worker × 16 = 64 < PG 默认 `max_connections=100`）。

---

## 13. 运行记录清理工具 `tlive-admin`（交付前清库 / 运维复用，**116 passed**）

| 文件 | 归属 | 作用 |
|---|---|---|
| `server/app/admin.py` | server-core | 清理逻辑（可选 dry-run、级联、审计报告） |
| `server/app/tlive_admin.py` | server-core | CLI（`runs list` / `runs purge`） |
| `tools/tlive-admin` | 薄壳（实现仍在 server-core） | 宿主/容器通用入口 |
| `tests/server/test_admin_purge.py` | server-core | 7 个用例（级联完整性 / 安全闸门 / CLI 退出码 / 数据集解绑） |

**生产用法**（容器里已有 DSN 与依赖，无需暴露密码）：

```bash
# 0) 先让所有写者停下（客户端 sidecar / 归档 agent），否则在跑的 run 会被继续写入
ssh cpu75 'cd /home/liangzhu/trainlive-prod && docker compose build api && docker compose up -d api'
ssh cpu75 'docker exec trainlive-api python -m app.tlive_admin runs list --limit 100'
ssh cpu75 'docker exec trainlive-api python -m app.tlive_admin runs purge \
    --project e2e --project lead-smoke --project q69 --project cp0-real-e2e --project dbg \
    --before 2026-10-08T00:00:00+08:00 --dry-run'
ssh cpu75 'docker exec trainlive-api python -m app.tlive_admin runs purge \
    --project e2e --project lead-smoke --project q69 --project cp0-real-e2e --project dbg \
    --before 2026-10-08T00:00:00+08:00 --apply --confirm-purge-runs'
```

**安全语义**

| 规则 | 行为 |
|---|---|
| 默认 dry-run | 不加 `--apply` 一行都不删（dry-run 连事务都不提交） |
| 真删双条件 | 必须 `--apply` **且** `--confirm-purge-runs`，否则退出码 **3** + 明确原因 |
| 至少一个过滤 | `--project` / `--run-id` / `--before` 三者至少一个，**禁止无过滤清库** |
| 命中全部 run | 只加警告（"命中了库里全部 N 个 run，请再确认"），不阻断 |
| 进行中的归档作业 | **默认拒绝**（列出 job_id/state），`--force-with-jobs` 才一并删并打警告 |
| 数据集 | **只解绑**（`datasets.run_id = NULL`），不删条目（数据集是独立登记表） |
| 审计 | 输出每个 run 的行数明细 + 删除行数 + **删除前后全表行数对比**；`--json` 可机读 |

**级联覆盖**（`RUN_SCOPED_TABLES`，按依赖顺序显式删除）

`archive_jobs → assets → metric_points → hw_samples → hw_rollup_1m → events → sys_snapshots
→ ingest_batches → client_sessions → blobs → runs`

> 其中 `hw_rollup_1m` / `ingest_batches` / `client_sessions` / `blobs` **没有外键**，
> 只依赖 `ON DELETE CASCADE` 会留下孤儿行 —— 这正是本工具显式删除 + 孤儿断言的由来
> （`_assert_no_orphans()` 对 10 张表逐一断言为 0）。

**实测输出（dry-run，测试库）**

```
== 运行记录清理 · DRY-RUN（未做任何修改） ==
过滤条件: projects=e2e-acceptance,dbg-shape; before=2026-10-07T16:00:00.000+00:00
命中 run: 3 个
  a9e4afad… proj-81e4f3/cr-ff639e48 [running] step=10/10 metrics=3 hw=0 events=0 assets=0 jobs=0
删除/解绑行数: （全 0）
表行数对比（前 → 后）: archive_jobs 12 → 12 … runs 5075 → 5075
dry-run：未做任何修改
```

CLI 拒绝示例（无过滤条件）：

```
$ python -m app.tlive_admin runs purge --apply --confirm-purge-runs
[tlive-admin] 拒绝执行: 必须至少给一个过滤条件（--project / --run-id / --before），不允许无过滤清库
exit=3
```

---

## 14. 环境隔离清单（交付前核对，含实测证据）

我的负载/测试环境与生产**完全隔离**，且从不使用 host 网络或 `10.26.15.x` 侧映射：

| 项 | 值 | 隔离性说明 |
|---|---|---|
| 容器 | `trainlive-pgtest`（`repo.swanlab.cn/self-hosted/postgres:16.1`） | 一次性容器，名字唯一、易辨认 |
| 端口映射 | **`127.0.0.1:15432 -> 5432/tcp`** | **只绑 loopback**；不经任何 `10.26.15.x`；**不占 5432**（生产 PG 在容器网络内，无宿主发布） |
| 网络 | `trainlive-testnet`（bridge，`scope=local`，`172.30.0.2/16`） | 自建；与 cpu75 现有项目网段（172.18–172.28）**无重叠** |
| 测试镜像 | `trainlive-testenv:local` | 只含 `fastapi/pytest/httpx` 等测试依赖，不含任何生产凭据 |
| 曾用端口 | `127.0.0.1:18001`（uvicorn 冒烟） | 同样只绑 loopback；容器 `--rm` 已删，端口已释放 |
| **未做** | 无 `--network host`；无 `10.26.15.x` 端口映射；无 60722/NodePort 相关操作；未触碰 k8s 与任何现有容器/网络/卷 | |

**实测证据**（2026-10-08 01:41）：

```
$ docker ps --filter name=trainlive-pgtest --format '{{.Names}} | {{.Ports}} | {{.Networks}}'
trainlive-pgtest | 127.0.0.1:15432->5432/tcp | trainlive-testnet

$ docker network inspect trainlive-testnet --format '{{range .Containers}}{{.Name}} {{.IPv4Address}}{{end}}'
trainlive-pgtest 172.30.0.2/16          # bridge / scope=local

$ ss -tln | grep -E ':15432|:18001|:60722'
LISTEN 0 4096 127.0.0.1:15432 0.0.0.0:*     # 仅 loopback
                                            # 18001/60722 无监听（60722 不在 cpu75 宿主的 docker 层）

$ sudo -n iptables -t nat -L DOCKER -n | grep -c '10.26.15'
0                                            # docker NAT 规则里 0 条 10.26.15.x
```

**结论（针对"01:39 前后 `10.26.15.52:60722` 被转发到 cpu75 宿主"）**：与本测试环境**无关**——
本环境唯一的宿主端口是 loopback 上的 15432/18001，既不做 SNAT/DNAT，也不接触 `10.26.15.x` 或 60722。
该现象更符合 **k8s NodePort/校园 NAT 侧的瞬时串流**（正好印证 F1/R2 的"节点身份/网络不可靠"判断）。
另注：我的两个容器都用**独立 PG 实例**，与生产 `trainlive-postgres` 不共库，`tlive-admin runs purge` 不会看到也不会影响我的数据，反之亦然。

---

## 15. 直插最小列集（`srv_seq` 默认值，migrations/005）

verifier 被 `hw_samples.srv_seq NOT NULL 且无默认值`绊到 → 已加 `005_srv_seq_defaults.sql`：
`hw_samples` / `metric_points` / `events` / `assets` 的 `srv_seq` 均 `SET DEFAULT nextval('record_seq')`
（并回填 `assets.srv_seq IS NULL` 的旧行）。显式传值的 ingest 路径不受影响（显式优先于 DEFAULT）。

| 表 | 直插**最小列集** | 默认值兜底 |
|---|---|---|
| `hw_samples` | `run_id, node_id, sample_seq, ts_ms, cards` | `srv_seq`←序列、`interval_s`=15、`partial`=false、`host`=`{}`；`raw_ts_ms`/`sample_duration_ms`/`field_freshness` 为 NULL |
| `metric_points` | `run_id, stream, step, metric, value, seq, ts_ms` | `srv_seq`←序列 |
| `events` | `run_id, event_id, kind, ts_ms, seq` | `srv_seq`←序列、`severity`='info'、`payload`=`{}` |
| `assets` | `asset_id, run_id, node_id, kind, name, path, location, size_bytes, created_at_ms` | `srv_seq`←序列 |

```sql
-- 示例：直插一行最小 hw_samples（无需 srv_seq）
INSERT INTO hw_samples (run_id, node_id, sample_seq, ts_ms, cards)
VALUES ('<run_id>', 'cp0', 1, extract(epoch from now())*1000,
        '[{"card_id":0,"util_pct":88.0}]'::jsonb);
```

**测试**：`tests/server/test_schema_defaults.py`（7 用例）——4 张表最小列集直插成功、默认值语义断言、
直插行能被 Q6/Q9/Q1 读出、`information_schema` 断言 `srv_seq` 默认值存在（防止将来新增内部列又忘默认值）、
跨表序列单调。**全套 123 passed**。

> ⚠️ 生产生效前提：`005` 会在 api 容器下次启动时由 `TRAINLIVE_AUTO_MIGRATE=1` 自动应用
> （需先 `docker compose build api && up -d api`）。

---

## 16. 客户端 ↔ 服务端记录类型全量对拍（9/9，**127 passed**）

契约两端分居两个包（`client/trainlive/records.py` 与 `server/app/models/records.py`），
任何一侧改字段都可能悄悄漂移。新增常驻用例 `tests/server/test_client_contract_crosscheck.py`：
**直接调用客户端真实 builder**（不是手写样本），把产出交给服务端校验器与真实 API。

| 用例 | 断言 | 结果 |
|---|---|---|
| `test_client_builders_pass_server_validators` | 客户端产出的 **9 种记录**全部通过 `validate_envelope`，`rejected == []`；且类型集合与 `_VALIDATORS` 一致 | ✅ |
| `test_client_envelope_shape_matches_server_contract` | 客户端 `envelope()` 的信封字段齐全且通过校验（schema_version/stream/seq 区间/client…） | ✅ |
| `test_all_record_types_accepted_by_live_api` | 经真实 API：`rejected == []`，`applied` 覆盖 **7 种可批量类型**（heartbeat/metrics/event/hw.sample/sys.snapshot/asset.register/dataset.register），`run.register` 与 `run.finish` 分别经 A2/A6 | ✅ |
| `test_client_flow_with_degraded_fields_is_accepted` | 降级场景（F3 慢层未采到 → 卡字段全 `null` + `partial=true`；F7 无 val）也被接受，且 `avg_util_pct == None`（**不用 0 冒充**） | ✅ |

实测细节：`expected_missing == {}`（无缺口）、`latest_hw.card_count == 8`、资产与数据集条目都落库可查。
> 过程中唯一一次"红灯"是我自己的用例把首批 `seq_lo` 写成 2 —— 服务端**正确地**报了 1 条缺口；
> 说明缺口检测在真实客户端数据上同样有效（改成每流从 1 开始后归零）。

---

## 17. 时钟校正信息的持久化（migrations/006，**134 passed**）

**结论（回答 Lead 的确认）**：此前 **没有**持久化 `clock.*` —— 只存了"校正后/原始"两个时间戳，
`rtt_ms`/`skew_warn` 与"报了什么 vs 用了什么"都随信封一起丢了。已补：

| 层 | 存了什么 | 可读接口 |
|---|---|---|
| 批次级（新增 5 列） | `ingest_batches.clock_offset_ms` / `clock_rtt_ms` / `clock_skew_warn` / `clock_synced_at_ms` / **`clock_offset_applied`** | `GET /api/v1/runs/{id}` 的 `clock` 段；`GET /api/v1/runs/{id}/clock?history=true` 的 `batches[]` |
| 行级（已有） | `ts_ms`（已校正）与 `raw_ts_ms`（原始）→ `offset = ts_ms - raw_ts_ms` 可逐行反推 | Q3/Q4/Q5 的 `ts_unix_ms` 与库内 `raw_ts_ms` |

语义：`clock_offset_applied=false` 表示上报的 `|offset| > 600 s`（`CLOCK_OFFSET_LIMIT_MS`）
**未被采纳**（时间戳不校正），但**原始上报值仍然留档** —— 便于区分"数据问题"与"时钟问题"。
`capabilities.features` 新增 `clock.provenance`；`store.get_run_clock()` 已追加（web-ui 可直接用）。

**实测样本**（注入 cp0-recon 实测值：固定慢 7288 ms、rtt 20 ms、skew_warn）：

```json
GET /api/v1/runs/{id}  →  "clock": {
  "batches": 1, "reported_batches": 1,
  "offset_ms": 7288.0, "offset_min_ms": 7288.0, "offset_max_ms": 7288.0, "offset_avg_ms": 7288.0,
  "rtt_ms": 20.0, "rtt_max_ms": 20.0,
  "skew_warn": true, "any_skew_warn": true,
  "offset_applied": true, "any_offset_ignored": false,
  "synced_at_unix_ms": 1791397463214, "reported_at_unix_ms": 1791397463215,
  "note": "行级时间戳已按 offset 校正（ts_ms = raw_ts_ms + offset_ms）；|offset| > 600 s 时不采纳并记 offset_applied=false"
}

GET /api/v1/runs/{id}/clock?history=true  →  "batches": [{
  "batch_id": "d8914fa0-…", "node_id": "cp0-f11bb6", "session_id": "s-1", "stream": "train",
  "offset_ms": 7288.0, "rtt_ms": 20.0, "skew_warn": true, "offset_applied": true,
  "n_applied": 1, "n_rejected": 0, "received_at_unix_ms": 1791397463215 }]
```

**用例**（`tests/server/test_clock_provenance.py`，7 个）：5 个字段逐列落库断言、行级 `ts_ms - raw_ts_ms`
反推等于上报值（实测 7288）、Q2 概览、`/clock?history=true` 明细、**老客户端不带 clock 时形状稳定**
（`offset_ms=null` + 说明文字，不伪造 0）、异常 offset 留档但不采纳、
多节点（0 ms 与 7288 ms）各自独立不互相污染。

> **二期"多节点时间对齐"前置条件已就绪**：历史数据里能查到每个 run 每个批次的 offset/rtt/是否采纳，
> 且行级时间戳可反推原始值，因此校正策略可以事后回溯验证，不需要重放数据。
