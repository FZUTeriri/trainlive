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
