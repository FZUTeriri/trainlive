# tests/load —— 负载与保留策略演练

> 回答一个上线前必须回答的问题：**3 个节点的真实上报节奏 + 10 个浏览器同时看页面，
> 服务端会不会被拖垮？90 天清理会不会把数据删错？**
> 结论见 [RESULTS.md](RESULTS.md)（含原始数字与环境清理证据）。

## 前置：一次性 PG（cpu75，**绝不占 5432**）

```bash
ssh cpu75 'docker network create trainlive-testnet 2>/dev/null;
  docker run --rm -d --name trainlive-pgtest --network trainlive-testnet \
    --network-alias pgtest \
    -e POSTGRES_USER=trainlive -e POSTGRES_PASSWORD=trainlive -e POSTGRES_DB=trainlive \
    -p 127.0.0.1:15432:5432 repo.swanlab.cn/self-hosted/postgres:16.1'
```

## 跑法（容器内，网络里能解析 `pgtest`）

```bash
# 仓库同步到 cpu75:/tmp/trainlive-srv（或直接在 cpu75 上 clone），然后：
ssh cpu75 'cd /tmp/trainlive-srv && docker build -t trainlive-testenv:local -f Dockerfile.test .'

# 全部演练（写入+并发读 → 长训 → 保留清理），结果 JSON 落到 /tmp/load-results
ssh cpu75 'docker run --rm --network trainlive-testnet -v /tmp/trainlive-srv:/srv \
  -v /tmp/load-results:/tmp/load-results -w /srv \
  -e TRAINLIVE_TEST_DSN=postgresql://trainlive:trainlive@pgtest:5432/trainlive \
  -e TRAINLIVE_ADMIN_TOKEN=load-admin-token \
  trainlive-testenv:local python tests/load/run_all.py --out-dir /tmp/load-results'
```

单个演练也可以单独跑（参数见 `python tests/load/<script> --help`）：

| 脚本 | 演练 | 关键参数 |
|---|---|---|
| `drill_write_read.py` | 1+2：3 节点三级通道持续写入 + 10×Q9 增量轮询 + 2×大曲线（**同时进行**），并先测一轮纯读基线 | `--factor`（时间加速倍数，默认 100）、`--hours`（等价真实小时数，默认 2）、`--reader-interval` |
| `drill_longrun.py` | 4：5000 step × 7 指标 × 8 卡；Q3 全量 vs minmax 极值保真、Q9 增量续订、Q5/Q2 响应 | `--steps`、`--hw-samples` |
| `drill_retention.py` | 3：120 天原始数据 → O6 分轮清理 → 90 天边界 + **24 个分钟桶抽样比对**（含 `VACUUM FULL` 可回收量） | `--bulk-days`、`--bulk-per-day`、`--fidelity-buckets` |
| `probe_concurrency.py` | **根因分析**：单端点并发探针（`q9`/`q3`/`mixed`/`ingest`），并打印服务端慢请求 / 连接池等待 / 嵌套取连接日志 | `--case`、`--threads`、`--interval`、`--seconds` |
| `measure_row_sizes.py` | 单行边际存储成本（插入 N 行测 `pg_total_relation_size` 增量）**+ 容量推算**（每节点/天 → 3 节点/年） | `--hw-rows`、`--metric-rows`、`--rollup-rows` |

所有 drill 都接受 `--workers`（默认 **4**，与 docs/01 的生产配置一致）与 `--factor`（默认 100）。
`run_all.py` 会依次跑 write_read → longrun → retention 并汇总 JSON。

## 方法学（为什么这些数字可信）

1. **真实 uvicorn 子进程 + 真实 HTTP**：不用 `TestClient`（它在同进程里跑 portal，
   测不出连接池/线程池/真实 TCP 行为）。客户端是 `httpx` 连接池，走 `127.0.0.1`。
2. **时间加速**：真实节奏 T1=5 s / T2=12 s / T3=600 s / step=45 s，按 `--factor` 压缩；
   报告里给出**换算后的真实速率**（`records_per_second_real_equivalent`），
   避免"把加速后的高负载误读成真实负载"。
3. **上报语义按契约实现**：三级通道各自只覆盖自己的字段，其余为 `None`（服务端按
   F3 的"字段级最后已知值"合并）；批策略按客户端一致（hw 8 条或 0.5 s、metrics 20 条或 2 s）。
4. **读基线 vs 并发读**：同一批读线程先在**无写入**下跑一轮（baseline），
   再在写入进行中按真实 UI 节奏跑（concurrent），两组 P95/P99 直接对比。
5. **PG 观测**：`pg_locks`（未授予锁）、`pg_stat_activity`（Lock 等待）、
   `pg_stat_database`（死锁/回滚）、`pg_database_size` / `pg_stat_user_tables`（增长与增删计数），
   0.25 s 采样一次。

## 只跑"根因分析"（出问题时先跑它）

```bash
ssh cpu75 'docker run --rm --network trainlive-testnet -v /tmp/trainlive-srv:/srv -w /srv \
  -e TRAINLIVE_TEST_DSN=postgresql://trainlive:trainlive@pgtest:5432/trainlive \
  -e TRAINLIVE_ADMIN_TOKEN=load-admin-token \
  trainlive-testenv:local python tests/load/probe_concurrency.py --case q9 --threads 10 --seconds 15'
```

输出里 `server_slow_log` 会直接告诉你三件事之一：**慢请求**（哪个端点）、**连接池等待**
（池太小或有人长占连接）、**嵌套取连接**（并发下会锁死池，必须改成 `queries._use(cur)`）。

## 清理

```bash
ssh cpu75 'docker rm -f trainlive-pgtest; docker network rm trainlive-testnet; \
  docker rmi trainlive-testenv:local; \
  docker run --rm -v /tmp:/hosttmp alpine:3.20 rm -rf /hosttmp/trainlive-srv /tmp/load-results'
```
