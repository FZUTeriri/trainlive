# trainlive —— 自建训练可视化平台 · 建设方案（v1，待审批）

> 编制：Lead（含 3 名侦察/设计智能体的实机核实结论）
> 日期：2026-10-08
> 事实基础：所有"实机"结论均来自本次 ssh/docker 实测，非纸面推断；证据见附录 A 三份报告
> 状态：**待用户审批**（审批后冻结接口契约并启动执行团队）

---

## 0. 一页速览

**做什么**：一个容器化部署在 cpu75 的**训练可视化平台** `trainlive`，浏览器打开即看：
训练实时曲线（loss/val_loss/lr/grad_norm vs step）、**全部节点 × 全部 NPU 卡的运行状态**、
每个训练的系统配置与超参、模型存档（一键搬运）、数据集条目录入与只读查看。
训练侧**零侵入**：不改 MindSpeed-MM 一行源码，只加一个纯标准库的 python 包。

**不做什么（v1 明确排除）**：启动训练 / 编辑训练（需要账号体系，放二期）；不做用户注册登录体系；
不替代 MLflow（**并存**，`mlflow-prod` 一个文件都不动）。

| 项 | 结论 |
|---|---|
| 部署机 | cpu75（openEuler 22.03 aarch64，128 核 / 459 GB 可用 / 根盘剩 106 GB / `/share` 剩 1.4 TB） |
| 部署形态 | 独立 compose 项目 **`trainlive-prod`**（nginx + api + postgres + cron），目录 `/home/liangzhu/trainlive-prod` |
| 入口 | 校园网 **`https://10.26.15.53:15001`**（实测 29 ms，比走 WireGuard 快 8–10×）；集群内 `https://172.16.12.75:15001` |
| 证书 | 复用 mlflow 的内部 CA 签新证书（浏览器已信任过，零额外安装）；**必含 3 个 IP SAN**（内部域名不解析） |
| 数据库 | PostgreSQL 16（本地已有镜像），数据目录在**根盘 docker 卷**；**绝不放 `/share`**（`nfs4 hard` 挂载，抖动会把写库进程卡成 D 状态） |
| 归档目标 | **`/share/users/liangzhu/trainlive-archive/`**（已实测可写，需部署时创建） |
| 客户端 | 纯 Python 标准库**零依赖**包 `trainlive`（CP0 无公网 PyPI，且历史上装 mlflow 把 protobuf 降级过，不能再动训练环境） |
| 传输 | HTTPS + 单端点**批量 POST + gzip JSON** + 本地磁盘 WAL 离线缓冲；上报失败**永不**影响训练 |
| 通道 | **训练指标**、**硬件状态**、**事件**三条独立通道，采样间隔各自可调 |
| UI 刷新 | 增量轮询 2 s（gzip 后 0.6–2 KB/次）；SSE 列二期 |
| 代码仓库 | 本工作区子目录 **`trainlive/`**，git 版本控制，`main` + 短分支 |
| 人力 | Lead + 6 名智能体（服务端 / 客户端 / 前端 / 部署归档 / 独立验证 / 节点接入） |
| 工期 | 关键路径 **4–5 个工作日**（P0 契约 0.5d → P1 记录链路 1d → P2 UI 1d → P4 真实节点验收 0.5–1d） |

**需要你拍板的 6 件事**见 §13（都有推荐默认值，你可以只回"按推荐执行"）。

---

## 1. 背景、目标与边界

### 1.1 为什么自建
MLflow 的界面信息架构面向通用 MLOps（Run 列表 → 参数 → 指标 → 工件四层跳转），
对我们真正关心的三件事——**这次训练现在怎么样、卡在干什么、模型存哪了**——路径都太长；
且它的 metric 模型是 `(run, key, step)` 标量，表达"某时刻 8 张卡各自的利用率/显存/温度"
要么摊成 80 条独立曲线（丢失"同一次采样"的原子性），要么塞进工件，都不好用。

### 1.2 与 MLflow 的关系（重要）
**并存，互不打扰。** `trainlive` 作为新的"主记录面"，`mlflow-prod` 保持现状继续服务已有实验；
本方案**不修改 `mlflow-prod` 目录下任何文件**（只读复用其 CA 证书与 nginx 配置写法）。
现有 `mlflow_trace.py`/`mlflow_env.sh` 在 CP0 上保留不动，随时可回退。

### 1.3 v1 范围（对齐你的 5 条诉求）

| 你的诉求 | v1 交付 |
|---|---|
| 0. 容器化部署 + WebUI 看实时与历史 + 接收 NPU 机记录 | ✅ compose + nginx TLS + 6 个页面 + 上报接收端 |
| 1(a) 系统配置信息 | ✅ 每 run 一份节点级配置快照（OS/CPU/内存/驱动/CANN/NPU 型号/网卡/拓扑/挂载/环境变量白名单） |
| 1(b) 全部节点全部 NPU 卡运行状态，独立通道、间隔可调 | ✅ 逐节点逐卡（util/HBM/温度/功耗/AICore/HBM 带宽），独立通道 + 三层可调间隔 |
| 1(c) 超参（lr 等） | ✅ 摘要白名单 + 训练 YAML 全文只读查看 |
| 1(d) 损失 train/val vs step | ✅ 同 step 空间对齐曲线 |
| 1(e) 梯度 grad_norm vs step | ✅ 同上 |
| 1 之外的其它信息 | ⏸ 不进 UI（schema 预留 `extra` 命名空间） |
| 2. 不改训练框架 / 格式统一 / 集成 python 包 | ✅ 纯标准库包 `trainlive`，两种用法：sidecar CLI（零侵入）或 `import`（打点） |
| 3. 模型记录存档 + 一键存档 | ✅ 产物登记 + 后台归档作业 + 校验 + 断点续传；**默认不删源目录** |
| 4. 数据集记录查看 + 元信息 + yaml/json 只读高亮 | ✅ 数据集条目 + 元信息 + CodeMirror 6 只读高亮查看器 |
| 5. 启动训练 / 编辑训练 | ❌ 二期（依赖账号体系）；v1 只读 + 少量管理员动作 |

