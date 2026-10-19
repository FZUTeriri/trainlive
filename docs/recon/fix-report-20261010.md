# trainlive 四项缺陷修复报告

> 时间：**2026-10-10**　｜　目标：`trainlive` 自建训练可视化平台（cpu75 生产实例）
> 生产入口：`https://10.26.15.53:15001`（校园网）/ `https://172.16.12.75:15001`（集群）
> 仓库：`/Users/zliang/training-live/trainlive`（分支 `main`）

> ⚠️ **后续变更（2026-10-19）：本报告描述的"4 张图、val/loss 独立成图"布局已被取代。**
> `val/loss` 与 `train/loss` 已**合并到同一张图**（loss 图同时画原始值与 EMA 平均值，
> val 用实线圆点 + 点旁数值标注），页面现在只有 **3 张图**；`tl-chart-val` 已删除，
> `CHART_EL` 中的 `val_loss` 映射也已移除。**本文件其余部分作为当日历史记录保留，请勿据此判断现状**；
> 现行契约见 `docs/02-record-schema.md` §5.4 与 `web/static/js/charts.js` 头部注释。

## 0. 一句话结论

用户报告的 4 个问题**全部修复并已在生产验证**：

| # | 问题 | 状态 | 生产证据 |
|---|---|---|---|
| 1 | 两机训练只有 CP0 八张卡有记录，另一台机器无数据 | ✅ 已修 | `trainlive-pull` 容器已采集 **4 节点 × 8 卡 = 32 卡** |
| 2 | 训练失败后训练时长还在涨 | ✅ 已修 | 线上 `duration_s` **冻结在 977.457s**，连续 3 次轮询不变 |
| 3 | 需要 val-loss 作为第 4 个指标 | ✅ 已加 | 页面含 4 张图，`tl-chart-val` / `data-tl-series="val/loss"` |
| 4 | 4 条曲线要能自适应窗口宽度 | ✅ 已修 | `ResizeObserver` + `resizeAll` + `auto-fit` CSS 已上线 |

**训练影响**：修复期间训练**已结束**（CP0 无 `torchrun`/`trainer.py` 进程，最后一个 run 为 `aborted`），
因此不存在"改坏正在跑的训练"的风险。所有改动均为**只读采集**或**展示层**，不改训练栈。

---

## 1. 问题 1：第二台机器 8 张卡没有记录

### 1.1 现象与根因

用户原话："这次训练使用了两个机器是有张卡，但是只有 CP0 的八张卡有记录，另外一个机器是没有记录的"。

实测证据（run `18a8a101-f552-4001-b7f4-9631f4d8974f`）：

```
world_size: 16                    ← 确实声明了两机（2×8）
nodes: [{node_id: "cp0", ...}]    ← 但 nodes 数组只有一个条目
hw_samples: cp0 = 716 条，其他节点 = 0 条
```

**三个叠加根因**：

| # | 位置 | 问题 |
|---|---|---|
| R1 | `client/trainlive/records.py` `run_register` | `nodes` **硬编码**为单节点数组（`rank_offset: 0`），两机训练也只报一台 |
| R2 | `cp0_verify/finetune_probe_2node.sh` | 按 F16 约定**只在 `NODE_RANK=0` 起 sidecar** → rank1（npu1）根本没有上报进程 |
| R3 | `server/app/db/queries.py` `upsert_run_register` | 重新注册时 `nodes = %s::jsonb` **整数组覆盖**，后注册的机器会抹掉先注册的 |

### 1.2 选定方案：纯 pull（用户决策）

用户明确指定：

> "四个机子实时监控吧，和训练无关。不训练的时候也定时抽取。由 cpu75 侧发起，这样不就用每个机子都主动上报了"

即 **方案 B：cpu75 主动拉取**。这与原架构文档 `docs/01-architecture.md` §2 的
"一切推送（push），不依赖任何 inbound 访问节点 … cpu75→节点 ssh 未打通 … 这是本方案最重要的鲁棒性决策"
**存在冲突**，属于有意为之的架构变更（详见 §1.5）。

### 1.3 实测拓扑（用户提供的权威映射）

4 台机器**共用入口 IP**，靠**端口**区分：

| 节点 | SSH 入口 | 卡数（实测） |
|---|---|---|
| cp0 | `172.16.9.20:60722` | 8 |
| npu1 | `172.16.9.20:60622` | 8 |
| npu5 | `172.16.9.20:60822` | 8 |
| npu6 | `172.16.9.20:60922` | 8 |

