# 05 · 独立验收报告（trainlive v1）

> **出具方**：`verifier`（独立验证，**不写任何产品代码**）
> **报告类型**：**进行中快照** —— 首轮工具链与可测项已完成，其余项待实现落地后复跑。
> **本轮快照时间**：2026-10-08 01:0x（+08:00）
> **契约基线**：`docs/03-api-contract.md` **v1.2**（含 F1–F16）
> **证据根目录**：`trainlive/tests/e2e/artifacts/`（全量原始输出 `run-all.txt`、机读结果 `results.json`）

---

## 0. 结论表

状态定义：**通过** = 实测满足判定标准；**未通过** = 实测不满足；**部分** = 部分用例跳过；
**未验证** = 目标（服务端/客户端/节点）未就绪或缺少凭据，**不计入通过**。

| # | 验收项 | 状态 | 证据 |
|---|---|---|---|
| 1 | 契约一致性（端点 + 页面路由 + `store.py` 签名） | **通过** | `artifacts/item1-contract-diff.json`、§2.1 |
| 2 | 幂等重放（`batch_id` / 复合唯一键 / LWW 交叉） | **未验证** | 服务端未就绪（`/api/v1/capabilities` → 503），§2.2 |
| 3 | 断网恢复（WAL 5 分钟，不丢不重） | **未验证** | 客户端包未就绪，§2.3 |
| 4 | 上报不阻塞训练（5 类故障注入，**最高优先级**） | **未验证** | 客户端包未就绪；**工具链已自检通过**，§2.4 |
| 5 | 多节点变长卡数（8 卡 + 4 卡，无硬编码） | **未验证** | 服务端未就绪，§2.5 |
| 6 | val loss 缺失降级（不造假数据） | **未验证** | 服务端/客户端均未就绪，§2.6 |
| 7 | 时钟与排序（UTC + 东八区） | **未验证** | 服务端未就绪，§2.7 |
| 8 | 归档正确性与硬链接去重（cpu75 真实文件） | **未验证** | 归档 API 未部署，§2.8 |
| 9 | 容量闸门（空间不足 → 409 且不入队） | **未验证** | 同上，§2.8 |
| 10 | 安全（路径逃逸 / XSS / admin 鉴权 / 凭据不落地） | **未验证**（仓库凭据扫描部分已通过） | `artifacts/item10-repo-secrets.json`，§2.9 |
| 11 | 保留策略（`hw_samples` 90 天清理 + 分钟聚合保留） | **未验证** | 无 admin token + 服务端未就绪，§2.10 |
| 12 | 真实节点端到端（≥20 点抽样比对） | **未验证** | 服务端无 `node_id=cp0` 的真实 run，§2.11 |
| 13 | **F13** 归档"未写完"防护（两种假 checkpoint） | **未验证** | 归档 API 未部署，§2.12 |
| 14 | **F14** val loss 真实格式解析（`%.6E`） | **未验证** | 客户端包未就绪，§2.13 |
| 15 | **F3** `npu-smi info watch` 不留僵尸进程 | **未验证** | 客户端包未就绪；夹具（假 `npu-smi`）已就绪，§2.14 |
| 16 | **F15** 客户端零依赖（干净环境） | **未验证**（**环境前提已独立复核为真**） | `artifacts/item16-cp0-env-facts.txt`，§2.15 |

**汇总**：通过 **1** / 未通过 **0** / 部分 **0** / 未验证 **15**。
未通过 0 项**不代表产品合格** —— 仅表示可测项尚未获得实测机会（见 §4）。

---

## 1. 判定纪律（本报告的自我约束）

1. **不接受"设计上不会"**：每条结论都对应实际执行过的命令与原始输出片段。
2. **fail-closed 防伪（第 4 项前置）**：若 `client/trainlive/` 只有 `util.py` 而无 `__init__.py`，
   Python 会把它当**命名空间包**，`import trainlive` 成功但 `log_metrics` 不存在 ——
   调用会**立刻抛 `AttributeError`**，测出的耗时极低，若不设防就会得出
   "不阻塞训练"的**假通过**。因此第 4 项强制要求
   `api_ok=True` **且** `call_errors==0` **且** `n_calls==n_lines`。
   > 该陷阱在本轮实测中**真实发生过**（见 §3 问题 P1），工具链已按 fail-closed 修正。
