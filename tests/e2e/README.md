# tests/e2e —— trainlive 独立对抗式验证（verifier 所有）

> **本目录不写任何产品代码。** 所有脚本都是 verifier 自写的验证工具，
> 不复用实现方的测试（否则就是拿被测物验证被测物）。
> 写范围：`tests/e2e/**`、`docs/05-acceptance.md`。

## 0. 快速开始

```bash
cd /Users/zliang/training-live/trainlive

python3 tests/e2e/run_all.py --list        # 列出 16 个验收项
python3 tests/e2e/run_all.py               # 全跑，输出状态表 + 机读结果
python3 tests/e2e/run_all.py 01 04 16      # 只跑指定项

# 单项
python3 tests/e2e/test_01_contract.py
python3 -m unittest tests.e2e.test_01_contract -v     # 需要 tests/ 有 __init__.py 时才可用

# 契约比对器（独立工具）
python3 tests/e2e/lib/contract_diff.py --json tests/e2e/artifacts/item1-contract-diff.json
```

**零第三方依赖**：本目录只用 Python 标准库，`python3`（3.11+）直接可跑，无需 pip 安装。
`pytest` 可选（测试写成 `unittest.TestCase`，两者都能收集）。

## 1. 产物

| 路径 | 内容 |
|---|---|
| `artifacts/run-all.txt` | 全量原始输出（报告引用的证据） |
| `artifacts/results.json` | 每项状态机读结果（通过/未通过/未验证） |
| `artifacts/item*-*.json` | 各验收项的原始证据 |
| `artifacts/` 已被 `.gitignore` 忽略（含自签测试证书与临时数据） |

## 2. 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `TL_BASE` | `https://10.26.15.53:15001` | 被测服务端 |
| `TL_NODE_TOKEN` / `TL_NODE_TOKEN_FILE` | — | 上报用 Bearer token（**明文不落仓库**） |
| `TL_ADMIN_TOKEN` | — | 管理员 token（O3/O4/O6、`/admin/*` 检查用） |
| `TL_NODE` | `e2e-verifier-node` | 模拟节点 ID |
| `TL_INSECURE` | `1` | 允许自签证书（内部 CA） |
| `TL_FAULT_LINES` | `2000` | 第 4 项故障矩阵每条场景的假训练步数 |
| `TL_OFFLINE_S` | `300` | 第 3 项断网**验收要求 5 分钟**；调小只作冒烟，不算验收 |
| `TL_REAL_RUN_ID` / `TL_REAL_LOG` | — | 第 12 项：真实 run 与 CP0 上日志绝对路径 |
| `TL_CKPT_SHARDS` | `128` | 第 13 项 F13 的完整分片数（验收口径；测试用小值加快） |

## 3. 自写工具一览（都在 `lib/`）

| 文件 | 作用 |
|---|---|
| `faultinject.py` | **故障注入服务端**：500 / 读超时(hang) / 证书错误(tls 自签) / 连接拒绝 / 极慢(slow 30s)，带明文控制面 `GET /__ctl/stats` 计数 |
| `fault_matrix.py` | 第 4 项执行器：基线 + 5 类故障 × 同一假训练负载，输出判定表 |
| `sim_train.py` | "假训练"进程：每 step 打日志 + 调 `run.log_metrics()` 并逐次测耗时 |
| `mockserver.py` | **契约参照服务端**（SQLite，严格实现 docs/02 §2.9 幂等语义）：用于隔离验证**客户端**行为 |
| `sidecar.py` | "参照服务端 + 真实客户端 sidecar"端到端夹具（items 3/6/14/15 复用） |
| `contract_diff.py` | 契约 ↔ 代码比对：正则解文档 §3/§4/§5 + AST 跨模块解析 FastAPI 前缀 |
| `fixtures.py` | 按 docs/02 §2 造记录/信封；造假 checkpoint（F13 两种"未写完"形态）；sha256/apparent size/inode 复算 |
| `live.py` | 真实部署探测与操作（只碰 trainlive 自己的容器/DB） |
| `httpc.py` / `procs.py` / `target.py` | 最小 HTTP 客户端（纯 urllib）、后台进程与证据落盘、被测目标解析 |

## 4. 判定纪律（写死在代码里）

1. **不接受"设计上不会"**：所有结论对应实际执行过的命令与原始输出。
2. **fail-closed 防伪**（第 4 项前提）：
   若 `client/trainlive/` 只有 `util.py` 而无 `__init__.py`，Python 会将其视为
   **命名空间包**，`import trainlive` 成功但 `log_metrics` 不存在 —— 调用**立刻抛异常**，
   测出的耗时极低，会得出"不阻塞训练"的**假通过**。
   因此第 4 项强制要求 `api_ok=True` + `call_errors==0` + `n_calls==n_lines`。
3. **未测就写"未验证"**：目标未就绪时用 `unittest.SkipTest` 并给出**可复核的原因**
   （含 HTTP 状态码/报错原文），`run_all.py` 会把它标成「未验证」，**不计入通过**。
4. **MOCK 与真实分开标注**：`TL_MOCK=1` 或 `sidecar.py` 走参照服务端时，结论只用于
   验证客户端行为，**不得**当作产品服务端结论。
5. **不改产品代码**：发现问题 → 写进 `docs/05-acceptance.md` + 通知 Lead 与负责人。

## 5. 已知红线（脚本遵守）

- 不修改 `server/**`、`client/**`、`web/**`、`archiver/**`、`deploy/**` 里的产品代码。
- 不碰 cpu75 上他人容器/网络/卷；只操作 `trainlive-prod` 项目与 trainlive 自己的 PG。
- 不删任何源目录（第 8 项的测试目录用 `/tmp/tl-e2e-*`，用完清理）。
- 不输出任何密码/token 内容（只引用路径与环境变量名）。