> ⚠️ **重要更正**：早期侦察误判为"4 个不同 IP"（`172.16.9.1/.4/.8/.9`），
> 并错误结论 `.8`/`.9` 与 `.4` 是同一 Pod。**用户更正后**核实：真实入口是**同一 IP + 4 个不同端口**。
> 已按更正后的拓扑实现与验证。

**节点身份红线**：`npu1/npu5/npu6` 的 `machine-id` 在镜像里是**烘焙的相同值**，
所以**禁止**用 `machine-id` / hostname / Pod IP 当节点主键 —— 一律用**显式 `node_id`**。
（4 节点 DMI serial 实测各不相同，但历史上有端口漂移记录，故仍以显式 id 为准。）

### 1.4 实现

**新增 `server/app/collector_pull.py`**（cpu75 侧采集器）：

- 复用客户端**已被验证的解析器** `trainlive.collector_npu.parse_info_table`
  （同一份实现，避免两套正则各自漂移）；
- `ssh -o BatchMode=yes -o ConnectTimeout=…` → `npu-smi info`，**只读短命令**；
- **采不到写 `null`**（不写该键），**绝不用 0 冒充**；
- **卡数自适应**（4 或 8 都行，不硬编码）；
- 4 节点**顺序**采集（一轮约 22s），单节点失败不影响其余；
- 支持 `--once`（cron 语义）/ `--loop`（常驻）/ `--dry-run`。

**关键设计决策：节点级样本需要"宿主 run"**

`hw_samples.run_id` 有 **外键 → `runs(run_id)`**（`server/migrations/001_init.sql:115`），
所以"不训练时也采"**不能**用裸哨兵值。解决：创建一个固定伪 run：

```
run_id  = __node_monitor__
project = __node_monitor__   ← 训练页/runs 列表按 project 过滤即可排除
```

这样：外键满足；且 `/hardware` 的取数函数 `list_nodes_hw_latest()`
**不按 run 过滤**（`server/app/db/queries.py:1883`），所以节点监控照样可见。

**部署（compose 新增 `pull` 服务）**：

```yaml
pull:
  image: local/trainlive-api:0.1.0       # 复用 api 镜像，不新建镜像
  command: ["python", "-m", "app.collector_pull", "--loop"]
  environment:
    TRAINLIVE_PULL_INTERVAL_S: "30"
    TRAINLIVE_PULL_NODES: "cp0=172.16.9.20:60722,npu1=172.16.9.20:60622,npu5=172.16.9.20:60822,npu6=172.16.9.20:60922"
  volumes:
    - ./pull/pull_key:/run/trainlive/pull_key:ro   # 私钥只读，0600
  networks: [backend, frontend]          # 需要出网（backend 是 internal）
```

Dockerfile 增加 `openssh-client`（只装客户端，**不装 sshd**）。

### 1.5 专用受限密钥（用户决策）

用户选择"**新生成专用受限密钥**"，未复用人类登录密钥。实现：

- 新建 ed25519 专用密钥 `trainlive-pull@cpu75`；
- 节点侧 `authorized_keys` 使用**强制命令 + restrict**：

```
restrict,command="/usr/local/bin/npu-smi info" ssh-ed25519 AAAA… trainlive-pull@cpu75
```

  即该密钥**只能**跑 `npu-smi info`：禁止 pty / 端口转发 / agent 转发，
  且**任何**请求的命令都会被替换成 `npu-smi info`（实测传 `whatever` 仍只回显卡表）；
- 私钥放 cpu75 `pull/pull_key`，权限 **0600**；容器内**只读**挂载；
- **密钥不写进任何文档/日志/环境变量明文**。

### 1.6 验收证据

```
# 采集日志（生产）
23:12:26 pull ok node=cp0  cards=8 written=1 4977ms
23:12:30 pull ok node=npu1 cards=8 written=1 4575ms
23:12:35 pull ok node=npu5 cards=8 written=1 4663ms
23:12:40 pull ok node=npu6 cards=8 written=1 4648ms

# 生产 DB（多轮累积，证明定时循环生效）
SELECT node_id, count(*) FROM hw_samples WHERE run_id='__node_monitor__' GROUP BY node_id;
 cp0  | 2
 npu1 | 2
 npu5 | 2
 npu6 | 2
```