3. **未测就写"未验证"**：目标未就绪时用 `SkipTest` 并附**可复核原因**（含 HTTP 码/报错原文），
   `run_all.py` 将其标记为「未验证」，**不计入通过**。
4. **MOCK 与真实严格分开**：`lib/mockserver.py`（verifier 自写的契约参照服务端）只用于
   隔离验证**客户端**行为，其结论**不得**当作产品服务端结论。
5. **不改产品代码**：发现的问题只写进本报告并通知 Lead 与负责人。

### 1.1 可复现命令

```bash
cd /Users/zliang/training-live/trainlive
python3 tests/e2e/run_all.py --list         # 16 项清单
python3 tests/e2e/run_all.py                # 全跑（输出状态表 + results.json）
python3 tests/e2e/run_all.py 01             # 单独跑第 1 项
python3 tests/e2e/lib/contract_diff.py      # 契约比对器（独立工具）
```

依赖：**仅 Python 标准库**（Python 3.11+）。真实部署相关项另需
`TL_NODE_TOKEN` / `TL_ADMIN_TOKEN`（明文只经环境变量，不落仓库）。

---

## 2. 逐项：怎么测、原始输出、结论

### 2.1 第 1 项 · 契约一致性 —— **通过**

**怎么测**：`tests/e2e/lib/contract_diff.py`（verifier 自写）
- 用正则解析 `docs/03` §5 端点清单、§4 页面路由表、§3 `store.py` 签名代码块；
- 用 **AST** 扫描 `server/**/*.py`，并做**跨模块前缀合成**
  （`router = APIRouter()` 无前缀 + `main.py` 的 `app.include_router(x.router, prefix="/api/v1")`
  → 合成出真实路径；同时处理 `from . import pages` 形式）；
- 用 AST 解析 `store.py` 的函数定义，逐参数比对**参数名/顺序/kind/默认值文本**。

> ⚠️ 方法学说明：初版比对器只做单文件扫描，把 `include_router(prefix=...)` 的路径全部漏掉，
> 一次性报出 **44 条"缺失"假阳性**。已重写为跨模块解析器后复测为 0 缺失。
> 这说明"比对器本身也会错"，比对结论必须交叉验证（此处用"页面路由/端点应按前缀分组"的
> 结构自洽性交叉确认）。

**原始输出**（`python3 tests/e2e/lib/contract_diff.py`）：

```
契约端点: 53  ｜ 契约 store 函数: 20  ｜ 契约页面路由: 7
代码状态: present  文件数=21  路由数=71  store.py=True

--- A1. API 端点比对（契约 §5）---
契约 53 条；代码 53 条；缺失 0；多出 0
--- A2. 页面路由比对（契约 §4）---
契约 7 条；代码 18 条；缺失 0；多出 11
  [多出·追加] GET /favicon.ico · GET /fragments/* · GET /hardware/{node_id} · GET /static/{file_path:path} · POST /fragments/archive/jobs
--- B. store.py 签名比对 ---
契约 20 个；代码 25 个；缺失 0；多出 5；签名不符 0

结论: 一致 ✅
```

**结论**：契约中 **53 个 API 端点、7 个页面路由、20 个 `store.py` 函数**全部存在，
`store.py` 签名**逐参数一致**（0 不符）。追加项按 `docs/03` §7「只允许追加」判定为合规，
已在 v1.2 由 Lead 追认。

---

### 2.2 第 2 项 · 幂等重放 —— **未验证**

**怎么测**：`tests/e2e/test_02_idempotency.py`（4 个用例）
1. 同一 `batch_id` 提交两次 → 第二次 `duplicate=true`，`metric_points`/`hw_samples`/`ingest_batches` 行数不变；
2. **复合唯一键**：同 `(run_id,node_id,sample_seq)` 换 `batch_id` 再发 → 不新增行，**且原值不被改写**；
3. **LWW 交叉**（Lead 追加要求）：先写新 `seq` 的值，再用更旧 `seq` 的**重放批**改同一点 → 新值**不得被覆盖**；
4. `is_replay=true` 的批同样幂等。