---

## 2. 实机事实基础（本次侦察核实，非推断）

### 2.1 cpu75（部署机）

| 事实 | 实测值 | 对方案的含义 |
|---|---|---|
| 资源 | 128 核、502 GB 内存（459 GB 可用）、根盘 `/` 剩 **106 GB**、`/share` NFS 剩 **1.4 TB** | 平台配额 2–4 CPU / 4–8 GiB 足够 |
| 端口 | **15001 空闲**（实测 bind OK）；20000/20081 已占 | 平台入口定 15001 |
| `10.26.15.53` | **不是本机 IP**，是校园侧 1:1 NAT（临时监听 172.16.12.75:16000 后经 NAT 可连通） | **禁止 bind 该地址**；只绑 `172.16.12.75`。新端口免报备即可从校园访问 |
| 访问性能 | `10.26.15.53:15000` = **29 ms**；`172.16.12.75:15000` = 222–352 ms | 浏览器入口推荐前者，集群内用后者 |
| 证书 | 内部 CA `/home/liangzhu/mlflow-prod/certs/ca.key`（0600 可读），CA 有效至 2036 | 直接复用签新证书，浏览器零额外信任成本 |
| 内部域名 | `*.cpu75.internal` **不解析** | 证书 SAN 必须含 3 个 IP，UI 里不放域名链接 |
| 镜像构建 | `docker pull python:3.12-slim` 走 mirror **33.5 s 成功**；`docker.io` 直连不通；容器内 pip 通 | 能在线构建；仍做 wheelhouse 离线兜底 |
| 宿主 Python | **3.9.9** | 宿主机脚本别用 3.10+ 语法；容器内用 3.12 |
| 定时任务 | liangzhu **无 crontab 权限**、无 systemd 写权限；先例 `swanlab-logrotate` 用容器内 cron | 备份/降采样一律用 sidecar cron 容器 |
| 时间 | chrony 已同步（偏差 0.2 ms） | 服务端时间可信 |

### 2.2 NPU 训练侧（cp0 / npu1 / npu5 / npu6）

| 事实 | 实测值 | 对方案的含义 |
|---|---|---|
| 节点拓扑 | `10.26.15.52` 上多台不同物理机经 NodePort 映射。**2026-10-22 接入 trainlive 的 4 台**：`cp0`(:60722)、`npu1`(:60622)、`npu5`(:60822)、`npu6`(:60922)，均 8 卡（doctor 实测 卡数=8）；`QWEN6`(:60122，4 卡) **不在本平台清单** | 平台必须"每节点各自采集"；**卡数不能写死 8**（历史上有 4 卡节点） |
| 节点形态 | 训练跑在 **k8s Pod** 里（`kubepods.slice/cri-containerd`），Pod 名形如 `mindspeed-cp0-d86b8797c-qkqqc`（含 ReplicaSet 哈希）；`10.26.15.52` 的 SSH NodePort 在 known_hosts 里**历史上出现过 17 个不同端口** | Pod 名/入口端口**都会变** → 节点身份必须显式配置；平台不能被地址变化卡死 |
| 节点身份（关键坑） | `/etc/machine-id` 在 CP0 与 NPU1 上**完全相同**（镜像烘焙值）；`hostname` 命令不存在；Pod IP 重建即变 | **禁止用 machine-id / hostname / Pod IP 当节点主键**；用「显式 `node_id` + `/sys/class/dmi/id/product_serial` 兜底 + `boot_id` 作运行实例 ID」 |
| 卡身份 | 三台机器 8 卡 bus-id **逐卡完全一致**（同型号同槽位），但逐卡 **Serial Number 两两不同** | 卡主键用 **(节点 serial, 卡 serial)**，**不能用 bus-id 或卡序号** |
| 采集成本 | `npu-smi info` **1.22 s**；`-t usages -i N` 逐卡 8 次 **6.15 s**；`-t common` 逐卡 8 次 4.90 s | 必须**分层采样 + 后台线程**，见 §4.4 |
| 权限 | `npu-smi` **必须 root** | sidecar 以 root 跑（节点容器内本就 root） |
| 训练产物 | `/home` 是 NFS `172.16.8.100:/AI_space/...`（40 TB，余 8.9 TB）；**未挂 `/share`**；容器内**无 rsync**，有 scp/ssh/curl/wget | 归档**不能**走"节点内 NFS 拷贝"；主路径 = 节点侧 agent 分块 HTTPS 上传 |
| checkpoint 实测 | `iter_0000809` = **33 GB / 137 文件 / 单文件最大 274 MB**，且与其它 iter **存在硬链接**（link count = 2） | 归档必须**内容寻址去重**，否则每存一个 iter 就 33 GB；见 §7 |
| 日志格式 | iteration 行已拿到真实样例（单行含 loss/lr/grad_norm/耗时/batch）；`Saved checkpoint to ./save_path/iter_0000030`；**成功结束没有哨兵行**（失败才有 `FAILED`+`ERR99999`）；**本次日志中未发现 val loss 行** | 解析器沿用现有正则；**val 曲线设计降级路径**（无验证配置时显示"未启用验证"，不画假线）；结束判定不能依赖哨兵行 |
| ⚠️ 解析器基线过期 | **CP0 上的 `mlflow_trace.py` 是 58207 B 的新版，工作区副本只有 21906 B（已过期）** | **P0 必须先取回 CP0 版本作为解析器基线**，否则新客户端会重复踩已知坑 |
| 归档搬运方式 | 容器内**无 rsync**，`/dev/shm` 仅 **64 MB** | **禁止 `cp -r`**（会丢硬链接、体积膨胀数倍）；137 个文件天然分片，逐文件流式上传 + 硬链接感知 |
| 网络 | CP0 → `172.16.12.75:15000` 已实测 200（同主机同网段，15001 风险低，待端口恢复复核） | 上报走 `172.16.12.75:15001` |