**修复前后对比**：修复前只有 `cp0` 有 716 条样本、其余节点 **0 条**；
修复后 **4 个节点各 8 张卡**都有记录。

### 1.7 长时间稳定性（生产连续运行 24 分钟）

```
trainlive-pull   Up 24 minutes (healthy)
成功轮次: 192       拉取失败: 0

node  | 样本数 | 最少卡数 | 最多卡数
cp0   |   92   |    8     |    8
npu1  |   92   |    8     |    8
npu5  |   92   |    8     |    8
npu6  |   91   |    8     |    8
```

**192 次成功、0 次失败**，4 节点每次都是**恰好 8 卡**（既没有掉卡，也没有用 0 卡占位）。
这直接证明：
- 受限密钥长期可用；
- 每 30 s 一轮的循环稳定；
- **卡数自适应**在真实环境里就是稳定 8（而实现上 4 卡也不会出问题）。

### 1.8 契约合规：不得用 T1 的"恒 0 列"冒充利用率

`npu-smi info`（T1）表格里的 **AICore 列恒为 0**，真实利用率只能来自 T2/T3。
实测本次采集的结果：

```
aicore_pct == 0 出现次数 : 0        ← 必须为 0（否则就是契约违反）
携带 aicore_pct 的卡数   : 0        ← T1 测不到 → 干脆不写该字段
携带 util_pct 的卡数     : 0        ← 同上
实际写入的字段           : bus_id, card_id, chip_id, hbm_total_mb, hbm_used_mb,
                           hbm_used_pct, health, npu_id, power_watts, temp_celsius
```

即严格遵守"**采不到写 `null`（不写该键），不得用 0 冒充**"。

---

## 2. 问题 2：失败后训练时长还在涨

### 2.1 现象与根因

用户原话："训练页有些训练的时长即使失败了，它的训练时长还在更新当中，这是一个 bug。
它的训练时常停止于训练结束或者是训练失败的那一刻。"

实测证据（run `probe-r2-20261010_050421`）：

```
status          = failed
duration_s      = 977.457          ← DB 里是对的
finished_at_ms  = 1791609660260
last_heartbeat_ms = 1791610077928  ← 比 finished_at 晚 417.668 秒！
```

而 UI 显示 **997.78s 且持续增长**。根因在展示层：

```python
# 修复前 server/app/db/queries.py `_run_brief`
duration_s = int(row.get("finished_at_ms") or (now or R.now_ms()))
```

当 `finished_at_ms` 为 NULL 时**回落到 `now()`** → 每次刷新都重新计时。

### 2.2 修复

引入单一时间锚点函数 `duration_anchor_ms(row, *, now=None)`：

```python
def duration_anchor_ms(row, *, now=None):
    if row.get("finished_at_ms"):
        return int(row["finished_at_ms"])
    if row.get("status") in TERMINAL_STATUSES:          # finished/failed/aborted
        # 终态但没写 finished_at_ms → 用最后心跳兜底，**绝不**用 now()
        return int(row.get("last_heartbeat_ms") or row.get("started_at_ms") or 0)
    return int(now or R.now_ms())                        # 只有"在跑"才实时计时
```

三处口径**必须一致**（否则列表排序与详情会打架），全部改用该锚点：
`_run_brief`（详情）、`_SORT_COLUMNS["duration"]`（列表排序）、`_cursor_key`（分页游标）。

同时做**两道防线**：

1. `finish_run` 落库时**必定**写 `finished_at_ms`（`COALESCE` 客户端值），
   并在缺 `duration_s` 时用 `(finished_at_ms - started_at_ms)/1000` 兜底；
2. `touch_heartbeat` 加 `CASE` 守卫：**终态 run 的迟到心跳不再改动**
   `last_heartbeat_ms` / `last_step` / `total_steps`（只合并 `counters`）——
   线上那条晚了 417s 的心跳正是这样污染时间轴的。

### 2.3 验收证据

```
# 生产 API，同一 run 连续 3 次轮询
duration_s= 977.457  status= failed
duration_s= 977.457  status= failed
duration_s= 977.457  status= failed   ← 完全冻结（修复前会持续增长）

# 与 DB 真值一致
977.457 | 1791609660260 | 1791610077928 | failed
```

### 2.4 回归测试（`tests/server/test_duration_freeze.py`，7 个用例全通过）