**判定标准**：见上 4 条，全部要求**实测行数对比**与 **PG 直查值对比**。

**未验证原因**（原始输出）：
```
GET https://10.26.15.53:15001/api/v1/capabilities
→ 503  body='trainlive P0: api service no...'
```
P1（api + postgres）尚未接入 `/home/liangzhu/trainlive-prod`（当前仅 `nginx` 一个服务，
`docker compose config --services` 输出仅 `nginx`）。Lead 已确认属预期进度，非缺陷。

**已就绪的替代验证**：`lib/mockserver.py` 严格按 `docs/02` §2.9 实现同一套幂等语义
（`batch_id` PK、`metric_points` PK + `WHERE seq < EXCLUDED.seq` LWW、`hw_samples` 复合 PK、事务），
自检输出证明语义正确（`duplicate=true`、重放后行数不变、旧 `seq` 不覆盖、`rejected[]` 生效）。
**该自检只证明 verifier 的参照实现正确，不能替代对产品的验证。**

---

### 2.3 第 3 项 · 断网恢复（WAL）—— **未验证**

**怎么测**：`tests/e2e/test_03_offline_wal.py`
参照服务端（SQLite 落盘）→ 真实客户端 `python3 -m trainlive sidecar` tail 假训练日志 →
**杀掉服务端并持续 `TL_OFFLINE_S`（默认 300 s = 验收要求的 5 分钟）** → 重启服务端 →
断言：60 step × 3 metric 全部补齐、`(step,metric)` 无重复、seq 无缺口。

**设计要点（防止"全程离线也算通过"）**：在线阶段先断言服务端**收到过点**（`>0`），否则判定"测试无效"。

**未验证原因**：`client/trainlive/__init__.py` 不存在 → `import trainlive` 后
`hasattr(trainlive,'init') == False`（当前只有 `client/trainlive/util.py`），客户端不可用。

---

### 2.4 第 4 项 · 上报不阻塞训练（最高优先级）—— **未验证（工具链已自检通过）**

**怎么测**：`lib/faultinject.py`（**verifier 自写**的故障注入服务端）+ `lib/sim_train.py`（假训练）
+ `lib/fault_matrix.py`（矩阵执行器）。

| 故障 | 注入方式 |
|---|---|
| ① 服务端 500 | 注入服务端对所有请求返回 `500 {"error":{"code":"internal_error"}}` |
| ② 读超时 | 注入服务端收下请求后**永不回包**（`hang`），客户端必须靠自身超时脱身 |
| ③ 证书错误 | 注入服务端以**自签且 CN 不匹配**的证书提供 TLS |
| ④ 连接拒绝 | 端口上**不启动任何监听** |
| ⑤ 极慢响应 | 先读完请求体，再延迟 **30 s** 才回包 |

**判定**：每个场景下 ① 假训练日志行数 == 基线行数（不减少）② `log_metrics` 调用侧
**p99 < 5 ms** ③ 全部调用真正成功（`call_errors==0`）④ 进程不挂死。

**工具链自检证据**（用 `/tmp` 的桩包，不属产品结论）：基线场景注入服务端
**实际收到 301 个请求**（300 次指标 + 1 次 finish），证明注入**真的被触发**；
5 个故障场景全部满足判定；**不完整包（命名空间包）会被判为不通过**（见 §3-P1）。

**未验证原因**：`client/trainlive/__init__.py` 不存在，`log_metrics` 不可调用。

---

### 2.5 第 5 项 · 多节点变长卡数 —— **未验证**

**怎么测**：`tests/e2e/test_05_varlen.py`
造 2 个节点（8 卡 + 4 卡）各 3 次采样 → 断言三处：① 存储 `json_array_length(cards)` = 8 / 4；
② `Q6 /hw/latest`、`Q14 /nodes/{id}/hw` 卡集合分别 `0..7` / `0..3`；③ 卡矩阵片段
`GET /fragments/hw-matrix` 同时出现两节点（原判据打在 `/hardware` 整页上；该页已于 2026-10-16
随「硬件页改为反代 NPU 看板」一并删除，故判据改测仍存在的片段）。
另附**静态扫描**（`range(8)`、写死 `0..7` 列表、`npu_count = 8` 等）作为人工复核线索。