> ⚠️ **当前阻塞**：2026-10-08 00:40 起，`10.26.15.52` 上全部 NodePort（60122/60622/60722/60922）
> TCP refused（`ping` 通、cpu75 正常）→ 疑似 k8s Pod 重调度。已按红线停止密集探测。
> **影响**：不影响开发（可全链路模拟节点），只影响"真实节点接入"这一步。见 §12-R1。
> ✅ **已解除（2026-10-22）**：四台节点（cp0 / npu1 / npu5 / npu6）已全部完成 client 0.1.1 部署、doctor 验收与真实上报冒烟。

---

## 3. 总体架构

```
      NPU 训练节点 (cp0 / npu1 / npu5 / npu6)                     cpu75  (校园网 10.26.15.53)
┌───────────────────────────────────────────┐      ┌──────────────────────────────────────────────┐
│  MindSpeed-MM 训练进程（源码零改动）        │      │  docker compose 项目 trainlive-prod          │
│        │ stdout tee                        │      │                                              │
│        ▼                                   │      │   ┌───────────────────────────┐              │
│   logs/train_*.log                         │      │   │ nginx (TLS, http2, gzip)  │              │
│        │ tail                              │      │   │  172.16.12.75:15001→443   │              │
│   ┌────▼──────────────────┐   HTTPS 批量    │      │   └───────┬───────────────────┘              │
│   │ trainlive (stdlib)    │   POST + gzip   │      │           │ /api/v1/*   /            │
│   │  ├ 日志解析→metrics   │───────────────►│──────┼──────────►│                          │
│   │  ├ npu-smi→hw.sample  │  :15001         │      │   ┌───────▼────────┐   ┌──────────────┐  │
│   │  ├ 系统快照→sys       │                 │      │   │ api (FastAPI)  │──►│ postgres 16  │  │
│   │  └ 本地 WAL 离线缓冲   │                 │      │   │  2–4 cpu/4 GiB │   │  根盘 docker │  │
│   └───────────────────────┘                 │      │   └───────┬────────┘   │  命名卷       │  │
│                                             │      │           │            └──────────────┘  │
│   ┌───────────────────────┐   分块上传       │      │   ┌───────▼────────┐                     │
│   │ trainlive archiver-   │───────────────►│──────┼──►│ archiver       │                     │
│   │ agent（一键存档时启动） │  断点续传+校验   │      │   │ 作业状态机      │                     │
│   └───────────────────────┘                 │      │   └───────┬────────┘                     │
└───────────────────────────────────────────┘      │           ▼                              │
                                                    │   /share/users/liangzhu/                  │
   浏览器 ── https://10.26.15.53:15001 ────────────►│     trainlive-archive/  (1.4 TB 可用)     │
                                                    │   ┌──────────────┐                        │
                                                    │   │ cron sidecar │ 备份/降采样/保留/巡检   │
                                                    │   └──────────────┘                        │
                                                    └──────────────────────────────────────────────┘
```

**关键设计取舍（每条都有理由）**

1. **一切"推送"（push），不依赖任何 inbound 访问节点**。节点是 k8s Pod、地址会变、没有 rsync、
   cpu75→节点 ssh 未打通；而节点→cpu75 的 HTTPS 已证实可行（MLflow 就是这么用的）。
   所以指标、硬件、归档全部由节点侧主动推送，平台不需要 ssh 进节点。**这是本方案最重要的鲁棒性决策。**

   > ⚠️ **2026-10-10 变更（用户决策，已实机验证）**：本条的前提**已被推翻并修改**。
   > 用户要求"四个机子实时监控，和训练无关，不训练时也定时抽取，**由 cpu75 侧发起**"，
   > 即明确选择**纯 pull**。实机复核：
   >   * cpu75 → `172.16.9.20:{60722,60622,60822,60922}` **全部可达**，SSH 已用
   >     **受限专用密钥**打通（`restrict,command="npu-smi info"`，只能跑这一条命令）；
   >   * 原"ssh 未打通"的结论基于旧地址（Pod IP 会变）；**稳定入口是 `172.16.9.20` + 端口**
   >     （4 节点共用 IP，靠端口区分）。
   > 故现状为 **push 为主、pull 补位**：
   >   * **push 不变**：训练中的指标仍由节点侧 sidecar 推送（零侵入、不影响训练）；
   >   * **pull 新增**：`trainlive-pull` 容器（cpu75）定时 ssh 拉取 4 节点硬件，
   >     与训练**完全解耦**，因此**不训练时也有监控数据**；
   >   * **新增出网依赖**：cpu75 需能访问上述 4 个端口。
   > 动机：纯 push 下"两机训练只有 rank0 起了 sidecar"导致**第二台机器 8 卡无记录**
   > （用户报告的问题 1）。详见 `docs/recon/fix-report-20261010.md` 与
   > `docs/recon/pull-topology-20261010.md`。
2. **独立 compose 项目**，命名统一 `trainlive-` 前缀（cpu75 上已有 29 个容器、14 个网络，
   且存在同名近似容器 `npu-collector`、`hpc-stats`，必须避免撞名）。