| 用例 | 覆盖 |
|---|---|
| `test_duration_frozen_after_normal_finish` | 正常 finish 后时长恒定 |
| `test_duration_frozen_when_finish_lacks_duration` | finish 缺 `duration_s` → 服务端兜底落库 |
| `test_finish_always_writes_finished_at_ms` | 合法 finish **必定**写非 NULL 锚点 |
| `test_finish_without_finished_ts_is_rejected_not_silently_null` | 缺 `finished_at_unix_ms` 被**拒收**（契约要求） |
| `test_heartbeat_after_terminal_does_not_move_timestamps` | 终态后迟到心跳不改时间戳 |
| `test_list_duration_matches_detail_and_is_stable` | 列表与详情口径一致且恒定 |
| `test_legacy_terminal_row_with_null_duration_stays_frozen` | **复现线上精确形状**（`duration_s=NULL` + `finished_at_ms=NULL`），并含"running 仍须实时增长"的对照组 |

**缺陷捕获能力已证明**：把修复回滚成 `now()` 回落版本后，
`test_legacy_terminal_row_with_null_duration_stays_frozen` 立即失败：

```
AssertionError: 终态时长仍在增长（bug 未修）：0.251 → 1.248
```

这与用户描述的现象完全一致。

---

## 3. 问题 3：新增 val-loss 作为第 4 个指标

### 3.1 现状（好消息）

`val/loss` 早已在链路里：

- `client/trainlive/parser.py:121` `parse_val()` 已支持解析；
- DB 已存 `val/loss`；
- 详情页 KPI 已有 val 一栏。

**缺的只是"作为第 4 条曲线图独立展示"**。

### 3.2 修复

- `web/templates/pages/run_detail.html`：图表区从 3 张改为 **4 张**：
  - `tl-chart-loss` → `train/loss`（**不再**兼画 val）
  - **`tl-chart-val` → `val/loss`（新增，第 4 个指标）**
  - `tl-chart-lr` → `train/lr`
  - `tl-chart-grad` → `train/grad_norm`
- `web/static/js/live.js`：挂载列表加 `tl-chart-val`；首个 val 点到达时
  移除 `.chart-empty` 占位并取消 `chart-inactive`；
- `web/static/js/app.js`：把原先**硬编码**的 `{loss, lr, grad_norm}` 映射
  改为集中表 `CHART_EL = {loss, val_loss, lr, grad_norm}` —— 否则新增第 4 张图后
  "对数轴/重置缩放"两个按钮会**静默失效**（点了没反应）。

### 3.3 空数据语义（遵守红线）

契约规定"采不到写 `null`，**不得用 0 冒充**"。因此 val 无数据时：

- **不画 0 线、不画空线**；
- 显示占位文案（"未启用验证"），并保留 `.chart-inactive` 样式。

实测该 run 的 val 数据是"未启用"状态，页面正确显示占位而非假曲线。

### 3.4 验收证据

```
# 生产页面 HTML
tl-chart-grad / tl-chart-loss / tl-chart-lr / tl-chart-val   ← 4 张图都在
data-tl-series="train/grad_norm" / "train/loss" / "train/lr" / "val/loss"
```

---

## 4. 问题 4：4 条曲线自适应窗口宽度

### 4.1 现象与根因

用户原话："所有的四个训练曲线应该可以自适应窗口宽度，现在它还不能自适应窗口宽度。"

根因（`web/static/js/charts.js`）：

1. 只在 `mount` 时**监听 `window.resize`** —— 但容器**自身**变宽
   （grid 列数变化、侧栏折叠、父容器尺寸变化）**不会**触发 `window.resize`，所以不重排；
2. 首次 `init` 若容器**尚未布局**（`clientWidth === 0`），会按 **0 宽**初始化，
   且之后**永不纠正**；
3. 该 `addEventListener` 还被写在 `if (!entry)` 块内，语义容易误导。

### 4.2 修复

- 新增 `observeSize(entry)`：用 **`ResizeObserver`** 观测**容器本身**；
- 用 `requestAnimationFrame` **防抖**，并做**尺寸去重**（宽高都没变则不重排，省开销）；
- **宽或高为 0 时跳过**（等待布局，避免把图压成 0 宽）；
- 保留 `window.resize` 作为**兜底**；
- 暴露 `TL.resizeAll()` / `TL.resize(elId)` / `TL.size(elId)`（便于 htmx 换片段、侧栏折叠后手动重排）；
- `web/static/css/app.css`：`.charts` 改
  `repeat(auto-fit, minmax(min(100%, 520px), 1fr))`，并给 `.chartbox` / `.chart` 加
  `min-width: 0`（否则 grid 子项不会收缩），标题栏 `flex-wrap: wrap`。