**未验证原因**：服务端 503。

---

### 2.6 第 6 项 · val loss 缺失降级 —— **未验证**

**怎么测**：`tests/e2e/test_06_val_degradation.py`，两个层面：
- **客户端**（参照服务端）：`val_interval: 0` 的 run 跑完全程后 `val/loss` 点数必须为 **0**
  （不得用 0 或空值冒充）；
- **服务端/UI**：无验证数据的 run，`Q3?stream=train,val` 的 val 流必须为空/缺席；
  `/runs/{id}` 页面必须出现「未启用验证」类文案，且不得出现 `val/loss:0` 假数据。

**未验证原因**：客户端与真实服务端均未就绪。

---

### 2.7 第 7 项 · 时钟与排序 —— **未验证**

**怎么测**：`tests/e2e/test_07_clock.py`
- 10 条 **CP0 风格 UTC ISO** 时间戳（`+00:00`）+ `ts_unix_ms` → `Q3` 返回的 `ts_ms` 必须与 ISO 解析值一致且随 step 单调；
- 同一批内**东八区与 UTC 混排** 6 条 → 顺序必须按 `ts_unix_ms`；
- `Q2` 响应里成对出现 `xxx` / `xxx_unix_ms` 时必须自洽；
- `A1 /api/v1/time` 的 `ts` 必须带时区偏移且与 `ts_unix_ms` 自洽。

**未验证原因**：服务端 503。

---

### 2.8 第 8 / 9 项 · 归档正确性与去重 / 容量闸门 —— **未验证**

**怎么测**：
- 项 8（`test_08_09_archive.py::test_hardlink_dedup_and_integrity`）：在 cpu75 `/tmp` 造
  **3 个文件、其中 2 个硬链接同一 inode**（apparent 3×，真实 2×）→ 登记资产 → `M1` 建作业 →
  等状态机终态 → **verifier 独立复算**：目标侧 `find + sha256sum` 与源**逐文件一致**、
  目标字节数 < apparent size（证明硬链接未被按文件逐个拷贝）、`delete_source=false` 时源目录仍在。
  独立口径：`apparent size = Σ st_size`；`真实字节 = 按 (dev,ino) 去重后 Σ st_size`。
- 项 9：登记一个 `size_bytes = 900 TiB` 的资产 → `M1` 必须 `409 insufficient_space`
  **且作业总数不变**（不入队）。

**未验证原因**：归档 API 未部署（服务端 503）。

---

### 2.9 第 10 项 · 安全 —— **未验证（仓库凭据扫描部分已通过）**

**怎么测**：`tests/e2e/test_10_security.py`
- `M15 /files/preview`、`M16 /files/list`：7 种越界路径（`..` 多级、绝对路径 `/etc/passwd`、
  `//` 前缀、`./../` 混合）+ **cpu75 上真实符号链接** `/share/.../e2e-escape-link → /etc/passwd`
  → 必须 `400/403`，且 `403` 必须带 `path_not_allowed`；
- XSS：run 名注入 `<script>alert(1)</script>` → 详情页与列表页均不得出现未转义脚本；
- **管理员端点**（Lead 要求）：`/api/v1/admin/db`、`/api/v1/admin/migrate`、
  `/api/v1/admin/retention/run` 在**不带 token**、**错误 token**、**空 token** 三种情况下
  都必须 `401/403`；带对 token 的**正面**响应体内不得出现 `password` / `dsn` / `postgres://`；
- 仓库凭据扫描（**本轮已执行**）：全仓扫 `password|passwd|secret|token` 赋值形态与凭据类文件名。

**已通过的部分**（原始输出，`artifacts/item10-repo-secrets.json`）：
```json
{"real_credential_candidates": [],
 "test_fixture_values": [{"file":"tests/archiver/harness.py","why":"token","snippet":"TOKEN = \"test-node-token\""}]}
```
→ 仓库内**无真实凭据**；唯一命中是测试桩值 `"test-node-token"`（测试文件，非凭据），
按判定纪律**显式列出而非静默放过**。

**未验证原因**：服务端 503（越界/XSS/admin 三组用例无法执行）；缺少 `TL_ADMIN_TOKEN`。

---