3. **只读优先**：v1 唯一写操作是"节点上报"与"管理员触发归档/登记"，其余全只读。

---

## 4. 记录格式与传输（核心设计）

### 4.1 统一格式：版本化 JSON 信封 + 8 种记录类型

所有上报走**同一个端点** `POST /api/v1/ingest`，外层信封统一，内层按 `kind` 分派：

```json
{
  "schema_version": "1.0",
  "batch_id": "5c9f2a1e-8d3b-4a7e-9f10-2b6c4d8e0a11",
  "node_id": "cp0",
  "sent_at": "2026-10-08T00:31:01.123+08:00",
  "clock_offset_ms": -12,
  "records": [ { "kind": "metrics", "run_id": "...", "seq": 42, "...": "..." } ]
}
```

| `kind` | 内容 | 通道 |
|---|---|---|
| `run.register` | run 元信息、项目、节点列表、启动时间、脚本/配置摘要、超参白名单 | 控制 |
| `run.heartbeat` | 心跳 + 时钟校正 | 控制 |
| `run.finish` | 结束状态、最终 step、耗时 | 控制 |
| `metrics` | `train/loss`、`val/loss`、`train/learning_rate`、`train/grad_norm`、`train/iteration_time_s`、`train/consumed_samples`、`train/global_batch_size`（按 step） | **训练通道** |
| `event` | checkpoint 落盘、验证完成、异常/结束 | 训练通道（不攒批，立即发） |
| `hw.sample` | 逐节点逐卡：util/HBM used/total/pct/温度/功耗/AICore/AIVector/HBM 带宽/CtrlCPU + 间隔 `interval_s` | **硬件通道（独立）** |
| `sys.snapshot` | 节点系统配置快照（OS/CPU/内存/驱动/CANN/NPU 型号/网卡/拓扑/挂载） | 控制（每 run 一次 + 变更时） |
| `asset.register` / `dataset.register` | 模型产物 / 数据集条目登记 | 控制 |

**规范硬化**（避免以后打架）：全部 `snake_case`；**单位进字段名**（`_s`/`_ms`/`_bytes`/`_pct`/`_celsius`/`_watts`）；
时间戳三元组（带时区 `ts` + `ts_unix_ms` + `mono_ns`）；每流单调 `seq`；
**采不到用 `null`，禁止用 0 冒充**；服务端必须忽略未知字段（前向兼容）。

### 4.2 幂等与"丢点可见"

- 客户端每批一个 `batch_id`（UUID4）；服务端 `ingest_batches.batch_id` 唯一 → **重复提交是字节级无操作**。
- `hw_samples` 唯一键 `(run_id, node_id, sample_seq)`；`metric_points` 主键 `(run_id, stream, step, metric)` 取 LWW。
- 服务端按 `seq` 缺口检测 → UI 上明确显示"丢点 N 个"，而不是画一条假曲线。

### 4.3 时钟漂移
`POST /api/v1/time` 三次取样取最小 RTT 估 offset，EWMA 平滑；偏差 > 2 s 在 UI 打角标。
曲线对齐**不依赖两台机器时钟一致**（CP0 与 cpu75 的 NTP 情况待复核，设计上先免疫）。

### 4.4 硬件通道：分层采样（**由实测耗时倒推**）

| 层 | 命令 | 内容 | 实测耗时 | 默认间隔 |
|---|---|---|---|---|
| A 快层 | `npu-smi info`（一次拿全部卡） | 每卡：健康/功耗/温度/HBM 用量·总量·占比 | **1.22 s** | 15 s |
| B 慢层 | `npu-smi info -t usages -i N`（逐卡） | 真实 AICore/NPU 利用率、AIVector、HBM 带宽、CtrlCPU | **6.15 s / 8 卡** | 5 min（**轮转**：每 tick 抽 2 张卡 → 全卡 4 个 tick 内刷新） |
| C 静态 | `npu-smi info -t board/common` | 型号、序列号、驱动/CANN 版本、拓扑 | 4.90 s / 8 卡 | 每 run 一次 |

> ⚠️ `npu-smi info` 表格里的 **AICore 列恒为 0**（已实测），真实利用率只能走 B 层 —— 这是必须分两层的原因。

采集器启动时**自动基准测试**各子命令耗时，据此自适应选择间隔（保证单次采集开销 < 间隔的 10%）；
采集跑在**独立后台线程**，绝不阻塞训练指标通道。三层间隔均可通过
`CLI 参数 / 环境变量 / 服务端 hint`（UI 上"采集间隔"输入框）调整。

### 4.5 传输与缓冲（绝不阻塞训练）

- **批量**：metrics 攒 20 条或 2 s；hw 攒 8 条或 5 s；事件立即发；心跳 30 s。
- **单批体积**（算术）：单条 hw.sample ≈ 3.0 KB（key 重复率 >85%），gzip ≈ **300 B**；
  8 条一批 ≈ 2.4 KB；@15 s ⇒ 平均 **0.16 KB/s**。**即使节点到 cpu75 只有 1 Mbps，也占用不到 0.2%。**
- **离线 WAL**：本地磁盘 `pending/inflight/dead` 三态文件队列；断网时数据落盘不丢，
  恢复后按 `batch_id` 幂等重放。队列有上限，超限按优先级丢弃（P0 事件永不丢）。
- **零依赖**：`urllib.request`/`http.client` + `gzip` + `ssl` + `json`；**不使用 `requests`**
  （CP0 上已踩过"certifi 不读系统 CA → 表现为静默挂起"的坑，我们自己显式传 `cafile`）。
- **训练侧线程模型**：训练线程只做 `queue.put_nowait()`，所有网络/磁盘 IO 在 daemon 线程；
  所有异常吞掉并计数；`atexit` 最多等 2 s。**上报层任何故障都不可能中断训练。**