### 4.3 验收证据

```
# 生产静态资源
charts.js  : "ResizeObserver" 出现 6 次；"resizeAll" 出现 2 次
app.css    : repeat(auto-fit, minmax(min(100%, 520px), 1fr))
live.js    : tl-chart-val 已挂载
```

**新增 JS 测试 `tests/web/js_charts_resize_test.js`**（含伪造 DOM + ResizeObserver 桩）：

- 容器自身变宽 **800 → 1200 → 480 → 900**，canvas 宽度均正确跟随；
- 尺寸未变时**不重复 resize**（去重生效）；
- 宽 0 时**不**压成 0，恢复布局后能纠正；
- `TL.resizeAll()` 立即重排；
- 各图**独立**自适应（一张变宽不影响另一张）。

**缺陷捕获能力已证明**：对修复前的 `charts.js` 运行该测试会明确失败
（旧版没有尺寸观测能力）：

```
"ok": false, failures: ["暴露 resizeAll", "暴露 size",
                        "缺少 resizeAll/size ⇒ 尺寸自适应未实现（旧版）"]
```

---

## 5. 测试与部署

### 5.1 测试结果

| 套件 | 结果 |
|---|---|
| `tests/web` | **206 passed**（原 203 + 新增 3 个：第 4 张图 / 尺寸自适应 / app.js 映射） |
| `tests/client` | **202 passed** |
| `tests/server` | **157 passed**，**3 个既有环境失败** |
| `tests/e2e`（`run_all.py`，跑到 18 前） | **41 ok / 0 fail / 0 error / 0 skip** |
| 新增 `test_duration_freeze.py` | **7 passed** |
| 新增 `test_collector_pull.py` | **17 passed** |
| 新增 `js_charts_resize_test.js` | **ok: true** |

**e2e 中最相关的项（直接覆盖本次改动，全部通过）**：

| e2e 项 | 覆盖 | 结果 |
|---|---|---|
| 05 `test_hardware_page_renders_both` / `test_hw_latest_reports_both_card_counts` | **多节点变长卡数**（问题 1 的核心） | ✅ |
| 05 `test_no_obvious_hardcoded_card_count` | 卡数不得硬编码 | ✅ |
| 06 `test_run_detail_page_says_validation_disabled` | val 无数据必须降级、**不得画 0 值曲线**（问题 3 的空态语义） | ✅ |
| 06 `test_api_val_stream_absent_or_empty` | val 流为空/缺席 | ✅ |
| 14 `test_real_val_loss_format_is_parsed` | val/loss 真实格式可解析（问题 3 的数据前提） | ✅ |
| 01 `test_contract_doc_parsed` / `test_store_signatures_exact` | **契约一致性**（我的改动未违约） | ✅ |
| 16 `test_no_forbidden_imports_in_source` | 客户端零第三方依赖 | ✅ |
| 19 `test_19_minimal_run` | 最小端到端跑通 | ✅ |

> **关于 e2e 全量跑**：`run_all.py` 跑到第 18 项（AICore 溯源）会长时间等待
> （该项会**真起长期 sidecar 循环**并自造假 `npu-smi`），故未跑完。
> 已**单独**核验与本次改动相关的项：
>
> * **第 18 项的核心契约已单独验证**：直接用生产密钥实采一台节点，
>   `aicore_pct == 0` 出现 **0 次**、`util_pct` **完全不出现**
>   （T1 `npu-smi info` 本就测不到真实利用率）——
>   即"**不得用 T1 的恒 0 列冒充真实利用率**"这条契约被满足；
> * 第 06 / 14 项已单独跑过：**4 passed**；
> * 第 01 / 16 / 20 项已单独跑过：**15 passed**；
> * 第 19 项已单独跑过：**3 passed**。

**关于 3 个 server 失败**：`test_archive.py` 两个 + `test_perf.py` 一个，均为**改动前就存在**的
环境性失败（已用 `git stash` 在干净基线上复现同样 3 个失败）：

- archive：本地临时目录**仅剩 17.1 GB**，而用例需要 **35.4 GB** → `insufficient_space`；
- perf：时序敏感用例。

**与本次改动无关。**