### 2.10 第 11 项 · 保留策略 —— **未验证**

**怎么测**：`tests/e2e/test_11_retention.py`
直连 trainlive 自己的 PG 造 **91 天前**与**今天**的 `hw_samples` 各一条 →
`POST /api/v1/admin/retention/run` → 断言 **91 天前的被清理**、今天的还在、
`hw_rollup_1m` 行数**不减少**。
**口径**：按 `docs/03` §6（**90 天**）判定 —— Lead 已裁决该处冲突，以 `docs/03` 为准（见 §3-P3）。

**未验证原因**：服务端未就绪 + 缺 `TL_ADMIN_TOKEN`（已确认若无 token 则记"未验证"而非"未通过"）。

---

### 2.11 第 12 项 · 真实节点端到端 —— **未验证**

**怎么测**：`tests/e2e/test_12_real_node.py`
**verifier 自写正则**（不调用任何实现方解析器）解析 CP0 上的真实日志 → 与
`Q3 /runs/{id}/metrics?decimation=none` 的点**逐点抽样比对 ≥20 点**（相对容差 2%）；
另断言节点/卡可见、日志 step 单调递增、训练日志中无 `trainlive` 异常痕迹。

**未验证原因**：服务端尚无 `node_id=cp0` 的真实 run（P4 真实训练接入未完成）。
CP0 本身**可达**（已复核：`ssh CP0` 通，Python 3.11.15）。

---

### 2.12 第 13 项 · **F13** 归档"未写完"防护 —— **未验证**

**怎么测**：`tests/e2e/test_13_archive_incomplete.py`，三种形态（在 cpu75 `/tmp` 构造）：

| 形态 | 构造 | 期望 |
|---|---|---|
| **A** | `iter_N/` 目录存在，但 `latest_checkpointed_iteration.txt` **仍是 N-1** | **拒绝搬运** |
| **B** | tracker 已更新到 N，但分片**缺 3 个**且**无 `.metadata`** | **拒绝搬运** |
| **C**（对照） | tracker = N、`.metadata` 齐全、分片齐全 | **必须能通过** |

断言：A/B 的作业**不得**进入 `archived`/`done`，目标目录不得出现搬运产物；
C 必须被接受（防止"防护过严 → 什么都归档不了"）。

**未验证原因**：归档 API（`M1`/`M3`）未部署。

---

### 2.13 第 14 项 · **F14** val loss 真实格式 —— **未验证**

**怎么测**：`tests/e2e/test_14_val_parser.py`
构造含 6 条真实格式 val 行的日志：
```
** validation after iteration 10 ** | validation steps: 12 | validation loss: 1.234567E-01 |
```
→ sidecar 端到端 → 断言服务端收到 `val/loss`，且**每个 step 的数值与日志逐点一致**
（`assertAlmostEqual(places=6)`），且无重复 step。

**未验证原因**：客户端包未就绪（`log_metrics`/sidecar 不可用）。

---

### 2.14 第 15 项 · **F3** `npu-smi info watch` 不留僵尸 —— **未验证（夹具已就绪）**

**怎么测**：`tests/e2e/test_15_npu_zombie.py`
**不需要 CP0**：在临时目录放一个**假 `npu-smi`**，其 `info watch -s ptaicmbnu -d 1`
会打印 9 行数据后**继续常驻滚动**（忠实模仿真实 watch 的行为）；
让客户端硬件采集跑若干轮（`hw_interval=2` + 短 `hw-deep-interval`）→ 断言：
① 假 `npu-smi` 确实被调用多次；② **无 `<defunct>` 僵尸**；
③ 采集轮次结束后**无残留 `npu-smi` 进程**（`ps` 计数）。

**未验证原因**：客户端包未就绪，采集器无法启动。

---

### 2.15 第 16 项 · **F15** 客户端零依赖 —— **未验证（环境前提已独立复核为真）**

**怎么测**：`tests/e2e/test_16_zero_deps.py`，三种互相独立的口径：
① `python3 -S`（**禁用 site-packages**）下 `import trainlive` 成功；
② import 后枚举 `sys.modules` 顶层模块，**全部**属于 `sys.stdlib_module_names`；
③ AST 扫客户端源码，禁止 `requests/urllib3/protobuf/msgpack/yaml/numpy/…`；
④ `pyproject.toml` 的 `[project].dependencies` 必须为空。