### 4.6 认证
- **上报**：每节点一个 `Authorization: Bearer <node_token>`（服务端只存 `sha256`，可单节点吊销）。
  节点侧存 `/root/.trainlive_token`（0600，与现有 `/root/.mlflow_cp0_cred` 同习惯），**绝不走命令行参数**。
- **UI**：见 §13-D1（推荐 nginx basic-auth 单只读账号，一行配置；也可一键改成完全开放）。

---

## 5. 客户端包 `trainlive`（训练侧，零侵入）

**两种用法，同一个内核：**

```bash
# 用法一：零侵入 sidecar（推荐，不改训练脚本一行）
tee logs/train_$(date +%Y%m%d_%H%M%S).log      # 训练照旧
python3 -m trainlive sidecar \
    --node cp0 --log logs/train_*.log \
    --config config.yaml --script finetune.sh \
    --run-name qwen36-35b-$(date +%m%d-%H%M) \
    --hw-interval 15 --hw-deep-interval 300
```

```python
# 用法二：训练脚本里 import（自动采集 + 手动打点）
import trainlive
run = trainlive.init(project="qwen36-35b", name="exp-001", config="config.yaml",
                     hw=True, hw_interval=15)     # 非阻塞，失败也不抛
run.log_metrics({"train/loss": 0.42, "train/grad_norm": 1.7}, step=1200)
run.log_event("checkpoint.saved", iter=1200, path="/home/.../iter_0001200", bytes=35_400_000_000)
run.finish()
```

- **零第三方依赖**，单目录可 `tar` 打包 `scp` 到节点（CP0 无公网 PyPI）；
  同时提供纯 python wheel（`pip install --no-index --find-links` 离线可装）。
- 8 个 rank 都 `import` 时，用本地盘 `fcntl.flock` 选主，**只有 1 个进程上报 NPU 指标**（避免 8 倍冗余）。
- 与 MLflow 并存：transport 层预留 `sinks=[trainlive, mlflow]`，默认只启用 `trainlive`。

---

## 6. 服务端与 UI

**技术栈**：FastAPI + SQLAlchemy + PostgreSQL 16；Jinja2 模板 + HTMX + **ECharts（本地内置，不走 CDN）**
+ CodeMirror 6 只读高亮。**无前端构建步骤**（不需要 npm/Vite），部署即所见。

| 页面 | 要素 |
|---|---|
| P1 总览 | 正在跑的 run 卡片（实时 loss / 当前 step / 进度 / 节点数 / 卡数 / 健康色）、最近 run、归档容量条 |
| P2 Run 列表 | 按项目/状态/时间筛选，可对比勾选，显示最终 loss、是否已归档 |
| P3 Run 详情（核心） | ① 训练曲线：loss(train/val) vs step、lr vs step、grad_norm vs step（同一 step 轴，可框选缩放）② 系统配置快照表 ③ 超参 + YAML 只读查看 ④ 事件时间线（checkpoint 落盘/验证/异常）⑤ 产物与归档状态/一键存档 |
| P4 硬件监控 | 节点 × 卡矩阵热力图（利用率/显存/温度三视图切换）、逐卡时序曲线、采集间隔显示与调整、丢点提示 |
| P5 模型归档 | 产物列表（路径/大小/文件数/校验状态/归档位置）、归档作业状态机与进度、**容量水位**、源目录清理（二次确认） |
| P6 数据集 | 数据条目卡（名称/版本/路径/大小/条数/哈希/标签/描述）、元信息表、yaml/json 只读高亮查看器 |

**实时刷新**：`GET /runs/{id}/incremental?since_seq=` 增量轮询 2 s（只回增量，gzip 后 0.6–2 KB）。
**不用 SSE**：4 worker 下每个 SSE 连接独占一个 worker（MLflow 已经吃过"慢客户端占满 worker"的亏），
二期如需再开并配 nginx `proxy_buffering off` 专门路由。

---

## 7. 模型记录与"一键存档"

### 7.1 展示
每个 run 显示：产物路径（节点侧原始地址）、大小、文件数、完整性（是否发现 DCP 完成标志）、
归档状态（未归档/排队/传输中 x%/已校验/失败原因）、归档后的平台内地址与校验和。

### 7.2 为什么"一键存档"要特别设计
实测一个 checkpoint = **33 GB / 137 文件**，且**与其它 iter 存在硬链接**；
`/share` 只有 **1.4 TB** ⇒ 全量搬 40 多个 iter 就满。
因此 v1 采用 **内容寻址（content-addressed）去重归档**：按内容哈希只上传"没见过的块/文件"，
硬链接天然去重，同一个 33 GB iter 第二次出现时通常只传增量。归档目标：

```
/share/users/liangzhu/trainlive-archive/
├── blobs/<sha256 前2位>/<sha256>        # 内容寻址，天然去重
├── manifests/<run_id>/<asset_id>.json   # 路径 → blob 映射（含目录与硬链接关系）
├── datasets/                            # 数据集条目（元信息 + 指针）
├── backup/                              # pg_dump 每日备份
└── logs/
```

### 7.3 三种传输模式（按环境自动选）

| 模式 | 前提 | 说明 |
|---|---|---|
| ① 节点内共享存储拷贝 | 节点已挂归档存储 | **本环境不成立**（CP0 未挂 `/share`） |
| ② 服务端 rsync 拉取 | cpu75→节点免密 ssh + 节点有 rsync | **本环境不成立**（节点无 rsync、ssh 通道未打通） |
| ③ **节点侧 agent 分块上传（默认）** | 只要有 HTTPS | 节点 agent 领作业 → 读文件 → 分块 `PUT`（可断点续传）→ 服务端写 blob → 校验 sha256 → 更新 manifest |

