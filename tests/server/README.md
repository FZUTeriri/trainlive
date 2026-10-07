# tests/server —— 服务端测试（**必须连真实 PostgreSQL**）

> 为什么不能用 SQLite：本项目大量依赖 PG 语义 —— `ON CONFLICT ... WHERE` 的条件更新（指标 LWW）、
> `JSONB` 的 `jsonb_set` / `||` / `->>`、`FOR UPDATE SKIP LOCKED`（归档作业 lease）、
> 部分唯一索引（同一资产只允许一个未完成作业）。SQLite 会把这些差异**静默吞掉**，
> 让 bug 跑到生产才暴露。因此测试库必须是真 PG 16。

---

## 1. 最快跑法（cpu75 上的一次性容器，与验收一致）

```bash
# ① 起一次性 PG（端口 15432，仅绑 127.0.0.1；绝不占用 5432 上已有的 swanlab/mlflow PG）
ssh cpu75 'docker network create trainlive-testnet 2>/dev/null;
  docker run --rm -d --name trainlive-pgtest --network trainlive-testnet \
    --network-alias pgtest \
    -e POSTGRES_USER=trainlive -e POSTGRES_PASSWORD=trainlive -e POSTGRES_DB=trainlive \
    -p 127.0.0.1:15432:5432 repo.swanlab.cn/self-hosted/postgres:16.1'

# ② 准备测试镜像（一次性，之后跑测试都是秒级）
scp -r trainlive cpu75:/tmp/trainlive-srv          # 或在 cpu75 上 git clone
ssh cpu75 'cd /tmp/trainlive-srv && cat > Dockerfile.test <<EOF
FROM python:3.12-slim
COPY server/requirements.txt /tmp/req-server.txt
COPY tests/server/requirements-test.txt /tmp/req-test.txt
RUN pip install --no-cache-dir -r /tmp/req-server.txt -r /tmp/req-test.txt
WORKDIR /srv
EOF
docker build -t trainlive-testenv:local -f Dockerfile.test .'

# ③ 跑测试
ssh cpu75 'docker run --rm --network trainlive-testnet -v /tmp/trainlive-srv:/srv -w /srv \
  -e TRAINLIVE_TEST_DSN=postgresql://trainlive:trainlive@pgtest:5432/trainlive \
  trainlive-testenv:local python -m pytest tests/server -q'

# ④ 收工清理（容器 + 网络 + 镜像）
ssh cpu75 'docker rm -f trainlive-pgtest; docker network rm trainlive-testnet; \
  docker rmi trainlive-testenv:local'
```

## 2. 已有 PG 时（任意机器）

```bash
export TRAINLIVE_TEST_DSN='postgresql://user:pw@host:5432/dbname'
python -m pytest tests/server -q
```

⚠️ **`conftest.py` 会在会话开始时 `DROP TABLE` 本项目全部表再重建**（表名是白名单硬编码的，
不会碰同库里的其它对象）。**不要把它指向任何有真实数据的库。**

## 3. 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `TRAINLIVE_TEST_DSN` | `postgresql://trainlive:trainlive@127.0.0.1:15432/trainlive` | 测试库；必须可达 |
| `TRAINLIVE_ADMIN_TOKEN` | `test-admin-token` | O3/O4/O6 与破坏性归档动作的管理员 token |
| `TRAINLIVE_AUTO_MIGRATE` | `1` | 启动时跑 `server/migrations/*.sql` |

其余（归档根、预览白名单、空间闸门）由各测试用 `monkeypatch.setenv` 覆盖到 `tmp_path`。

## 4. 测试清单与覆盖点

| 文件 | 覆盖 |
|---|---|
| `test_ingest.py` | A1–A8：信封校验（400/422/413）、**gzip 请求体**、**幂等重放**（`batch_id` 二次 → `duplicate=true` 且行数不变）、LWW(seq)、**`rejected[]` 部分失败**、**时钟 offset 校正**（含异常 offset 忽略）、缺口计数、**变长卡数 4/8**、F3 字段级新鲜度（null 不覆盖、各字段各自 ts）、心跳/结束、A4 冷启动 provisional run、F1 身份冲突告警、**F13 completeness** 落库 + 归档闸门、**F14 key_params 回填**、blob 去重、数据集幂等 |
| `test_query.py` | Q1–Q15：游标分页不重复、过滤、4 种降采样（none/minmax/lttb 保尖峰）、CSV 导出、**F7 无 val 数据不造假**、硬件曲线/跨卡聚合/缺口、60 s 分钟聚合、Q7 系统快照 + 节点、**Q9 增量只回新点**、统计 |
| `test_archive.py` | M1–M10：幂等建单、**F6 空间闸门 409**、目标根白名单 403、`delete_source` 二次确认、lease 原子领取（SKIP LOCKED）、分块上传 + 断点 + finalize、**服务端独立复核**（不符 → failed）、**relpath 穿越 403**、cancel/retry、容量水位 |
| `test_datasets_files.py` | M11–M16：登记幂等、文件清单、**M15 路径白名单（`..`、绝对路径、符号链接逃逸 → 403）**、预览分页、纯文本返回（不做高亮） |
| `test_ops_retention.py` | O1–O6：`/healthz`、capabilities、节点 token 只返回一次、轮换后旧 token 立即失效、**保留策略**（90 天清理 + 分钟聚合永久） |
| `test_store_contract.py` | **从 `docs/03 §3` 解析函数签名**并与 `server/app/store.py` 逐字比对（名称/顺序/关键字限定/默认值）——web-ui 的接口守卫 |
| `test_perf.py` | 单批 1000 条 hw.sample 写入耗时、5000 run 下 Q1/Q2 响应、5000 点曲线的 minmax 降采样 |

## 5. 性能基线（2026-10-08 实测，cpu75 / PG 16.1 容器）

```
1000 条 hw.sample（8 卡/条）单批写入       1046 ms   （→ 1000 行 hw_samples + 250 行 hw_rollup_1m）
Q1  全库 5001 runs, limit=50                  4 ms
Q1  project 过滤（5000 runs）                 7 ms
Q2  run 详情                                  3 ms
Q3  5000 点 → 2000 点（minmax 降采样）        19 ms
```

## 6. 加用例

- 公共夹具与工厂函数都在 `conftest.py`（`new_node` / `register_run` / `envelope` / `hw_record` / `asset_record` …）。
- 每个用例必须自己造节点与 run（`new_node` 生成随机 `node_id`），不要假设库是空的 —— 会话内多个用例共享同一个库。
- 断言"全局计数"（如 `SELECT count(*) FROM archive_jobs`）时要按 `asset_id` / `run_id` 过滤，
  否则会与同会话其它用例互相污染。