**环境前提的独立复核**（`artifacts/item16-cp0-env-facts.txt`，2026-10-08 实机）：
```
### CP0 -> cpu75 ssh 免密
liangzhu@172.16.12.75: Permission denied (publickey,gssapi-keyex,gssapi-with-mic,password).

### CP0 出口 pip 源
https://pypi.org/simple/                       FAIL URLError Network is unreachable
https://pypi.tuna.tsinghua.edu.cn/simple/      FAIL URLError Network is unreachable
https://mirrors.aliyun.com/pypi/simple/        FAIL URLError timed out
https://repo.huaweicloud.com/repository/pypi/simple/  FAIL URLError timed out

### CP0 python
Python 3.11.15 ；pip 26.0.1（存在但无源可用）
```
→ **独立证实 F15 成立**：CP0 无法从公网装包、也无法免密推送到 cpu75
（归档只能走 HTTPS，客户端必须零第三方依赖）。

**未验证原因**：`client/trainlive/__init__.py` 尚不存在。

---

## 3. 发现的问题

> 严重级别：🔴 阻塞/正确性 · 🟠 中 · 🟡 低 · ℹ️ 提示

### P1 🟠 客户端包曾以"命名空间包"形态被导入，会让第 4 项产生**假通过**
- **复现**：当 `client/trainlive/` 下只有 `util.py`、没有 `__init__.py` 时，
  `PYTHONPATH=client python3 -c "import trainlive; trainlive.log_metrics"` →
  导入成功但 `AttributeError`。
- **影响**：第 4 项测的是 `log_metrics` 的调用耗时。调用**立刻抛异常**时耗时会假性降到
  微秒级，基线场景与服务端收到 0 个请求 —— 若不设防会得出"不阻塞训练 ✅"的**错误结论**。
- **本轮实际发生**：verifier 第一版矩阵跑出 6/6 通过，但 `server_requests=0`、
  `call_errors=500`，实为**假通过**。
- **处置（已修复，且不是改产品代码）**：`lib/sim_train.py` 增加 `api_ok` 断言
  （必须存在 `init/log_metrics/log_event/finish/flush`），`lib/fault_matrix.py` 要求
  `api_ok=True` + `call_errors==0` + `n_calls==n_lines`；并新增"基线场景服务端必须收到 >0 个请求"
  作为"注入是否真的被触发"的前置校验。
- **给实现方的建议**：`client/trainlive/__init__.py` 必须随包一起落地；
  建议在 CI/自检里加一行 `python3 -c "import trainlive; assert trainlive.__file__"`（命名空间包的
  `__file__` 为 `None`）。

### P2 🟡 `docs/02` §8.4 与 `docs/03` §6 的 `hw_samples` 保留期不一致（30 天 vs 90 天）
- **证据**：`docs/02` §8.4 表内 L0 原始层写"保留 **30 天**"；`docs/03` §6 冻结表写
  "`hw_samples`（原始，15 s 级）**90 天**"。
- **处置**：Lead 已裁决**以 `docs/03` §6 的 90 天为准**（用户决策 D5），并在 `docs/03` v1.2 加了澄清。
  本报告第 11 项按 90 天判定。**无需再改代码**，但 `docs/02` §8.4 建议同步修正，避免后来者误读。

### P3 ℹ️ 追加端点未在契约中时被代码先行实现（已在 v1.2 追认）
- **证据**：首轮比对时发现代码比契约多 8 个 API 端点（`GET /api/v1/time`、`GET /api/v1/admin/db`、
  `GET /api/v1/archive/usage`、`GET /api/v1/archive/jobs/{id}/verify`、
  `GET /api/v1/runs/{id}/hw/rollup`、`GET /api/v1/schema`、`POST /api/v1/admin/migrate`、
  `POST /api/v1/archive/jobs/{id}/files/finalize`）与 11 条页面路由。
- **影响**：`docs/03` §7 要求"任何跨模块改动必须先改本文件"，属**流程**问题而非功能缺陷。
- **处置**：Lead 已 review 并全部追认，`docs/03` 升 v1.2（其中 `/admin/db`、`/admin/migrate`
  已确认有 admin 守卫且不返回凭据）。verifier 已把"追加项必须显式列出"固化进第 1 项用例。