模式③ 是"任何环境都能落地"的兜底，也是本环境的**主路径**。特性：
- **断点续传**：按 chunk offset 续传，网络中断/节点重启后继续；
- **限速**：可配置带宽上限，避免打满节点训练网络（`/share` 经 bond1，节点侧走内网）；
- **失败不影响训练**：归档是独立进程，与训练进程完全解耦；
- **默认不删源目录**：搬运完成后只标记"可清理"，删除是**单独按钮 + 二次确认**（避免误删唯一副本）；
- **容量闸门**：归档前检查目标剩余空间，低于水位线**拒绝**入队并告警（不写爆 `/share`）。

---

## 8. 数据集记录

- 数据条目模型：名称、版本、类型（训练/评测）、路径（节点侧/平台侧）、大小、文件数、
  样本数、格式、哈希、来源、标签、描述、负责人、登记时间。
- **元信息**：结构化字段 + 可附加任意元信息文件（`dataset.yaml` / `meta.json`）。
- **只读查看器**：CodeMirror 6，yaml/json 语法高亮 + 行号 + 折叠，**v1 严格只读**（服务端转义，不在前端做渲染信任）。
- 登记方式：CLI（`trainlive dataset add --dir ... --meta ...`）或 UI 表单；v1 不做在线编辑。

---

## 9. 部署方案（cpu75）

### 9.1 目录与文件

```
/home/liangzhu/trainlive-prod/          # 部署目录（与 mlflow-prod 平级，互不影响）
├── compose.yaml                        # 项目名 trainlive-prod
├── Dockerfile                          # python:3.12-slim + wheelhouse 离线安装
├── config/nginx.conf                   # 抄 mlflow-prod 已调优写法（gzip/http2/流式/长超时/timed 日志）
├── config/openssl-server.cnf           # CN=trainlive.cpu75.internal
├── certs/                              # 复用 mlflow CA 签出的 trainlive 证书（0700/0600）
├── secrets/                            # db 密码、admin token、htpasswd（0600，仅引用路径）
├── scripts/{initialize-deployment.sh,backup.sh,smoke-test.sh,verify-perf.sh}
├── wheelhouse/                         # 离线 wheel（可复现构建）
└── backups/                            # 配置历史快照
```

### 9.2 compose 服务

| 服务 | 镜像 | 端口 | 资源 | 说明 |
|---|---|---|---|---|
| `trainlive-nginx` | `nginx:alpine`（本地已有） | `172.16.12.75:15001→443`、`10.13.13.2:15001→443` | 1 cpu / 512 MiB | 唯一对外；两个入口见 `docs/00-交付说明.md`（校园网侧由网关 NAT 到 `10.26.15.53:15001`） |
| `trainlive-api` | 本地构建 `local/trainlive-api:0.1.0-arm64` | 仅容器内 8000 | 2 cpu / 4 GiB | FastAPI + uvicorn (4 worker) |
| `trainlive-postgres` | `repo.swanlab.cn/self-hosted/postgres:16.1`（本地已有） | 仅容器内 5432 | 4 cpu / 8 GiB | 数据在根盘 docker 命名卷 |
| `trainlive-cron` | 同上 api 镜像 | 无 | 0.5 cpu / 256 MiB | 容器内 cron：每日备份、降采样、保留策略、证书到期巡检 |

网络：`trainlive_frontend` + `trainlive_backend(internal)`；全部 `restart: unless-stopped`；
**禁止 `docker compose down -v`**。