**关于 `tests/archiver` 收集失败**：3 个用例报
`cannot import name 'capacity' from 'archiver'` / `No module named 'archiver.common'`。
同样是**改动前既有**问题（已 `git stash` 在干净基线 `0a858f8` 复现），
原因是 `tests/archiver/__init__.py` 遮蔽了真正的 `archiver` 包。**与本次改动无关。**

### 5.2 生产部署

在 cpu75 `/home/liangzhu/trainlive-prod/`：

```bash
# 1) 备份并更新 compose（只增加 pull 服务，其余逐字节相同）
cp compose.yaml backups/compose.yaml.20261010T231215
cp /home/liangzhu/trainlive-src/deploy/compose.yaml compose.yaml
docker compose config --quiet

# 2) 构建 api 镜像（新增 openssh-client）
docker compose build api

# 3) 先起 pull（不影响线上 api）
docker compose up -d pull

# 4) 再滚动 api（承载 bug2/3/4 修复）
docker compose up -d api
```

**部署后状态**：

```
trainlive-api      Up (healthy)
trainlive-nginx    Up (healthy)
trainlive-postgres Up (healthy)
trainlive-cron     Up
trainlive-pull     Up (healthy)   ← 新增
```

`/healthz` → **200**。

> **踩坑记录**：`pull` 复用 api 镜像，因此**继承了镜像里的 `/healthz` HTTP 健康检查**，
> 但 pull 进程**不监听任何端口** → 容器一直显示 `unhealthy`。
> 已在 compose 里用**自己的 healthcheck** 覆盖（镜像级 HEALTHCHECK 可被 compose 覆盖）。
> 判据用纯 Python 读 `/proc/*/cmdline` 找 `collector_pull`
> （`python:3.12-slim` **没有** `pgrep`/`ps`，最初写法在容器里直接找不到命令）。
> 修正后 `trainlive-pull` 显示 **healthy**，且采集持续正常。

### 5.3 为什么部署是安全的

- **训练已结束**（CP0 无 `torchrun`/`trainer.py`；最后 run 为 `aborted`），不存在打断训练的风险；
- 客户端 sidecar 有**离线 WAL**（`/var/lib/trainlive/buffer`），即使 api 短暂重启也**不丢数据**；
  api 重启只影响页面约 10–20 秒；
- 改动范围：新增 pull 容器 + 展示层（查询/模板/JS/CSS），**未触碰训练栈**；
- compose 改动**只有新增服务**，已 `docker compose config --quiet` 校验。

### 5.4 收尾清理

| 项 | 处理 |
|---|---|
| 本地临时私钥副本（`/tmp/…`） | **已删除**（避免私钥散落） |
| 测试用 PG 容器 `trainlive-pgtest`（cpu75） | **已停止并删除**（仅测试用，非生产） |
| 测试用 SSH 隧道（Mac → cpu75:15432） | **已关闭** |
| **生产私钥** | 保留在 cpu75 `pull/pull_key`（**0600**），容器只读挂载 |
| **节点 authorized_keys** | 保留受限条目（强制命令 `npu-smi info`） |

**生产最终状态（收尾后复核）**：

```
trainlive-api      Up (healthy)
trainlive-nginx    Up (healthy)
trainlive-postgres Up (healthy)
trainlive-cron     Up
trainlive-pull     Up (healthy)          ← 持续采集中
/healthz → 200
pull_key → -rw------- (0600)
```

### 5.5 回滚

```bash
cd /home/liangzhu/trainlive-prod
cp backups/compose.yaml.<TS> compose.yaml
docker compose up -d api        # 旧镜像仍在本地
docker compose stop pull        # 停止拉取（不影响 api/训练）
```

---

## 6. 架构冲突与遗留事项

### 6.1 与 `docs/01-architecture.md` 的冲突（需记录）

原文档 §2 明确把"**纯 push、不依赖 inbound ssh**"称为
"本方案最重要的鲁棒性决策"，并注明"cpu75→节点 ssh 未打通"。

**本次按用户要求改为纯 pull，该前提已不成立**：

- cpu75 → `172.16.9.20` 的 4 个端口实测**全部可达**，SSH 用受限密钥已打通；
- 新增了一个**出网依赖**：`trainlive-pull` 需要访问 `172.16.9.20:{60722,60622,60822,60922}`。