### P4 🟡 测试桩里存在形似凭据的字面量（非泄漏，但需登记）
- **证据**：`tests/archiver/harness.py` → `TOKEN = "test-node-token"`。
- **影响**：无实际泄漏（测试文件、值本身是假值）。但仓库级扫描若只做"有无命中"会给假阳性，
  若只做白名单又会漏真凭据。
- **处置**：扫描器改为**双分类**（`real_credential_candidates` / `test_fixture_values`），
  两类都落盘列出、只对前者判失败。

---

## 4. 未验证项与原因（**不含糊**）

| 项 | 阻塞原因 | 解除条件 |
|---|---|---|
| 2 / 5 / 6(服务端侧) / 7 / 8 / 9 / 10(除仓库扫描) / 11 / 12 / 13 | `https://10.26.15.53:15001/api/v1/capabilities` → **503**；`/home/liangzhu/trainlive-prod` 仅 `nginx` 一个服务（`docker compose config --services` 输出 `nginx`），无 `secrets/` | P1：`trainlive-api` + `trainlive-postgres` 部署（task-9） |
| 3 / 4 / 6(客户端侧) / 14 / 15 / 16 | `client/trainlive/__init__.py` 不存在，`import trainlive` 后无 `init`/`log_metrics`/sidecar 入口 | 客户端包落地（task-7） |
| 11 / 10(admin 正面用例) | 未提供 `TL_ADMIN_TOKEN` | 用 `O3` 建节点/管理员 token 后经环境变量注入 |

**本轮未做任何"降级判定"**：上述项一律记为「未验证」，**未**用"设计上不会""代码看起来没问题"
之类说辞替代实测。

---

## 5. 已完成的两项独立复核（附原始证据）

### 5.1 mlflow-prod **零影响基线**（验收标准 §11.3-9 的证据基础）

`artifacts/mlflow-zeroimpact-baseline.txt`（2026-10-08 采集，首轮）：
- `compose.yaml`、`config/nginx.conf`、`config/openssl-server.cnf`、`Dockerfile`、
  `scripts/*.sh|py` 共 **12 个文件**的 `sha256sum`；
- 三个容器的**镜像 ID** 与 `StartedAt`，且 `RestartCount=0`（nginx / server / postgres）；
- `docker compose ps` → 三容器均 `running/healthy`。

**待办**：最终验收时**重新采集一次**并与本基线逐行比对，作为"整个项目周期未碰过他人服务"的证据
（Lead 明确要求）。

### 5.2 CP0 环境事实（F15 前提）

见 §2.15。结论：CP0 可达；**CP0→cpu75 ssh 免密不通**；**4 个 pip 源全部不可达**。

---

## 6. 下一轮计划（按依赖顺序）

1. 客户端包落地后**立即**跑第 3/4/14/15/16 项（其中第 4 项为最高优先级，用完整 2000 步负载）。
2. P1 服务端落地后跑第 2/5/6/7/10/11 项。
3. 归档落地后跑第 8/9/13 项（含 cpu75 真实硬链接目录与两种假 checkpoint）。
4. 真实训练完成后跑第 12 项（≥20 点抽样比对，用 verifier 自写正则）。
5. 重新采集 mlflow 基线做零影响对比，并把本报告从"进行中快照"改为正式结论。

---

## 附：本轮全部证据文件

| 文件 | 内容 |
|---|---|
| `artifacts/run-all.txt` | 16 项全量原始输出 |
| `artifacts/results.json` | 每项状态与跳过原因（机读） |
| `artifacts/item1-contract-diff.json` | 契约比对全量结果（端点/页面/签名/追加项） |
| `artifacts/item4-*.json`、`artifacts/sim-*.json` | 第 4 项故障矩阵（桩包自检）原始数据 |
| `artifacts/item10-repo-secrets.json` | 仓库凭据扫描双分类结果 |
| `artifacts/item16-cp0-env-facts.txt` | CP0 ssh/pip/python 复核原始输出 |
| `artifacts/mlflow-zeroimpact-baseline.txt` | mlflow 零影响基线 |