### 9.3 证书
用 mlflow 的内部 CA 签 `CN=trainlive.cpu75.internal`，
SAN = `DNS:trainlive.cpu75.internal, DNS:cpu75, IP:172.16.12.75, IP:10.26.15.53, IP:10.13.13.2`，
RSA3072/SHA256/**825 天**（与现有证书同规格）。
**只读复用** `mlflow-prod/certs/ca.{crt,key,srl}`，不修改 mlflow-prod 任何文件。

### 9.4 备份与保留
- 每日 `pg_dump` → `/share/users/liangzhu/trainlive-archive/backup/`（保留 7 份），由 cron 容器执行；
- 原始硬件采样保留 **90 天**，另有**分钟级聚合永久保留**；指标点（step 级）永久保留；
- 每日容量巡检：归档用量 > 水位线告警到 UI 顶部横幅。

---

## 10. 代码仓库与工程规范

```
trainlive/                       # ← 本工作区子目录，git init
├── README.md                    # 5 分钟上手：部署、接入、排障
├── docs/
│   ├── 01-architecture.md       # 本方案（收敛版）
│   ├── 02-record-schema.md      # Schema v1（字段级 + DDL）
│   ├── 03-api-contract.md       # REST 端点契约（冻结，实现方不得单方面改）
│   ├── 04-deployment.md         # 部署/运维手册
│   └── 05-acceptance.md         # 验收报告（含实测数据）
├── client/trainlive/            # 纯标准库客户端包
├── server/                      # FastAPI 服务端（app/ + migrations/）
├── web/                         # Jinja2 模板 + 静态资源（内置 ECharts / CodeMirror）
├── archiver/                    # 归档 worker + 节点侧 agent
├── deploy/                      # compose / nginx / Dockerfile / 证书脚本 / cron
├── tools/                       # CLI：发 token、登记数据集、归档、体检
└── tests/                       # pytest + e2e 冒烟
```

- 版本控制：`git init`，主分支 `main`；每个智能体在独立分支工作，Lead 负责合并与最终验收。
- 所有密钥/token/index 不入库（`.gitignore` 覆盖 `secrets/`、`certs/`、`*.key`、`*.token`）。
- 测试：`pytest`（服务端 + 客户端单元）+ 端到端冒烟脚本（模拟节点 → 上报 → 查询 → UI 断言）。

---

## 11. 执行计划与团队分工

### 11.1 阶段（关键路径 P0→P1→P2→P4）

| 阶段 | 内容 | 产出 | 依赖 |
|---|---|---|---|
| **P0 契约与骨架**（0.5 d，Lead） | git 初始化、目录骨架、**冻结 Schema v1 与 API 契约**、部署链路打通（证书 + nginx + hello 页 + compose up）、**节点可达则取回 CP0 最新 `mlflow_trace.py` 作解析器基线** | `docs/02`、`docs/03`、`https://10.26.15.53:15001` 返回 200 | — |
| **P1 记录链路**（1 d，并行 3 人） | 服务端 ingest+查询 API+DB；客户端包（sidecar + import + WAL）；模拟节点灌数据 | 端到端：模拟 3 节点 → DB 有数据 → 增量 API 正确 | P0 |
| **P2 UI**（1 d，2 人） | 6 个页面 + ECharts 曲线 + 硬件矩阵 + 增量轮询 | 浏览器可看实时曲线与硬件状态 | P1（用契约可先并行） |
| **P3 归档与数据集**（1 d，1 人） | 内容寻址归档 worker + 节点 agent + 数据集条目 + 只读查看器 | 一键存档跑通（小文件模拟 → 真实 33 GB 待 P4） | P1 |
| **P4 真实节点接入与验收**（0.5–1 d，2 人） | 部署客户端到 CP0/NPU1/QWEN6；一次真实（短）训练端到端；独立验证；文档 | `docs/05` 验收报告 + 真实曲线 | P1/P2/P3 + **节点可达** |

### 11.2 团队与写范围（互不重叠）

| 角色 | 成员 | 写范围（互斥） | 职责 |
|---|---|---|---|
| Lead | 本会话 | `trainlive/docs/**`、`trainlive/README.md`、合并与最终验收 | 契约冻结、集成、仲裁、对用户汇报 |
| 服务端 | `record-design`（复用，已深谙 schema） | `trainlive/server/**`、`trainlive/tests/server/**` | ingest/查询 API、DB、迁移、降采样 |
| 客户端 | `client-pkg`（新建） | `trainlive/client/**`、`trainlive/tests/client/**` | 零依赖包、sidecar、WAL、npu-smi 采集 |
| 前端 | `web-ui`（新建） | `trainlive/web/**`、`trainlive/tests/web/**` | 模板/HTMX/ECharts/CodeMirror/6 页面 |
| 部署与归档 | `cpu75-infra`（复用，已知 cpu75） | `trainlive/deploy/**`、`trainlive/archiver/**`、`trainlive/tools/**` | compose/证书/nginx/备份、归档 worker、CLI |
| 节点接入 | `cp0-recon`（复用，已知节点） | 节点侧部署脚本（随 `client/` 交付，不冲突） | 节点部署、真实训练接入、日志格式复核 |
| **独立验证** | `verifier`（新建，不写产品代码） | `trainlive/tests/e2e/**`、`trainlive/docs/05-acceptance.md` | 对抗式验证：契约一致性、幂等重放、断网恢复、**上报不阻塞训练**、性能、容量闸门 |

> 纪律：任何跨范围修改必须先经 Lead；契约以 `docs/03` 为唯一事实源；
> 每个任务在共享任务板上登记**写范围 + 验收标准**，完成后由 `verifier` 或 Lead 复核。

### 11.3 验收标准（v1 完成的定义）

1. `https://10.26.15.53:15001` 可在浏览器打开 6 个页面，无证书警告（已信任 CA 的机器）。
2. 真实（或模拟）训练 run 的 **loss/val_loss/lr/grad_norm vs step** 曲线与日志逐点一致（抽样比对 20 点）。
3. **全部节点全部卡**的利用率/显存/温度/功耗可见，节点/卡数不写死（4 卡与 8 卡都正确）。
4. 采集间隔可在 UI 调整并在 30 s 内生效；采集失败显示"未知"而非 0。
5. **拔网线测试**：断网 5 分钟，训练不受影响；恢复后数据补齐且无重复点。
6. **上报异常注入**：服务端 500 / 证书错误 / 超时，训练进程零影响（用注入测试证明）。
7. 一键存档：小样本端到端通过（传输 → 校验 → 展示）；真实 33 GB checkpoint 通过（P4）；容量闸门生效。
8. 数据集条目可登记、元信息可见、yaml/json 只读高亮正常且**无 XSS**（转义验证）。
9. `docker compose ps` 全 healthy；`mlflow-prod` 与其它服务**零改动**（diff 证明）。
10. 独立验证员出具报告，未通过项有明确结论（不掩盖）。

---

## 12. 风险与缓解

| # | 风险 | 等级 | 缓解 |
|---|---|---|---|
| R1 | **NPU 节点当前 ssh 全 refused**（k8s NodePort 重调度/限流） | 🔴 高 | 开发全程用模拟节点，不阻塞；恢复后立即做 P4；若长期不可用，v1 以"模拟 + 文档 + 一键接入脚本"交付，真实接入另约时间 |
| R2 | 节点是 k8s Pod，地址/名字会变 | 🟠 中 | 节点身份显式配置（`--node cp0`）+ 自动探测兜底 + 记录 DMI 序列号与 boot_id 做关联 |
| R3 | 归档写爆 `/share`（33 GB × N） | 🟠 中 | 内容寻址去重 + 容量闸门拒绝入队 + UI 水位告警 + 保留策略 |
| R4 | `/share` 是 `nfs4 hard` 挂载，抖动会让 IO 卡死 | 🟠 中 | DB 与队列一律不放 NFS；归档写入独立 worker，失败重试不拖垮 UI |
| R5 | 根盘仅剩 106 GB（docker 构建缓存已占 89 GB） | 🟡 低 | 平台镜像保持小（多阶段 + wheelhouse + `--no-cache-dir`）；不引入大镜像；`/share` 承担重资产 |
| R6 | 训练侧上报偷偷影响训练 | 🔴 高 | 架构上 IO 全在 daemon 线程 + 本地 WAL + 异常全吞；**验收项 5/6 必须实测通过**，不接受"设计上不会" |
| R7 | 自签证书/CA 坑（`requests` 不读系统 CA → 静默挂起） | 🟠 中 | 客户端零依赖，显式 `ssl.create_default_context(cafile=...)`；不用 requests；文档写死正确写法 |
| R8 | 硬链接 checkpoint 被按文件逐个搬运导致体积膨胀 | 🟠 中 | 内容寻址 + inode/manifest 记录硬链接关系；搬运前 dry-run 报告预计字节数与去重率 |
| R9 | CP0 无公网 PyPI，客户端包分发受阻 | 🟡 低 | 单目录 tar + 纯 python wheel 双形态；cpu75 侧保留 wheelhouse |
| R10 | 校园 NAT 暴露面：`10.26.15.53:15001` 全校可达 | 🟠 中 | 默认启用 basic-auth（§13-D1）；管理动作需 admin token；不暴露 DB/内部端口 |
| R11 | 与 cpu75 上 29 个现有容器撞名/抢资源 | 🟡 低 | 统一 `trainlive-` 前缀、独立 compose 项目/网络/卷、资源限额；**不碰别人的容器** |
| R12 | 范围蔓延（有人想 v1 就做"启动训练"） | 🟡 低 | §1.3 明确非目标；账号体系与训练启动列入二期 |
| R13 | **CP0 上的 `mlflow_trace.py` 是 58 KB 新版，工作区副本仅 22 KB（已过期）** | 🟠 中 | 节点恢复后**第一件事**是取回该文件作为解析器基线；在取回前，客户端解析器按工作区正则 + 已实测日志样例实现，并把这部分做成可热更新的独立模块 |
| R14 | 当前日志**未发现 val loss 行**（可能是该配置未启用验证） | 🟡 低 | val 曲线做降级路径（显示"未启用验证"），同时保留已知 `validation after iteration N ... validation loss: X` 格式的解析分支；节点恢复后确认是"未启用"还是"格式不同" |
| R15 | 成功训练**没有结束哨兵行** | 🟡 低 | 结束判定用"达到 total_iters + checkpoint 落盘 + 日志静默"三条件组合（沿用现有 sidecar 已踩坑验证过的逻辑） |

---

## 13. 需要你拍板的事项（都有推荐值，可只回"按推荐执行"）

| # | 决策 | 推荐 | 备选 |
|---|---|---|---|
| **D1** | UI 访问控制 | **nginx basic-auth 单只读账号**（团队共享口令，一行配置）。理由：`10.26.15.53:15001` 是整个校园网可达的，裸奔会把所有实验元数据与路径暴露给无关人员 | (a) 完全开放（最省事，但校园网可见）；(b) v1 就做应用内账号登录（工作量 +1 天，为二期铺路） |
| **D2** | 归档容量策略 | **配额 1.0 TB + 超限拒绝 + UI 水位告警**；源目录默认**不删**，删除需二次确认 | 配额可调；也可设"自动清理最旧归档" |
| **D3** | 与 MLflow 的关系 | **并存**：`trainlive` 作主记录面，MLflow 原样保留；CP0 上原有 `mlflow_trace.py` 不删 | 逐步停用 MLflow 上报（需要你确认没有别人还在用） |
| **D4** | 硬件采样默认间隔 | **快层 15 s / 慢层 5 min 轮转**（依据实测采集耗时 1.22 s / 6.15 s） | 可更激进（5 s）但要接受 `npu-smi` 开销；UI 上本来就能改 |
| **D5** | 数据保留 | 原始硬件采样 **90 天** + 分钟聚合永久 + 指标点永久 | 可延长原始保留期 |
| **D6** | 要接入哪些节点 | ~~先接入 CP0 / NPU1 / QWEN6 三台~~ → **2026-10-22 定案并完成**：接入 **cp0 / npu1 / npu5 / npu6** 四台（QWEN6 不接入），四台均已部署验收 | 已按新清单接入完毕 |

**另需你配合的一件事**：P4 需要一次**真实（短）训练**做端到端验收（或等节点恢复后跑一次几分钟的短跑）。
如果近期不方便，v1 可以先以"模拟节点全链路 + 一键接入脚本"交付，真实接入补做。

---

## 附录 A：本次侦察/设计产出（工作区文件）

| 文件 | 内容 | 规模 |
|---|---|---|
| `.planning/cpu75-infra.md` | cpu75 部署侧实机核实（端口/证书/镜像/DB 位置/定时任务，逐条附命令与输出） | 314 行 |
| `.planning/record-design.md` | Schema v1（字段级）+ 28 个 REST 端点 + DDL + 容量算术 + 风险清单 | 2269 行 |
| `.planning/cp0-recon.md` | CP0/NPU 训练侧实机核实（多节点拓扑、节点身份陷阱、采集耗时、日志样例、checkpoint 硬链接、存储与网络、**恢复后补测命令清单**） | 545 行 |

> 本方案审批通过后：`record-design.md` 收敛为 `trainlive/docs/02-record-schema.md`、
> `record-design.md` 的 §6 收敛为 `trainlive/docs/03-api-contract.md`（**冻结**），
> 其余两份作为 `trainlive/docs/recon/` 归档。