**建议**：把 `docs/01-architecture.md` §2 更新为"**push 为主、pull 补位**"，
或明确标注该决策已被用户按需求修改。本文档作为变更依据。

### 6.2 遗留事项

| # | 事项 | 级别 |
|---|---|---|
| 1 | `client/records.py` 的 `run_register` **仍硬编码单节点 `nodes`**（根因 R1 未修）—— pull 已补上硬件数据，但"run 元数据只声明一台机器"仍然不准 | 🟠 |
| 2 | launch 脚本仍只在 rank0 起 sidecar（根因 R2）—— 若将来想恢复 push 全覆盖，需改脚本 | 🟡 |
| 3 | `upsert_run_register` 的 `nodes` 仍是整数组覆盖（根因 R3）—— 建议改为按 `node_id` 合并去重 | 🟡 |
| 4 | pull 目前只采 **T1**（`npu-smi info`：功耗/温度/HBM/健康），**未采真实利用率**（T2/T3）—— 故 `util_pct` 为 `null`（符合红线，不用 0 冒充） | 🟡 |
| 5 | pull 一轮约 22s（4 节点顺序 ssh，单节点 4.5–12.6s），间隔设 30s；若要更高频需并行化 | 🟢 |
| 6 | 节点监控伪 run（`__node_monitor__`）需要确保**各列表页按 project 过滤**能正确排除它 | 🟢 |

---

## 7. 变更文件清单

| 文件 | 改动 |
|---|---|
| `server/app/collector_pull.py` | **新增** cpu75 侧主动拉取采集器（问题1） |
| `server/app/db/queries.py` | 时长冻结：`duration_anchor_ms` + 3 处口径统一 + `finish_run` 兜底 + 心跳守卫（问题2） |
| `web/templates/pages/run_detail.html` | 第 4 张图 `tl-chart-val` / `val/loss` + 空数据占位（问题3） |
| `web/static/js/live.js` | 挂载第 4 张图 + 首个 val 点到达时移除占位（问题3） |
| `web/static/js/app.js` | 硬编码映射 → `CHART_EL` 集中表（问题3） |
| `web/static/js/charts.js` | `ResizeObserver` + rAF 防抖 + 尺寸去重 + `resizeAll`/`size`（问题4） |
| `web/static/css/app.css` | `auto-fit` 网格 + `min-width:0` + `chart-inactive`/`chart-empty`（问题4） |
| `deploy/Dockerfile` | 增加 `openssh-client`（pull 需要） |
| `deploy/compose.yaml` | 新增 `pull` 服务（问题1） |
| `tests/server/test_duration_freeze.py` | **新增** 7 个时长冻结回归用例（问题2） |
| `tests/server/test_collector_pull.py` | **新增** 17 个 pull 采集器用例（问题1） |
| `tests/web/js_charts_resize_test.js` | **新增** 尺寸自适应 + 第 4 图 JS 测试（问题3/4） |
| `tests/web/test_incremental.py` | 接入上述 JS 测试 + 模板断言（问题3/4） |
| `docs/recon/pull-topology-20261010.md` | **新增** 拉取拓扑实测侦察（含早期误判更正） |

---

## 8. 复现命令

```bash
cd /Users/zliang/training-live/trainlive

# 单元测试
.venv/bin/python -m pytest tests/web -q            # 206 passed
.venv/bin/python -m pytest tests/client -q         # 202 passed
TRAINLIVE_TEST_DSN="postgresql://trainlive:trainlive@127.0.0.1:15432/trainlive" \
  .venv/bin/python -m pytest tests/server/test_duration_freeze.py tests/server/test_collector_pull.py -q

# JS 测试
node tests/web/js_charts_resize_test.js web/static/js/charts.js   # ok:true
node tests/web/js_charts_test.js        web/static/js/charts.js

# pull 采集器（干跑，不写库）
PYTHONPATH=server:client python -m app.collector_pull --once --dry-run \
  --key /path/to/pull_key --nodes "cp0=172.16.9.20:60722,npu1=172.16.9.20:60622"

# 生产核对（cpu75，密码经文件管道，不落回显）
ssh cpu75 'cd /home/liangzhu/trainlive-prod && \
  docker compose ps && \
  docker compose logs --tail=20 pull && \
  docker compose exec -T postgres psql -U trainlive -d trainlive -tAc \
  "SELECT node_id, count(*) FROM hw_samples WHERE run_id='"'"'__node_monitor__'"'"' GROUP BY node_id;"'
```
