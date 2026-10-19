# 训练可视化平台 —— 统一记录格式 / 传输机制 / UI 信息架构设计草案

| 项 | 值 |
|---|---|
| 文档状态 | **设计草案 v0.9（可直接进入实现）** |
| 任务 | shared task **task-3**（owner `record-design`） |
| 编制时间 | 2026-10-08 |
| 部署侧 | cpu75（openEuler 22.03 aarch64，Docker + compose，已有 `mlflow-prod` 生产栈） |
| 训练侧 | CP0（Ascend 910B4 ×8 / 32 GB HBM / 128 核 / openEuler 24.03，MindSpeed-MM + FSDP，**禁止改框架源码**） |
| 事实来源 | 工作区实测文档（`AGENTS.md`、`mlflow-cp0-trace/README.md`、`mlflow-container-deployment-plan.md`、`Qwen3.6-35B微调验证方案.md`、`cp0_verify/*.yaml`）+ **[cpu75-infra.md](cpu75-infra.md)**（task-2 实机核实，已回填 §10.1）+ 本文件设计的推算（标注"算术过程"处） |
| 回填依赖 | ✅ task-2（cpu75 侧）已回填端口/证书/存储/DB 落盘；⏳ task-1（CP0 侧）待回填：是否挂 `/share`、`npu-smi` 采集耗时、日志样例、时钟差 —— 见 §10 |

> 本文件**只写设计，不含产品代码**；所有"字段级"表格与 REST 端点表按"可照抄实现"的标准书写。
> 凡是推算而非实测的数字，均标注 `[推算]` 并给出算式；凡是待实机确认的，均标注 `[待回填]`。

---

## 0. 结论速览（TL;DR）

| # | 决策点 | 结论 | 一句话理由 |
|---|---|---|---|
| D1 | 客户端依赖 | **纯 Python 标准库，零第三方依赖**（`urllib.request` + `gzip` + `ssl` + `json` + `fcntl`） | CP0 无公网 PyPI；历史上装 mlflow 已把 `protobuf 7.36.1→6.33.6`，不能再动训练环境 |
| D2 | 记录格式 | **版本化 JSON 信封 + 8 种记录类型**（`run.register`/`run.heartbeat`/`metrics`/`event`/`hw.sample`/`sys.snapshot`/`asset.register`/`dataset.register`），`schema_version="1.0"` | 单文件 JSON 契约便于服务端校验、加字段不破坏兼容 |
| D3 | 传输 | **HTTPS + 单端点批量 POST + gzip JSON**，落盘 WAL 离线缓冲，失败永不阻塞训练 | 与 stdlib 能力完全对齐；行协议/WebSocket/MQ 各自需要额外服务端组件或客户端依赖（§3.1） |
| D4 | 通道隔离 | **硬件通道与训练指标通道完全独立**：独立采样间隔、独立批、独立丢弃优先级、独立端到端背压 | 用户诉求 1(b) 明确"独立采集通道、采集间隔可调"；NPU 采样比日志解析慢一个量级，混在一起会互相拖累 |
| D5 | 去重/幂等 | 客户端 `batch_id`(UUID4) + 每流单调 `seq`；服务端 `ingest_batches.batch_id` 唯一 + `hw_samples(run_id,node_id,sample_seq)` 唯一 + `metric_points(run_id,stream,step,metric)` 主键（LWW by seq） | 重复提交是**字节级无操作**，断网重放不产生重复点 |
| D6 | 时钟 | 三时间戳（`ts` 带时区 / `ts_unix_ms` / `mono_ns`）+ 客户端 NTP 式 offset 校正（`POST /time` 三次取样取最小 RTT，EWMA α=0.2） | 曲线对齐不依赖两台机器时钟一致；偏差 >2 s 在 UI 打角标 |
| D7 | 8 rank 去重 | sidecar 与训练进程解耦（**1 节点 1 采集进程**）；`import` 模式下用 `fcntl.flock` 在**本地盘**上做节点级 leader 选举 | NPU 指标是"每节点每卡"的事实，8 个 rank 各报一份是 8 倍冗余 + 8 倍写冲突 |
| D8 | 客户端形态 | 一个包 `trainlive`，两种用法：`python3 -m trainlive sidecar ...`（零侵入）与 `import trainlive`（自动采集 + 手动打点），共用同一 transport/buffer | 用户诉求 2 的"两种用法"必须是同一个内核，否则指标口径会漂移 |
| D9 | 服务端 | **新建独立 compose 项目 `trainlive-prod`**（nginx + api + postgres），**不改动 `mlflow-prod`** | AGENTS.md 红线 1；且 MLflow 的 run/metric 模型装不下"逐卡硬件通道 + 归档作业 + 数据集条目" |
| D10 | 数据库 | **PostgreSQL 16（独立容器，数据目录在根盘）**；遥测元数据年增长 < 1 GB，根盘余量足够；**禁止把 DB 放在 `/share`(NFS)** | NFS 上 SQLite/PG 的文件锁语义不可靠；遥测数据量小，不需要 NFS 的大容量 |
| D11 | 实时刷新 | **v1 = 增量轮询**（`GET /runs/{id}/incremental?since_seq=`，2 s 一次，只回增量，gzip 后 0.1–2 KB）；**SSE 列为二期** | 4 个 gunicorn worker 下 SSE 每连接占一个 worker（§5.3 的取舍） |
| D12 | 容量主角 | 遥测不是问题：满配长训全程 ≈ **0.1 GB**；**1 个 DCP checkpoint = 131 GB** ≈ 遥测的 1300 倍 | `/share` 1.4 TB ⇒ 只能放约 8–10 个 checkpoint（留 20% 余量），保留策略必须打在 checkpoint 上，而不是指标上 |
| D13 | 归档路径 | 三模式决策树：①CP0 已挂 `/share` ⇒ 节点侧 NFS 内拷贝（首选）②cpu75→CP0 免密 ssh ⇒ 服务端 `rsync -e ssh` 拉取 ③兜底：节点侧 agent 领任务 + 分块 HTTPS 上传 | ①最快且不占 cpu75 带宽；③零凭据可断点续传，作为任何环境都能落地的兜底 |
| D14 | v1 边界 | **只读展示**；唯一写操作 = 「一键存档」+「数据集/资产登记」；不做启动/编辑训练、不做账号管理（UI 用 nginx `auth_basic` 单账号） | 用户诉求 5 明确"第一版不做（需要账号管理）" |

---

## 1. 范围与约束

### 1.1 用户诉求 → 本文档章节映射（完整性检查）

| 诉求（原文要点） | 落点 | 覆盖方式 |
|---|---|---|
| 0. 容器化到 cpu75 + WebUI 看实时与历史 + 接收 NPU 机记录 + 参考 MLflow 形式 | §3、§5、§6 | 传输/接收端（§3.2、§6.2）、UI 页面地图（§5.1）；容器编排细节由 Lead 汇总 task-2 结论 |
| 1(a) 系统配置信息 | §2.6 `sys.snapshot` | 节点级静态快照（OS/CPU/内存/驱动/CANN/NPU 型号/网卡/拓扑/挂载） |
| 1(b) 全部节点全部 NPU 卡运行状态，**独立采集通道、间隔可调** | §2.5 `hw.sample`、§3.4 | 独立 stream + `interval_s` 逐样本上报（服务端据此画阶梯线）+ 三层可调：CLI/env/服务端 hint |
| 1(c) 超参（lr 等） | §2.2 `run.register.config`、§2.7 `asset.register(kind=config.yaml)` | 摘要（白名单键）+ 全文（只读查看器）双份 |
| 1(d) 损失 train/val vs step | §2.3 `metrics`（`stream=train/val`） | 同一 step 空间对齐；val 用其发生的 iteration 作为 step |
| 1(e) 梯度 grad_norm vs step | §2.3 `metrics`（`train/grad_norm`） | 同上，逐 step 一行 |
| 2. 不改训练框架 + 记录格式统一 + 集成 python 包（import 或启动脚本引用） | §4 | sidecar CLI + `import` 双形态，零依赖，单目录可 `scp` |
| 3. 模型保存地址展示 + 一键存档 | §2.7 `asset.register`、§6.4 归档作业、§7.3 | 路径/大小/文件数/manifest sha256 + 作业状态机与断点续传 |
| 4. 数据集条目录入 + 元信息 + yaml/json 只读高亮查看器 | §2.8 `dataset.register`、§6.4 `GET /files/preview`、§5.2 P4 | 元信息字段级定义 + 服务端转义、前端高亮（不在服务端跑高亮库） |
| 5. 第一版不做启动/编辑训练 | §5.5 | 明确"非目标"清单，避免范围蔓延 |
| 其它信息暂不纳入 | §2.12 `extra` | 保留命名空间化扩展位，v1 UI 白名单渲染 |

### 1.2 硬约束（设计必须满足，逐条对应到机制）

| 约束 | 来源 | 设计响应 |
|---|---|---|
| C1 CP0 无公网 PyPI，装包需 cpu75 中转；protobuf 降级有前科 | AGENTS.md §3/§6-3b | 客户端**零第三方依赖**；发布物 = 一个目录（可 `tar` 单文件），不产生 `pip install` 副作用（§4.1） |
| C2 上报绝不能阻塞或中断训练 | AGENTS.md 红线 4 | 生产者线程只做 `queue.put_nowait`；IO 全在 daemon 线程；所有异常吞掉并计数；`atexit` 最多等 2 s（§4.5） |
| C3 禁止改 MindSpeed-MM 源码 | 用户诉求 2 | sidecar tail 日志；`import` 模式也是"训练脚本里加几行"，框架文件零改动 |
| C4 cpu75 根盘余量小、`/share` NFS 大 | AGENTS.md §6-2 | 遥测写根盘 PG（<1 GB/年），重资产写 `/share`；DB 不放 NFS（§8.5） |
| C5 自签证书；Python 客户端 CA 是已知坑 | AGENTS.md §3、红线 6 | 显式 `cafile=` 传 `ssl.create_default_context`；不依赖 certifi/系统库；`--insecure` 仅在显式开启时生效并打警告（§3.8） |
| C6 只操作自己的服务，不碰别人的容器/卷/网络 | AGENTS.md 红线 1 | 独立 compose 项目 `trainlive-prod`、独立网络、独立端口、独立卷；**不修改 `mlflow-prod` 的任何文件**（§3.2） |
| C7 密钥零落地 | AGENTS.md 红线 2 | token 存 0600 文件；环境变量白名单 + 正则脱敏；文档/日志/UI 均不回显 token |

### 1.3 与 MLflow 的关系（重要取舍）

**结论：`trainlive` 与 `mlflow-prod` 并存，互不改动；`trainlive` 作为"主记录面"，MLflow 保留现状。**

| 方案 | 评价 | 理由 |
|---|---|---|
| A. 只用 MLflow（`mlflow_trace.py` 扩展） | ❌ 不选 | ①MLflow 的 metric 模型是 `(run, key, step)` 标量，8 卡 × 10 字段 = 80 个 key，语义上把"逐卡快照"摊平成 80 条时间线，且**没有"一次采样"的原子性**（丢一条就错位）；②归档作业/数据集条目无处安放（只能塞 tag/artifact，不可查询）；③需要改 `mlflow-prod` 或在 MLflow 上启用新插件，触碰生产栈；④UI 无法表达"逐卡热力/节点拓扑"这类视图 |
| B. 自建 `trainlive` 服务（选它） | ✅ 推荐 | 记录格式、背压、归档、数据集四件事都要自建才自然；MLflow 继续承担已有实验的管理（不打断现状） |
| C. 双写：`trainlive` 为唯一数据源，另加一个可选的 `mlflow` sink 镜像指标 | ✅ 作为可选增强 | transport 层设计为"多 sink"（§4.2 `transport` 支持 `sinks=[trainlive, mlflow]`），默认只启用 `trainlive`；将来要复用 MLflow UI 时零改训练侧。**注意：启用 mlflow sink 会重新引入 `mlflow` 依赖，只允许在明确接受降级的节点上开** |

指标命名沿用 MLflow 风格（`train/loss`、`npu/<id>/utilization_pct`），并在附录 C 给出映射表，保证已有的 `mlflow_trace.py` 认知可直接迁移。

---

## 2. 统一记录格式（Schema v1）

### 2.0 命名与表示规范（先定规矩，后面全部照此）

| 规矩 | 内容 | 反例 |
|---|---|---|
| 命名 | 全部 `snake_case`；布尔用 `is_*`/`has_*`；枚举值用小写点分（`checkpoint.saved`） | ~~`gpuUtil`~~、~~`Saved`~~ |
| 单位后缀（**必须显式**） | 时间 `_s` / `_ms` / `_ns`；字节 `_bytes`；容量展示用 `_mb`/`_gb` **仅限 UI 冗余字段**，服务端以 `_bytes` 为准；比例 `_pct`（0–100，不是 0–1）；温度 `_celsius`；功率 `_watts`；频率 `_mhz`；速率 `_per_s` | ~~`temp: 63`~~（单位不明） |
| 时间戳三元组 | `ts`（ISO-8601 **带时区偏移**，如 `2026-10-08T00:31:01.123+08:00`）、`ts_unix_ms`（int，UTC 毫秒）、`mono_ns`（int，`time.monotonic_ns()`，**只用于同一进程内排序/计算间隔**） | 只有 `ts` 字符串 → 服务端排序/分桶要二次解析且东八区歧义 |
| 单调序号 | 每个 `(run_id, stream)` 一个会话内从 1 递增的 `seq`；服务端据此检测缺口（丢点）与做 LWW | 只有时间戳 → 同毫秒并发无法定序 |
| 数值 | JSON number；**允许 `null` 表示"本采样点该项不可用"**（如设备忙）；**禁止用 0 代替不可用** | `power_watts: 0` 冒充"采不到"会画出假曲线 |
| 未知字段 | 服务端**必须忽略**未知字段（前向兼容）；客户端**必须忽略**未知 `hints`（后向兼容） | 严格校验导致新客户端被老服务端拒绝 |
| 大小写/ID | `run_id`/`event_id`/`batch_id`/`dataset_id`/`asset_id` 均为小写 UUID4 字符串；`node_id` 为小写短名（`cp0`、`cp0-n2`） | 自增整数 ID 无法离线生成（客户端要能先本地登记再补 run_id） |

### 2.1 信封（Envelope）—— 所有批次统一外层

```json
{
  "schema_version": "1.0",
  "batch_id": "5c9f2a1e-8d3b-4a7e-9f10-2b6c4d8e0a11",
  "session_id": "s-20261008T003101+0800-7f3a",
  "client": {
    "name": "trainlive",
    "version": "0.1.0",
    "python": "3.11.15",
    "pid": 40213,
    "hostname": "cp0-train-01",
    "node_id": "cp0",
    "role": "rank0",
    "local_rank": 0
  },
  "sent_at": "2026-10-08T00:31:01.123+08:00",
  "sent_at_unix_ms": 1791387061123,
  "mono_ns": 8123456789,
  "clock": { "offset_ms": 12.5, "rtt_ms": 3.2, "synced_at_unix_ms": 1791387000000, "skew_warn": false },
  "stream": "hw",
  "seq_lo": 400,
  "seq_hi": 407,
  "is_replay": false,
  "records": [ "<记录对象数组，元素见 §2.2–§2.8，此处以字符串占位以保证本示例是合法 JSON>" ]
}
```

> 下面各节给出实际的 `records[]` 元素（`run.register`…`dataset.register`）。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `schema_version` | string | ✔ | 主版本.次版本；服务端只接受主版本相同的批次 |
| `batch_id` | string(uuid4) | ✔ | **幂等键**：服务端已见该 id 直接返回 `duplicate=true`，不重复落库 |
| `session_id` | string | ✔ | 一次客户端进程生命期；同一 run 多次重启会有多个 session |
| `client.name/version` | string | ✔ | 客户端标识与版本（服务端按 version 做兼容性统计） |
| `client.node_id` | string | ✔ | 节点逻辑名，多机时唯一的节点标识（§3.7 取值规则） |
| `client.role` / `local_rank` | string/int | ✔ | `rank0` / `rankN` / `sidecar`；用于去重与排障 |
| `sent_at*` / `mono_ns` | 见 §2.0 | ✔ | 信封发送时刻 |
| `clock` | object | ✔ | 时钟校正三元组（§2.11） |
| `stream` | enum | ✔ | `run` \| `train` \| `val` \| `hw` \| `sys` \| `asset` \| `dataset` \| `events` |
| `seq_lo` / `seq_hi` | int | ✔ | 本批记录 seq 范围，便于服务端检测缺口 |
| `is_replay` | bool | ✔ | 离线缓冲回放时 `true`；服务端对回放批降低优先级并单独计数 |
| `records` | array | ✔ | 1–1000 条；单批压缩前 ≤ 1 MiB（§3.3） |

**成功响应（所有上报端点统一）**

```json
{
  "ok": true,
  "duplicate": false,
  "applied": { "hw.sample": 8 },
  "rejected": [],
  "server_ts_unix_ms": 1791387061140,
  "acked_seq_hi": 407,
  "hints": {
    "hw_interval_s": 15,
    "max_batch_records": 1000,
    "max_batch_bytes": 1048576,
    "retry_after_ms": null,
    "schema_version": "1.0"
  }
}
```

`rejected[]` 元素形如 `{"index": 3, "reason": "invalid_unit_field: temp"}`：**部分失败不导致整批失败**，客户端把被拒记录写入 `dead/` 目录并计数（§3.4）。

### 2.2 记录类型 `run.register` / `run.heartbeat` / `run.finish`

```json
{
  "type": "run.register",
  "record_id": "0b1c2d3e-4f50-4a61-8b72-9c8d7e6f5a40",
  "seq": 1,
  "ts": "2026-10-08T00:31:01.010+08:00",
  "ts_unix_ms": 1791387061010,
  "mono_ns": 8101234567,
  "client_run_id": "qwen36-35b-verify-20261008-003101",
  "run_name": "qwen36-35b-verify-20261008",
  "project": "qwen3.6-35b-verify",
  "status": "running",
  "started_at": "2026-10-08T00:31:01.000+08:00",
  "started_at_unix_ms": 1791387061000,
  "nodes": [
    { "node_id": "cp0", "role": "trainer", "hostname": "cp0-train-01",
      "ip": "10.254.83.235", "world_size": 8, "rank_offset": 0 }
  ],
  "launcher": {
    "script_path": "/home/finetune_qwen3_6_35B/MindSpeed-MM/finetune_qwen3_6_35B_verify_mlflow.sh",
    "script_sha256": "9f2c…",
    "log_path": "logs/train_20261008_003101.log",
    "command": "torchrun --nproc_per_node 8 --nnodes 1 --node_rank 0 --master_addr localhost --master_port 6000 mindspeed_mm/fsdp/train/trainer.py examples/qwen3_6/qwen3_6_35B_verify_config.yaml",
    "cwd": "/home/finetune_qwen3_6_35B/MindSpeed-MM",
    "env_redacted": {
      "NON_MEGATRON": "true",
      "PYTORCH_NPU_ALLOC_CONF": "garbage_collection_threshold:0.7,max_split_size_mb:64",
      "TASK_QUEUE_ENABLE": "1",
      "WORLD_SIZE": "8",
      "RANK": "0"
    }
  },
  "framework": { "name": "MindSpeed-MM", "version": "unknown", "parallel": "FSDP", "optimizer": "adamw_swap", "save_format": "dcp" },
  "config": {
    "path": "examples/qwen3_6/qwen3_6_35B_verify_config.yaml",
    "sha256": "1ab3…", "size_bytes": 8213,
    "key_params": {
      "lr": 1.0e-5, "lr_decay_style": "cosine", "lr_warmup_ratio": 0.1,
      "train_iters": 30, "save_interval": 10, "val_interval": 0,
      "micro_batch_size": 1, "gradient_accumulation_steps": 1,
      "cutoff_len": 512, "template": "qwen3_vl_nothink",
      "dataset_dir": "./data/mocked_vl_data_tiny",
      "dataset": "./data/mocked_vl_data_tiny/mock_data_pic_num_1_textlen_64.json",
      "val_dataset": "./data/mllm_format_llava_instruct_data_val.json",
      "save_path": "./save_path", "load": "./ckpt/hf_path/Qwen3.6-35B-A3B",
      "attn_implementation": "flash_attention_2", "optimizer": "adamw_swap",
      "fully_shard_parallel_size": "auto", "ulysses_parallel_size": 1, "expert_parallel_size": 1
    }
  },
  "expected": { "total_steps": 30, "hw_interval_s": 15, "metric_keys": ["train/loss","train/lr","train/grad_norm","train/iteration_time_ms","train/consumed_samples","train/global_batch_size","val/loss"] },
  "tags": { "user": "liangzhu", "purpose": "verify", "accelerator": "Ascend 910B4 x8" },
  "extra": {}
}
```

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `client_run_id` | string | ✔ | 客户端稳定 ID（**幂等键的一部分**）；服务端 `UNIQUE(project, client_run_id)` |
| `run_name` / `project` | string | ✔ | UI 展示名 / 分组名（对应 MLflow 的 run name / experiment） |
| `nodes[]` | array | ✔ | 参与本 run 的所有节点；`role` ∈ `trainer`\|`evaluator`\|`preprocess`；`rank_offset` 用于多机拼接全局 rank |
| `launcher.env_redacted` | object | ✖ | **仅白名单键**；键名或值匹配 `(?i)(pass|secret|token|key|cred|auth)` 的一律丢弃并置 `"[redacted]"` |
| `config.key_params` | object | ✖ | 从 YAML 文本用白名单正则抽取（**不引入 PyYAML**，见 §4.6）；抽不到则为 `null`，绝不猜 |
| `config.sha256` | string | ✔ | 训练配置指纹；UI 用它把"同配置的多次 run"归为一组 |
| `expected.total_steps` | int | ✖ | 来自 `train_iters`，用于进度条；训练中途改配置时以 `run.finish` 为准 |
| `extra` | object | ✖ | 扩展位：键必须带命名空间前缀（`vendor.*`），v1 UI 不渲染 |

`run.heartbeat`（默认 30 s 一次，`stream="run"`）：

```json
{
  "type": "run.heartbeat", "record_id": "…", "seq": 42,
  "ts": "2026-10-08T00:35:01.000+08:00", "ts_unix_ms": 1791387301000, "mono_ns": 2501234567,
  "status": "running",
  "last_step": 137, "total_steps": 5000,
  "progress": { "last_step": 137, "total_steps": 5000, "consumed_samples": 17536 },
  "counters": {
    "records_sent_total": 8123, "records_dropped_total": 0, "batches_replayed_total": 2,
    "buffer_backlog_batches": 0, "buffer_backlog_bytes": 0,
    "parse_miss_total": 0, "npu_sample_fail_total": 0,
    "http_fail_total": 3, "last_http_ok_unix_ms": 1791387299000
  },
  "client_state": { "hw_interval_s": 15, "buffer_enabled": true, "buffer_dir_free_bytes": 536870912 }
}
```

`counters` 会原样出现在 UI 的"采集健康"角标里（丢点/回放/解析失败可见），这是"上报静默失败"的唯一逃生口。

`run.finish`：

```json
{
  "type": "run.finish", "record_id": "…", "seq": 512,
  "ts": "2026-10-08T03:12:44.000+08:00", "ts_unix_ms": 1791396764000, "mono_ns": 92001234567,
  "status": "finished",
  "exit_code": 0,
  "finished_at": "2026-10-08T03:12:44.000+08:00", "finished_at_unix_ms": 1791396764000,
  "duration_s": 9703.0,
  "final": { "last_step": 30, "total_steps": 30, "best_metric": { "name": "val/loss", "value": 0.0248, "step": 30 } },
  "summary": { "train/loss.first": 1.141715, "train/loss.last": 0.584178, "hw.samples": 645, "hw.interval_s": 15 },
  "counters": {
    "records_sent_total": 9421, "records_dropped_total": 0, "batches_replayed_total": 2,
    "buffer_backlog_batches": 0, "buffer_backlog_bytes": 0,
    "parse_miss_total": 0, "npu_sample_fail_total": 0,
    "http_fail_total": 3, "last_http_ok_unix_ms": 1791396700000
  }
}
```

`status` ∈ `finished` \| `failed` \| `aborted`；`exit_code` 取 `torchrun` 退出码（sidecar 模式下由启动脚本 `kill -0` 结果或日志尾判断，取不到填 `null`）。

### 2.3 记录类型 `metrics`（训练指标，按 step 对齐）

```json
{
  "type": "metrics",
  "record_id": "3f4e5d6c-7b8a-4901-8273-6c5d4e3f2a10",
  "seq": 137,
  "ts": "2026-10-08T00:52:31.400+08:00",
  "ts_unix_ms": 1791388351400,
  "mono_ns": 12800123456,
  "stream": "train",
  "step": 137,
  "values": {
    "train/loss": 0.8421,
    "train/lr": 9.5e-6,
    "train/grad_norm": 1.732,
    "train/iteration_time_ms": 45123.0,
    "train/consumed_samples": 17536,
    "train/global_batch_size": 128
  }
}
```

| 指标键 | 单位 | 来源 | 说明 |
|---|---|---|---|
| `train/loss` | 无量纲 | MindSpeed-MM iteration 行 `loss:` | 逐 step |
| `train/lr` | 无量纲 | 同行 `learning rate:` | 逐 step |
| `train/grad_norm` | 无量纲 | 同行 `grad norm:` | 逐 step |
| `train/iteration_time_ms` | ms | 同行 `elapsed time per iteration (ms):` | 逐 step；**服务端派生** `throughput_samples_per_s = global_batch_size / (iteration_time_ms/1000)` |
| `train/consumed_samples` | 个 | 同行 `consumed samples:` | 逐 step |
| `train/global_batch_size` | 个 | 同行 `global batch size:` | 逐 step |
| `val/loss` | 无量纲 | validation 行 | `stream="val"`，`step` = 该验证发生的 iteration（与 `mlflow_trace.py` 的 `VAL_RE` 一致） |

设计取舍：
- **一条记录承载一个 step 的全部指标**（而不是"每指标一条"）：保证一个 step 的指标原子落库、UI 一次取全，且 8 个 key 复用同一 `step` 主键天然去重。
- 服务端**只存原始值**，派生值（samples/s、EMA 平滑）在查询时算或物化在 `hw_rollups` 式的汇总表里；避免"客户端算一套、服务端算一套"口径漂移。**唯一例外是图表上的 EMA 平滑**（§5.4）：它只在 UI 侧（`charts.js`）算这一份，服务端不参与，因此不存在两边口径漂移的问题。
- 非 step 对齐的指标（如每个 epoch 的吞吐）用 `stream="aux"` + `step` 语义按上报方定义，并在 `values` 里同时给 `aux/*` 键；v1 不鼓励使用。

### 2.4 记录类型 `event`（事件时间线）

```json
{
  "type": "event",
  "record_id": "8a9b0c1d-2e3f-4a5b-8c7d-6e5f4a3b2c10",
  "seq": 210,
  "ts": "2026-10-08T02:16:12.900+08:00",
  "ts_unix_ms": 1791393372900,
  "mono_ns": 63001234567,
  "stream": "events",
  "event_id": "c1d2e3f4-a5b6-4c7d-8e9f-0a1b2c3d4e5f",
  "kind": "checkpoint.saved",
  "severity": "info",
  "step": 10,
  "message": "Saved checkpoint to /home/.../save_path/iter_0000010",
  "payload": {
    "path": "/home/finetune_qwen3_6_35B/MindSpeed-MM/save_path/iter_0000010",
    "format": "dcp",
    "file_count": 137,
    "total_bytes": 140445001728,
    "manifest_sha256": "77aa…",
    "save_duration_s": 151.0,
    "source_log_line_no": 41230
  }
}
```

**`kind` 枚举（v1 冻结，新增走 `extra`）**

| kind | severity | 触发 | payload 关键字段 |
|---|---|---|---|
| `run.started` | info | sidecar 启动 | `pid`, `log_path` |
| `run.finished` | info | 正常结束 | `last_step`, `duration_s` |
| `run.failed` | error | 退出码非 0 / 日志匹配到错误关键词 | `exit_code`, `error_excerpt`（≤1 KB，脱敏） |
| `train.oom` | error | 日志含 `OOM` / `errno 361001` / `NPU out of memory` | `rank`, `error_code`, `excerpt` |
| `train.nan_loss` | warn | `loss` 非有限值 | `step`, `raw_token` |
| `checkpoint.saving` | info | 匹配到保存开始行 | `step`, `path` |
| `checkpoint.saved` | info | 匹配到 `Saved checkpoint to …`（含"文件真正落盘"二次确认） | 见上例 |
| `eval.started` / `eval.finished` / `eval.failed` | info/error | 验证轮次 | `metrics`（如 `val/loss`）、`eval_set` |
| `data.registered` | info | 数据集登记 | `dataset_id` |
| `asset.registered` | info | 资产登记（模型/日志/配置） | `asset_id`, `kind` |
| `client.buffer_dropped` | warn | 缓冲超配额发生丢弃 | `stream`, `count`, `reason`（`quota`/`queue_full`）, `oldest_ts` |
| `client.parser_miss` | warn | 日志里出现疑似 iteration 行但正则未命中 | `sample_line`（截断 200 B）、`miss_count` |
| `client.clock_skew` | warn | \|offset\| > 5000 ms 或单调时钟回退 | `offset_ms`, `action` |
| `client.buffer_replay_started` / `…_done` | info | 断线恢复回放 | `backlog_batches`, `backlog_bytes`, `replay_duration_s` |
| `note` | info | 人工打点（`trainlive.note("...")`） | `text` |

事件是**用户可见的因果解释**（"loss 掉下去是因为这里存了 checkpoint"），因此 v1 就把它放在 run 详情页的横向时间轴（§5.2 P1）上，而不是埋在日志里。

### 2.5 记录类型 `hw.sample`（硬件通道，独立 stream）

```json
{
  "type": "hw.sample",
  "record_id": "d4e5f6a7-b8c9-4d0e-8f1a-2b3c4d5e6f70",
  "seq": 412,
  "ts": "2026-10-08T00:52:30.000+08:00",
  "ts_unix_ms": 1791388350000,
  "mono_ns": 12789123456,
  "stream": "hw",
  "node_id": "cp0",
  "sample_seq": 412,
  "interval_s": 15.0,
  "sample_duration_ms": 842,
  "partial": false,
  "cards": [
    { "card_id": 0, "npu_id": 0, "chip_id": 0, "health": "OK", "bus_id": "0000:81:00.0",
      "util_pct": 93, "aicore_pct": 88, "aivector_pct": 12, "hbm_bw_pct": 61, "ctrlcpu_pct": 7,
      "hbm_used_mb": 28750.0, "hbm_total_mb": 32768.0, "hbm_used_pct": 87.74,
      "temp_celsius": 63.0, "power_watts": 392.4, "freq_mhz": null },
    { "card_id": 1, "npu_id": 1, "chip_id": 0, "health": "OK", "bus_id": "0000:82:00.0",
      "util_pct": 91, "aicore_pct": 87, "aivector_pct": 11, "hbm_bw_pct": 59, "ctrlcpu_pct": 6,
      "hbm_used_mb": 28690.0, "hbm_total_mb": 32768.0, "hbm_used_pct": 87.55,
      "temp_celsius": 62.0, "power_watts": 388.1, "freq_mhz": null }
  ],
  "host": {
    "cpu_util_pct": 41.2,
    "mem_used_mb": 183500.0, "mem_total_mb": 524288.0, "mem_used_pct": 35.0,
    "load1": 34.7,
    "net_rx_bytes_per_s": 104857600, "net_tx_bytes_per_s": 94371840,
    "local_disk_free_bytes": 2199023255552, "local_disk_total_bytes": 4398046511104,
    "buffer_dir_free_bytes": 536870912
  },
  "extra": {}
}
```

**逐卡字段来源必须写死**（这是实机踩过的坑，见 `mlflow-trace/README.md` §5 真 bug #1）：

| 字段 | 单位 | 来源命令 | 备注 |
|---|---|---|---|
| `card_id` / `npu_id` | — | `npu-smi info` 表格**行 A 首列** | **行 B 首列是 Chip ID，本机恒为 0，绝不能用它标识卡**（会把 8 卡塌缩成 1 卡） |
| `health` | enum | 行 A | `OK`/`Warning`/`Alarm`/`Unknown` |
| `power_watts` / `temp_celsius` | W / °C | 行 A | 表格列 `<Power> <Temp>` |
| `hbm_used_mb` / `hbm_total_mb` | MB | 行 B | `DDR_used/DDR_tot HBM_used/HBM_tot` 中的 **HBM 那一对** |
| `aicore_pct` | % | `npu-smi info -t usages -i N` | **`info` 表格的 AICore 列常显示 0，必须用 `usages`** |
| `util_pct` | % | `-t usages` 的 `NPU Utilization(%)` | 与 `aicore_pct` 不同源，两者都留 |
| `aivector_pct` | % | `-t usages` 的 `Aivector Usage Rate(%)` | |
| `hbm_bw_pct` | % | `-t usages` 的 `HBM Bandwidth Usage Rate(%)` | |
| `ctrlcpu_pct` | % | `-t usages` 的 `Ctrlcpu Usage Rate(%)` | |
| `freq_mhz` | MHz | 本期不采集 | 恒 `null`（占位保留，避免以后加字段改主键） |
| `hbm_used_pct` | % | 派生 `100*hbm_used_mb/hbm_total_mb` | **客户端算**，理由是分母同源于同一行、避免服务端再取一次总量 |

设计取舍：
- **不聚合、不在客户端算 avg/max/sum**。旧 `mlflow_trace.py` 里 `npu/avg/utilization_pct` 这类聚合是"为适配 MLflow 标量指标"的妥协；新格式逐卡上报，聚合由服务端/前端做，保证"总览与逐卡永远自洽"。UI 需要的"8 卡平均利用率"由查询接口一次算好返回（§6.3）。
- `interval_s` 逐样本上报（而不是只在注册时给一次）的理由：采集间隔允许运行中被 hint 调整，图上的采样密度变化必须可解释；存储成本 4 B/样本可忽略。
- `partial: true` 表示本次采样部分字段缺失（如某个 `usages` 调用超时），缺失项为 `null`；**不允许把缺失写成 0**。
- 多机：`node_id` 区分节点，`cards[]` 只包含本节点卡；"全部节点全部卡"由 `(run_id, node_id, sample_seq)` 唯一键天然展开。

### 2.6 记录类型 `sys.snapshot`（系统配置信息）

**发送时机**：`run.register` 同时发一次；此后每 6 小时或检测到关键项变化（驱动/CANN/型号/卡数/网卡）时重发；服务端按 `snapshot_id` 追加，`GET /runs/{id}/system` 返回最新一份 + 历史。

```json
{
  "type": "sys.snapshot",
  "record_id": "e5f6a7b8-c9d0-4e1f-8a2b-3c4d5e6f7a80",
  "seq": 2,
  "ts": "2026-10-08T00:31:02.500+08:00", "ts_unix_ms": 1791387062500, "mono_ns": 9601234567,
  "stream": "sys",
  "node_id": "cp0",
  "snapshot_id": "1f2e3d4c-5b6a-4978-8a9b-0c1d2e3f4a5b",
  "host": {
    "hostname": "cp0-train-01", "os": "openEuler 24.03 LTS-SP3", "kernel": "5.10.0-…",
    "arch": "aarch64", "cpu_model": "Kunpeng-920", "cpu_cores": 128,
    "mem_total_mb": 524288, "timezone": "Asia/Shanghai", "containerized": true,
    "container_runtime": "docker", "container_id_short": "9f3c2a1b"
  },
  "accelerator": {
    "vendor": "Huawei", "model": "Ascend 910B4", "soc": "ascend910b", "count": 8,
    "hbm_total_mb_per_card": 32768, "npu_smi_path": "/usr/local/bin/npu-smi"
  },
  "software": {
    "driver_version": "24.1.rc3", "firmware_version": "7.5.0.1.220",
    "cann_version": "9.1.0", "cann_path": "/usr/local/Ascend/cann",
    "python": "3.11.15", "torch": "2.7.1", "torch_npu": "2.7.1.post8",
    "transformers": "5.2.0", "accelerate": "1.2.0", "triton_ascend": "3.2.1",
    "fla_npu": "26.6.0-910b", "mindspeed_mm_commit": null
  },
  "nics": [
    { "name": "eth0", "mtu": 1500, "speed_mbps": null, "ipv4": ["10.254.83.235/32"], "role": "data" }
  ],
  "mounts": [
    { "path": "/home", "fstype": "overlay", "size_bytes": 4398046511104, "free_bytes": 2199023255552 },
    { "path": "/share", "fstype": "nfs", "size_bytes": 6597069766656, "free_bytes": 1539000000000 }
  ],
  "topology": {
    "nodes": 1, "cards_per_node": 8,
    "parallel": { "fully_shard_parallel_size": "auto", "ulysses_parallel_size": 1, "expert_parallel_size": 1 },
    "rank_map": [
      { "global_rank": 0, "node_id": "cp0", "local_rank": 0, "npu_id": 0 },
      { "global_rank": 1, "node_id": "cp0", "local_rank": 1, "npu_id": 1 }
    ]
  },
  "collection": { "duration_ms": 312, "warnings": ["npu-smi info -t board 超时(2s)，driver_version 置 null"] }
}
```

| 分组 | 字段 | 必填 | 说明 |
|---|---|---|---|
| `host` | hostname/os/kernel/arch/cpu_model/cpu_cores/mem_total_mb/timezone | ✔ | 来源 `/etc/os-release`、`uname`、`/proc/cpuinfo`、`/proc/meminfo`、`/etc/localtime` |
| `host.containerized` / `container_id_short` | ✖ | 判断"训练在容器里"（本场景是），影响归档路径解释 |
| `accelerator` | model/count/hbm_total_mb_per_card/soc | ✔ | 型号与卡数来自 `npu-smi info -t board`（拿不到则从 `npu-smi info` 表格行数推断并记 `warnings`） |
| `software` | cann_version/torch/torch_npu/python | ✔ | 驱动/CANN 版本优先 `npu-smi info -t board` 与 `/usr/local/Ascend/ascend-toolkit/latest/version.cfg`；**取不到填 `null` 并进 warnings，不要瞎猜** |
| `nics[]` | name/ipv4/mtu/role | ✖ | v1 只需要"数据面网卡"，用于解释带宽瓶颈 |
| `mounts[]` | path/fstype/size_bytes/free_bytes | ✖ | **决定归档模式的关键证据**（CP0 是否挂 `/share`，见 §7.3） |
| `topology.rank_map[]` | global_rank/node_id/local_rank/npu_id | ✔ | 多机时由启动器提供；单机按 `local_rank == npu_id` 生成 |

### 2.7 记录类型 `asset.register`（模型/checkpoint/日志/配置）

```json
{
  "type": "asset.register",
  "record_id": "f6a7b8c9-d0e1-4f2a-8b3c-4d5e6f7a8b90",
  "seq": 211,
  "ts": "2026-10-08T02:16:14.000+08:00", "ts_unix_ms": 1791393374000, "mono_ns": 63012456789,
  "stream": "asset",
  "asset_id": "2a3b4c5d-6e7f-4809-9a1b-2c3d4e5f6a7b",
  "kind": "checkpoint.dcp",
  "name": "iter_0000010",
  "step": 10,
  "path": "/home/finetune_qwen3_6_35B/MindSpeed-MM/save_path/iter_0000010",
  "location": { "node_id": "cp0", "storage": "container-local-disk", "fstype": "overlay", "mount_point": "/home" },
  "size_bytes": 140445001728,
  "file_count": 137,
  "largest_file_bytes": 2147483648,
  "manifest_sha256": "77aa1b…",
  "manifest_ref": "blob:9c8d7e6f5a4b",
  "format": "dcp",
  "created_at": "2026-10-08T02:13:41.000+08:00",
  "keep": true,
  "model_ref": { "family": "Qwen3.6-35B-A3B", "params_b": 35.0, "base_path": "/home/Qwen3.6-35B-A3B", "load_format": "auto" },
  "archive": { "state": "none", "target_path": null, "job_id": null },
  "tags": { "milestone": "true", "role": "final" },
  "extra": {}
}
```

| 字段 | 说明 |
|---|---|
| `kind` | `checkpoint.dcp` \| `checkpoint.hf` \| `checkpoint.ptr`（`latest_checkpointed_iteration.txt`）\| `log.train` \| `log.sidecar` \| `config.yaml` \| `script.sh` \| `manifest` \| `eval.report` |
| `path` | **绝对路径**（UI 直接展示"模型保存地址"）；相对路径由客户端在注册时 `realpath` 归一 |
| `location.storage` | `container-local-disk` \| `host-disk` \| `nfs:/share` \| `object-store`；决定归档可行性（同 storage 才能"搬迁"） |
| `size_bytes` / `file_count` / `largest_file_bytes` | 归档容量预检与传输时间估算的输入 |
| `manifest_sha256` | 文件清单（`相对路径\tsize\n` 排序后的 sha256），**不是**文件内容哈希；131 GB 逐字节哈希太慢（§7.3） |
| `keep` | 用户/策略标记"不可回收"；删除与保留策略只作用于 `keep=false` |
| `archive.state` | `none` \| `queued` \| `running` \| `verifying` \| `archived` \| `failed`；服务端权威，客户端只读 |
| `model_ref` | 供"模型记录存档"页按模型族聚合；`params_b` 用于估算转换后 HF 体积 |

**为什么 asset 元数据走"小额记录 + 大文件不动"**：一个 DCP 目录 131 GB（实测 `summary/checkpoint_total_gb=130.8`、`file_count=137`）。走 HTTP 上传到平台是错误设计（占满 cpu75 入口带宽、无法断点、双份占用）。平台只登记**路径 + 清单指纹**，搬迁由 §7.3 的三种文件系统级手段完成。

### 2.8 记录类型 `dataset.register`（数据集条目）

```json
{
  "type": "dataset.register",
  "record_id": "a7b8c9d0-e1f2-4a3b-8c4d-5e6f7a8b9c01",
  "seq": 3,
  "ts": "2026-10-08T00:31:03.000+08:00", "ts_unix_ms": 1791387063000, "mono_ns": 10201234567,
  "stream": "dataset",
  "dataset_id": "3b4c5d6e-7f80-491a-9b2c-3d4e5f6a7b8c",
  "name": "mock_vl_tiny_train",
  "role": "train",
  "format": "json",
  "path": "/home/finetune_qwen3_6_35B/MindSpeed-MM/data/mocked_vl_data_tiny/mock_data_pic_num_1_textlen_64.json",
  "location": { "node_id": "cp0", "storage": "container-local-disk" },
  "file_count": 1,
  "size_bytes": 483120,
  "sha256": "5e6f7a…",
  "num_samples": 64,
  "num_tokens": null,
  "schema": {
    "format": "mllm-chat-jsonl-in-json",
    "fields": [
      { "name": "images", "type": "array<string>", "desc": "图片相对路径列表" },
      { "name": "messages", "type": "array<object>", "desc": "[{role, content}]，role ∈ user/assistant" }
    ]
  },
  "meta": {
    "split": "train", "language": "zh", "license": null, "source": "generated-mock",
    "created_at": "2026-09-15T15:26:00+08:00",
    "tokenizer": "Qwen3.6-35B-A3B", "cutoff_len": 512, "template": "qwen3_vl_nothink",
    "image_max_pixels": 16384, "preprocess": { "preprocess_on_fly": true, "num_workers": 8 }
  },
  "tags": ["mock", "verify"],
  "previewable": true,
  "extra": {}
}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `dataset_id` | ✔ | 客户端生成 UUID4；服务端 `UNIQUE(node_id, path, sha256)` 防重复登记 |
| `role` | ✔ | `train` \| `val` \| `eval` \| `test` \| `other` |
| `format` | ✔ | `json` \| `jsonl` \| `parquet` \| `arrow` \| `hf-dataset-dir` \| `image-dir` \| `mixed` |
| `schema.fields[]` | ✖ | **声明式描述，不做全量推断**（10 GB jsonl 全扫一遍不可接受）；客户端只读前 N 行（默认 100）推断字段名与类型，并标注 `"sample_scanned": 100` |
| `sha256` | ✔ | 单文件=文件哈希；目录=清单哈希（同 §2.7 `manifest_sha256` 规则） |
| `num_samples` | ✖ | 能便宜得到就给（json 数组长度/行数），否则 `null` |
| `meta.*` | ✖ | 训练配置里的数据集相关项（tokenizer/cutoff/template/preprocess）+ 人工标签（license/source/split） |
| `previewable` | ✔ | 是否允许服务端只读预览（超大文件可置 false 让 UI 只显示元信息） |

数据集"分条目存档"与"训练/评测分开"由 `role` + `tags` 实现：同一份数据的 train/val 是两个条目（路径不同），UI 按 `role` 分组（§5.2 P4）。

### 2.9 服务端数据模型（DDL）与幂等键

> 目标：**重复提交不产生重复点**。实现方式 = 三把锁：①批次级 `batch_id` 唯一；②样本级复合唯一键；③指标级 `(run, stream, step, metric)` 主键 + `seq` 的 LWW。

```sql
-- 运行主表：注册幂等键 = (project, client_run_id)
CREATE TABLE runs (
  run_id            TEXT PRIMARY KEY,            -- 服务端 ULID/UUID
  client_run_id     TEXT NOT NULL,
  project           TEXT NOT NULL,
  run_name          TEXT NOT NULL,
  status            TEXT NOT NULL,               -- running|finished|failed|aborted|stale
  started_at_ms     BIGINT NOT NULL,
  finished_at_ms    BIGINT,
  last_heartbeat_ms BIGINT,
  last_step         INTEGER,
  total_steps       INTEGER,
  nodes             JSONB NOT NULL DEFAULT '[]',
  launcher          JSONB,
  framework         JSONB,
  config            JSONB,
  tags              JSONB NOT NULL DEFAULT '{}',
  counters          JSONB NOT NULL DEFAULT '{}',
  created_at_ms     BIGINT NOT NULL,
  UNIQUE (project, client_run_id)
);
CREATE INDEX runs_status_idx   ON runs (status, started_at_ms DESC);
CREATE INDEX runs_project_idx  ON runs (project, started_at_ms DESC);

-- 指标点：主键即去重键；seq 用于同 step 覆写（后到的更大 seq 胜）
CREATE TABLE metric_points (
  run_id TEXT    NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
  stream TEXT    NOT NULL,                        -- train|val|aux
  step   INTEGER NOT NULL,
  metric TEXT    NOT NULL,                        -- train/loss ...
  value  DOUBLE PRECISION NOT NULL,
  seq    BIGINT  NOT NULL,
  ts_ms  BIGINT  NOT NULL,                        -- 校正后的时间
  PRIMARY KEY (run_id, stream, step, metric)
);
CREATE INDEX metric_points_series ON metric_points (run_id, stream, metric, step);

-- 事件：event_id 幂等
CREATE TABLE events (
  run_id   TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
  event_id TEXT NOT NULL,
  kind     TEXT NOT NULL, severity TEXT NOT NULL DEFAULT 'info',
  step     INTEGER, ts_ms BIGINT NOT NULL, seq BIGINT NOT NULL,
  message  TEXT, payload JSONB NOT NULL DEFAULT '{}',
  PRIMARY KEY (run_id, event_id)
);
CREATE INDEX events_timeline ON events (run_id, ts_ms);

-- 硬件采样：一次采样一行（cards 为 JSONB 数组），复合唯一键天然幂等
CREATE TABLE hw_samples (
  run_id     TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
  node_id    TEXT NOT NULL,
  sample_seq BIGINT NOT NULL,
  ts_ms      BIGINT NOT NULL,
  interval_s REAL   NOT NULL,
  partial    BOOLEAN NOT NULL DEFAULT FALSE,
  cards      JSONB NOT NULL,
  host       JSONB NOT NULL DEFAULT '{}',
  PRIMARY KEY (run_id, node_id, sample_seq)
);
CREATE INDEX hw_samples_time ON hw_samples (run_id, node_id, ts_ms);

-- 降采样滚动聚合（§8.4 由定时任务写入）
CREATE TABLE hw_rollups (
  run_id TEXT NOT NULL, node_id TEXT NOT NULL,
  bucket_s INTEGER NOT NULL,               -- 60 | 900
  bucket_start_ms BIGINT NOT NULL,
  n_samples INTEGER NOT NULL,
  agg JSONB NOT NULL,                      -- 见 §8.4 字段清单
  PRIMARY KEY (run_id, node_id, bucket_s, bucket_start_ms)
);

-- 系统配置快照：按 snapshot_id 追加
CREATE TABLE sys_snapshots (
  run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
  node_id TEXT NOT NULL, snapshot_id TEXT NOT NULL,
  ts_ms BIGINT NOT NULL, doc JSONB NOT NULL,
  PRIMARY KEY (run_id, node_id, snapshot_id)
);

-- 资产（模型/checkpoint/日志/配置）
CREATE TABLE assets (
  asset_id  TEXT PRIMARY KEY,
  run_id    TEXT REFERENCES runs(run_id) ON DELETE CASCADE,
  node_id   TEXT NOT NULL,
  kind      TEXT NOT NULL, name TEXT NOT NULL, step INTEGER,
  path      TEXT NOT NULL, location JSONB NOT NULL,
  size_bytes BIGINT, file_count INTEGER, largest_file_bytes BIGINT,
  manifest_sha256 TEXT, manifest_ref TEXT, format TEXT,
  keep      BOOLEAN NOT NULL DEFAULT FALSE,
  archive   JSONB NOT NULL DEFAULT '{"state":"none"}',
  model_ref JSONB, tags JSONB NOT NULL DEFAULT '{}',
  created_at_ms BIGINT NOT NULL,
  UNIQUE (node_id, path)
);
CREATE INDEX assets_kind_idx ON assets (kind, created_at_ms DESC);

-- 数据集条目
CREATE TABLE datasets (
  dataset_id TEXT PRIMARY KEY,
  node_id TEXT NOT NULL, name TEXT NOT NULL, role TEXT NOT NULL, format TEXT NOT NULL,
  path TEXT NOT NULL, location JSONB NOT NULL,
  file_count INTEGER, size_bytes BIGINT, sha256 TEXT, num_samples BIGINT, num_tokens BIGINT,
  schema JSONB, meta JSONB NOT NULL DEFAULT '{}', tags JSONB NOT NULL DEFAULT '{}',
  previewable BOOLEAN NOT NULL DEFAULT TRUE,
  created_at_ms BIGINT NOT NULL,
  UNIQUE (node_id, path, sha256)
);

-- 归档作业（状态机见 §7.3）
CREATE TABLE archive_jobs (
  job_id TEXT PRIMARY KEY, asset_id TEXT NOT NULL REFERENCES assets(asset_id),
  method TEXT NOT NULL,                   -- nfs-local|rsync-ssh|push-upload
  source_path TEXT NOT NULL, target_root TEXT NOT NULL, target_path TEXT,
  state TEXT NOT NULL,                    -- queued|leased|running|verifying|done|failed|canceled
  delete_source BOOLEAN NOT NULL DEFAULT FALSE,
  verify_mode TEXT NOT NULL DEFAULT 'manifest',   -- manifest|sha256
  bwlimit_kbps INTEGER,
  bytes_total BIGINT, bytes_done BIGINT DEFAULT 0,
  files_total INTEGER, files_done INTEGER DEFAULT 0,
  rate_bps BIGINT, eta_s INTEGER,
  lease_owner TEXT, lease_expires_ms BIGINT,
  attempts INTEGER NOT NULL DEFAULT 0,
  error TEXT, manifest_sha256_src TEXT, manifest_sha256_dst TEXT,
  created_at_ms BIGINT NOT NULL, started_at_ms BIGINT, finished_at_ms BIGINT
);
CREATE INDEX archive_jobs_state ON archive_jobs (state, created_at_ms);

-- 批次幂等台账 + 审计
CREATE TABLE ingest_batches (
  batch_id TEXT PRIMARY KEY,
  run_id TEXT, session_id TEXT, stream TEXT,
  seq_lo BIGINT, seq_hi BIGINT,
  n_records INTEGER NOT NULL, n_applied INTEGER NOT NULL,
  is_replay BOOLEAN NOT NULL DEFAULT FALSE,
  received_at_ms BIGINT NOT NULL,
  state TEXT NOT NULL DEFAULT 'done', error TEXT
);
CREATE INDEX ingest_batches_run ON ingest_batches (run_id, received_at_ms DESC);

-- 节点登记（token 只存 sha256，明文不落库）
CREATE TABLE nodes (
  node_id TEXT PRIMARY KEY, hostname TEXT, ip TEXT,
  token_sha256 TEXT NOT NULL, token_created_ms BIGINT NOT NULL,
  last_seen_ms BIGINT, sys_snapshot JSONB, tags JSONB NOT NULL DEFAULT '{}',
  enabled BOOLEAN NOT NULL DEFAULT TRUE
);

-- 客户端会话（seq 缺口检测）
CREATE TABLE client_sessions (
  session_id TEXT PRIMARY KEY, run_id TEXT, node_id TEXT, role TEXT,
  started_ms BIGINT NOT NULL, last_seen_ms BIGINT,
  last_seq JSONB NOT NULL DEFAULT '{}',    -- {"hw":412,"train":137}
  gap_count INTEGER NOT NULL DEFAULT 0
);
```

**写入语义（实现必须照此，否则幂等会破）**

| 记录 | 冲突时的动作 | SQL 形态 |
|---|---|---|
| 批次 | `batch_id` 已存在 ⇒ 直接返回 `duplicate=true`，**不解析 records** | `INSERT INTO ingest_batches ... ON CONFLICT (batch_id) DO NOTHING`；`rowcount=0` 即重复 |
| `run.register` | `(project, client_run_id)` 冲突 ⇒ 返回既有 `run_id`（客户端重启后可续写同一 run） | `ON CONFLICT (project, client_run_id) DO UPDATE SET last_heartbeat_ms=…` |
| `metrics` | 主键冲突 ⇒ 仅当 `excluded.seq > metric_points.seq` 才更新 value/ts | `ON CONFLICT (run_id,stream,step,metric) DO UPDATE SET value=EXCLUDED.value, ts_ms=EXCLUDED.ts_ms, seq=EXCLUDED.seq WHERE metric_points.seq < EXCLUDED.seq` |
| `hw.sample` | 主键冲突 ⇒ 什么都不做（同一次采样重发无意义） | `ON CONFLICT DO NOTHING` |
| `event` | `event_id` 冲突 ⇒ 什么都不做 | `ON CONFLICT DO NOTHING` |
| `sys.snapshot` | `snapshot_id` 冲突 ⇒ 什么都不做 | `ON CONFLICT DO NOTHING` |
| `asset.register` | `(node_id, path)` 冲突 ⇒ 更新 size/file_count/manifest（文件可能被覆盖写） | `ON CONFLICT (node_id, path) DO UPDATE SET …` |
| `dataset.register` | `(node_id, path, sha256)` 冲突 ⇒ 什么都不做 | `ON CONFLICT DO NOTHING` |

整批写入使用**单事务**：任一条记录违反约束（不进 `rejected` 的硬错误）则整批回滚并返回 4xx，客户端**不重试**（进 `dead/`），避免毒丸批次卡住队列。

### 2.10 缺口检测与"丢点"可见性

服务端在每个批次落库后：
1. 记 `client_sessions.last_seq[stream]`；
2. 若 `batch.seq_lo > last_seq[stream] + 1` ⇒ `gap = seq_lo - last_seq - 1` 累加到 `runs.counters.expected_missing[stream]`；
3. `GET /runs/{id}` 把 `expected_missing`、`client.buffer_dropped` 事件数、`duplicate` 批次占比一起返回。

**为什么必须做**：用户看的是"曲线"，而丢点是唯一会静默骗人的故障模式。宁可图上断一截并在角标写"缺 12 点"，也不要画出一条撒谎的平滑曲线。

### 2.11 时钟漂移处理

| 环节 | 做法 | 取舍 |
|---|---|---|
| 会话初始化 | `POST /api/v1/time` 连做 3 次，取 RTT 最小的一次计算 `offset_ms = ((T1 - t0) + (T1 - t2)) / 2`（T1=服务端时刻，t0/t2=客户端请求前后时刻） | 3 次而非 NTP 长同步：训练机不值得为 10 ms 精度跑一个同步守护进程；RTT 最小样本能滤掉调度抖动 |
| 运行中 | 每次 heartbeat 附带一次 `/time`，`offset = 0.8*offset + 0.2*new`（EWMA α=0.2） | 单次网络抖动不会让曲线跳跃；收敛到真实漂移约 5 个心跳（150 s） |
| 上报 | 每个批次带 `clock{offset_ms, rtt_ms, synced_at_unix_ms}`；**同时给原始 `ts_unix_ms` 与 `mono_ns`** | 服务端掌握全部三个量，将来换算法不需要客户端升级 |
| 存储 | `ts_ms = ts_unix_ms + offset_ms`（校正后）作为绘图时间；另存 `raw_ts_ms` 供审计 | 校正值权威、原始值可回溯 |
| 单调性 | `mono_ns` 只用于算"距上一次采样多少秒"（`interval_s` 实际值），不落库为主时间轴 | 单调时钟不能跨进程/重启，只能做差值 |
| 异常 | \|offset\| > 5000 ms 或 `mono_ns` 回退 ⇒ 发 `client.clock_skew` 事件；UI 在时间轴上打黄色角标 | 让"时间轴怪"变成可解释状态，而不是让人怀疑数据造假 |

### 2.12 版本演进策略（不破坏兼容）

| 规则 | 内容 |
|---|---|
| 主版本 | `schema_version` 主版本不同 ⇒ 服务端返回 `422 unsupported_schema_version`，并在 `hints` 里给出支持的版本；**客户端把记录写 `dead/` 而不是丢弃**，便于诊断 |
| 次版本 | 只增字段，不改语义、不改单位、不删字段；服务端**必须忽略未知字段** |
| 字段废弃 | 先标 `deprecated`（文档 + `GET /capabilities` 列出），至少保留一个大版本后才可移除 |
| 枚举扩展 | 客户端不得依赖服务端枚举全集；未知 `kind`/`status` 在 UI 显示为 `unknown(<原值>)` |
| 能力协商 | `GET /api/v1/capabilities` 返回 `{"schema_version":"1.0","features":[...],"limits":{...}}`，客户端启动时拉一次，据此关掉服务端不支持的功能（如 SSE、分块上传） |
| 扩展位 | `extra` 对象：键必须带命名空间（`vendor.*`），服务端原样存 JSONB、v1 UI 不渲染；这样"其它信息"以后能进库而不改 schema |

---

## 3. 传输机制

### 3.1 方案对比与推荐

| 方案 | 客户端依赖 | 服务端成本 | 断线恢复 | 批量/压缩 | NAT/代理友好 | 结论 |
|---|---|---|---|---|---|---|
| **HTTP/1.1 POST + gzip JSON（推荐）** | **stdlib 即可**（`urllib.request`/`http.client`+`gzip`+`ssl`） | 最熟悉：一个路由 + 一个事务 | 天然"批为单位"：失败即整批留缓冲重发 | 自己控制批大小与 gzip level | ✅ 走 443/15000 式端口，nginx 现成 | ✅ **选它** |
| 行协议（每行一条 JSON / TSV over TCP 或 HTTP chunked） | stdlib 可写 | 需要一个自研 TCP 服务或流式解析器；**部分行丢失时无批次边界**，幂等要做在行级 | 断线后半行会破坏解析 | 无法整批 gzip（逐行压缩无收益） | 私有端口要额外放行 | ❌ 省不了多少带宽，却增加一个自研服务端 |
| WebSocket | ❌ **stdlib 无客户端实现**，需要 `websocket-client`/`websockets` | 4 worker 的 WSGI 栈不原生支持；要换 ASGI/gevent | 需要自研重连与补发 | 需要自己分帧+压缩（`permessage-deflate`） | 需要 nginx `Upgrade` 配置 | ❌ 与"零依赖"直接冲突 |
| MQ（Redis Stream / Kafka / MQTT broker） | 客户端要协议库（`redis`/`paho`）或自写协议 | **多一个常驻有状态服务**，且 cpu75 上已有别人的 Redis 不能碰 | MQ 自身保证 | broker 侧 | 新端口 | ❌ 为每小时几 MB 的遥测引入一个 broker，性价比极低 |
| 文件落地 + 定时 scp（最"土"） | 零依赖 | 需要 cron/ssh 凭据，实时性分钟级 | 天然 | — | 需要 ssh 通道 | ⚠️ 可作**终极兜底**（连 HTTP 都不通时），v1 不做 |

**推荐：HTTPS + 单端点批量 POST + gzip JSON + 本地 WAL 缓冲。** 理由归纳：①与 C1（零依赖）完全兼容；②批次是天然的幂等与重试单位；③nginx 的 gzip/http2/流式配置已在 `mlflow-prod` 验证过，可直接复用模式；④实测数据量（每节点每天 1–16 MB，见 §8.2）根本不需要长连接或 broker。

### 3.2 端点、鉴权与网络

| 项 | 值 | 理由 |
|---|---|---|
| 服务地址（CP0 → cpu75） | `https://172.16.12.75:15001` ✅**已核实端口空闲**（task-2 §二项 2：`BIND_OK`，`ss` 无占用） | 集群内直连不经 WireGuard（AGENTS.md §2.1：走 172.16.12.75 是内网路径；`10.26.15.53` 给浏览器用） |
| 浏览器入口 | `https://10.26.15.53:15001`（校园网直连：实测 29 ms / 5.3–7.8 MB/s，对比 VPN 路径 222–352 ms / 0.53–1.19 MB/s） | 沿用 task-2 §二项 6 实测；延迟低 8–10×、吞吐高 5–10× |
| **绑定规则（关键）** | compose 写 `ports: ["172.16.12.75:15001:443"]`（如需 VPN 侧再加 `"10.13.13.2:15001:443"`）；**绝不可 `bind 10.26.15.53`** | task-2 实测：`10.26.15.53` **不是 cpu75 的网卡地址**，而是校园侧 1:1 NAT；绑定它会 `cannot assign requested address` |
| **服务端自检地址** | cpu75 内部/容器自检一律用 `https://172.16.12.75:15001/healthz`，**不要用 `10.26.15.53`** | task-2 实测：cpu75 访问 `10.26.15.53` **不通（无 hairpin NAT）** |
| 上报端点 | `POST /api/v1/runs`、`POST /api/v1/runs/{run_id}/batches`、`POST /api/v1/time` | 只对外开放这三个写端点，攻击面最小 |
| 上报鉴权 | `Authorization: Bearer <node_token>`（32 B 随机、base64url）；服务端存 `sha256(token)` | 比 Basic Auth 好：每节点独立、可单节点吊销、不改任何用户体系、不吃 cpu75 现有密码体系 |
| **不能用 IP 白名单** | 鉴权基于 token/账号，不做来源 IP ACL | task-2 实测：校园 NAT 改写来源地址（Mac 访问显示为 `10.26.48.168`），IP 不可信 |
| token 分发 | `POST /api/v1/nodes`（管理员，一次性）返回明文 token 一次；节点存 `/root/.trainlive_token`（0600） | 与现有 `/root/.mlflow_cp0_cred` 同模式（明文 0600 文件），运维习惯一致；**绝不出现在命令行参数**（`ps` 可见） |
| UI 鉴权 | nginx `auth_basic` + `/home/liangzhu/trainlive-prod/secrets/htpasswd`（v1 单只读账号） | 用户诉求 5：第一版不做账号管理；后续要账号体系时只换 nginx 的 auth 后端，应用无感 |
| TLS/CA | **复制**（不是只读引用）`/home/liangzhu/mlflow-prod/certs/{ca.crt,ca.key,ca.srl}` 到 `trainlive-prod/certs/`（目录 0700、key 0600），用同一内部 CA 签新证书 `CN=trainlive.cpu75.internal`；**mlflow-prod 原文件不动**（红线 1）；`ca.srl` 必须一并复制（否则两个 `-CAcreateserial` 序列号文件撞号） | task-2 §二项 4：CA 有效期至 **2036-09-30**，已分发过 `ca.crt` 的浏览器/客户端**零改动**即可信任新证书 |
| 证书参数 | RSA3072 / SHA256 / **825 天**；SAN = `DNS:trainlive.cpu75.internal, DNS:cpu75, IP:172.16.12.75, IP:10.26.15.53, IP:10.13.13.2` | task-2 §二项 4；沿用 `mlflow-prod/config/openssl-server.cnf` 的写法（改 CN/SAN 即可） |
| **SAN 以 IP 为主** | UI 与文档里一律给 IP 链接，不要出现 `*.cpu75.internal` 域名 | task-2 实测：`mlflow.cpu75.internal` 等内部域名 **不解析**（`getent hosts` 无结果） |
| compose | **新项目 `trainlive-prod`**：`nginx` + `api` + `postgres` + `cron`(sidecar)，独立网络 `trainlive_frontend/backend(internal: true)`、独立端口、独立卷；容器名统一 `trainlive-` 前缀 | 与 `mlflow-prod` 完全隔离；且 task-2 提示 cpu75 已有同名 `npu-collector`/`hpc-stats` 容器，命名必须避开 |
| 必须复用的 nginx 写法 | `client_max_body_size 0`、`proxy_request_buffering off`、`gzip on`（`gzip_comp_level 5`、覆盖 JSON/JS/CSS）、`http2 on`、`proxy_read_timeout 3600s`、`log_format timed`（`rt=`/`urt=`）、大文件路径单独 `proxy_buffering off` | 均在 `mlflow-prod` 经实测（AGENTS.md §2.6 + task-2 §二项 5） |
| 资源配额 | app 2 CPU / 4 GiB，postgres 4 CPU / 8 GiB，nginx 1 CPU / 512 MiB | cpu75 有 128 核 / 459 GiB 可用（task-2 §一-1），按 mlflow-prod 同量级申请即可 |

### 3.3 批量大小与频率（数值直接可用）

| 通道 | 触发条件 | 上限 | 理由 |
|---|---|---|---|
| `metrics`（train/val） | 攒够 **20 条记录** 或 **2 s** 或 `queue` 里空了 1 s | ≤ 1000 条 / ≤ 1 MiB | 训练每 45 s 才一行；2 s 批量让 UI 延迟 ≤ 2.5 s，同时避免"每 step 一次 POST"（每天 1920 次） |
| `hw.sample` | 攒够 **8 条**（≈2 分钟 @15 s）或 **5 s** | 同上 | 8 条/批让单批 ~7 KB gzip 前 ≈ 1.4 KB，压缩比高（key 高度重复）；2 分钟延迟对硬件趋势图完全够 |
| `events` | **立即发**（不攒），但折叠同 kind 的重复事件（1 s 窗口内同 kind+同 step 合并计数） | — | 事件是因果解释，实时性优先；OOM/失败等关键事件不能等 |
| `run.register` / `sys.snapshot` / `run.finish` | **立即发**，且 `finish` 之前强制 flush 所有队列 | — | 注册/收尾是状态机锚点 |
| `heartbeat` | 每 **30 s** | — | 既做时钟校正，也让 UI 区分"训练卡住"与"上报断了" |

**压缩与体积（算术）** `[推算]`
- 单条 `hw.sample`（8 卡 × 12 数值 + host 9 项）JSON ≈ 3.0 KB（key 字符串占比 >85%）；
- gzip level 6（key 重复率极高）压缩比实测同类数据约 **8–12×**，取 10× ⇒ 线上约 **300 B/批·条**；
- 8 条一批 ⇒ 请求体 ≈ **2.4 KiB**；每样本 300 B ⇒ 平均 **20 B/s ≈ 0.16 kbit/s**（8 卡 × 15 字段的完整硬件遥测只占这点带宽）；**即使 CP0 到 cpu75 只有 1 Mbps，也占用不到 0.02%**；
- 单条 `metrics` ≈ 260 B，20 条一批 ⇒ 5.2 KB → gzip ≈ **0.6 KB**；
- 头部与 TLS 开销：每批 1 次往返（keep-alive 复用连接），@15 s 通道每 2 分钟一次往返；即使 RTT 160 ms（VPN 最差实测值）也仅占用 0.13% 的墙钟时间。

**连接管理**：`http.client.HTTPSConnection` 长连接复用（`Connection: keep-alive`），空闲 60 s 主动关闭；每次请求显式 `timeout=(3.05, 10)`（连接、读取）。`urllib3`/`requests` 的自动重试**不要**——它会把一次 SSL 错误变成"静默挂起"，这是 CP0 上已踩过的坑（README §2.2）。

### 3.4 离线缓冲与断线重连（磁盘 WAL）

**目录布局（在训练节点本地盘，绝不放 NFS）**

```
/var/lib/trainlive/
├── buffer/
│   ├── tmp/                     # 写入中：write → fsync → os.replace() 原子入队
│   ├── pending/<seq>-<batch_id>.json.gz     # 待发送（文件名前缀=seq 保证 FIFO）
│   ├── inflight/<seq>-<batch_id>.json.gz    # 正在发送（崩溃后由启动扫描回收→pending）
│   └── dead/<seq>-<batch_id>.json.gz        # 4xx/毒丸批次，保留 7 天供诊断
├── state/
│   ├── session.json             # run_id / session_id / 各 stream 的 seq 水位
│   └── clock.json               # offset_ms/rtt_ms/synced_at
└── hw.lock                      # flock 文件（§3.7 节点级 leader 选举）
```

**发送状态机（每批）**

```
enqueue:  record → 内存 queue.Queue(maxsize=2000) ──(put_nowait 失败即计数丢弃)
writer :  取批 → json.dumps → gzip → tmp/ 写+fsync → os.replace(pending/)   ← 唯一磁盘 IO 路径
sender :  pending 取最老 → os.replace(inflight/) → POST
            2xx               → unlink(inflight) ；清 backlog
            网络类失败         → os.replace 回 pending/，attempts+1，退避重试
            408/429           → 回 pending/，按 Retry-After（无则 5 s）
            4xx(其他)          → 移入 dead/，发 client.buffer_dropped(原因=http_4xx) 事件
            5xx               → 回 pending/，退避重试（服务端故障不应丢数据）
crash  :  启动时把 inflight/* 全部搬回 pending/ （至少一次投递，服务端幂等兜底）
```

**退避策略**：`delay = min(60, 1 * 2**attempts) * (0.5 + random())`，attempts 上限用于 `dead/` 归档（默认 20 次 ≈ 累计 15 分钟以上）；断线期间退避封顶 60 s，保证恢复后 1 分钟内开始回放。

**配额**：`buffer_max_mb` 默认 **512 MB**（本地盘占用上限，训练 checkpoint 也要写本地盘，不能抢占）。启动与每 5 分钟检查一次：
- `du(buffer) > 80%` ⇒ 发 `client.buffer_dropped(warn)` 事件；
- `du(buffer) > 100%` ⇒ 按 §3.5 优先级删最老的 pending 批次，直到降到 70%。

**回放限速**：`replay_rate_max_bps` 默认 **8 MB/s**，`replay_max_inflight` 默认 **8 批**；回放批带 `is_replay=true` 头，服务端可把它们写入低优先级路径并单独计数（`runs.counters.replayed_batches`）。理由：断网 1 小时后积压可能几十 MB，回放不能把训练本身的指标上报饿死，也不能打满内网。

### 3.5 背压与丢弃策略

每个流有优先级，**训练线程永不等待**（`put_nowait` → `queue.Full` ⇒ 立即按优先级处理）：

| 优先级 | 流 | 内存队列满时 | 磁盘缓冲超配额时 | 说明 |
|---|---|---|---|---|
| **P0 不可丢** | `run.register` / `run.finish` / `event(severity=error)` / `client.clock_skew` / `asset.register`(关键 checkpoint) | **走独立保留队列（512 槽）**，不与 P1/P2 争用；该队列满时丢弃其中最老的"非锚点"事件（保留 `run.register`/`run.finish`）并计数 | **永不删除**；若配额仍不足则删 P2/P1，并接受磁盘超限 | 丢注册/结束会让 run 变成"孤儿"；丢 checkpoint 事件会让"模型在哪"失去线索。**注意：调用线程仍只做 `put_nowait`，绝不同步写盘**（§4.5-1 的结构保证不被 P0 破坏）|
| **P1 尽量不丢** | `metrics`（train/val）、`heartbeat` | 丢最老的 metrics 批（计数） | 删最老 pending（计数） | 指标可重算（日志还在），但重算成本高 |
| **P2 可丢** | `hw.sample` | 丢最老 | 优先删最老（硬件曲线缺一段可接受） | 采样本身就是"高频低价值" |
| **P3 可丢** | `client.parser_miss` 的原始行样本、调试事件 | 直接丢 | 直接丢 | 纯诊断 |

丢弃**必须留痕**：每次丢弃批量合并成一条 `client.buffer_dropped` 事件（`stream/count/reason/oldest_ts/newest_ts`），P0 保证送达。这样 UI 上能显示"硬件通道缺 340 点（缓冲超限）"，而不是无声的直线。

### 3.6 幂等与重放（端到端）

| 层 | 键 | 结果 |
|---|---|---|
| HTTP | `batch_id`（UUID4，客户端生成，随批持久化到文件名） | 服务端 `ingest_batches` 命中 ⇒ `200 {"duplicate":true}`，零写入 |
| 记录 | `(run_id, stream, step, metric)` / `(run_id,node_id,sample_seq)` / `event_id` / `snapshot_id` | 复合主键 `ON CONFLICT`（§2.9 表） |
| 会话 | `(session_id, stream, seq)` | `client_sessions.last_seq` 检测缺口；`seq <= last_seq` 的重复批即使 `batch_id` 丢了也能被记录级键挡住 |

**三重冗余的理由**：`batch_id` 丢失的可能路径是真实的——客户端崩溃在 `os.replace()` 之后、服务端已落库之前；此时重启后 `batch_id` 仍在文件名里（所以能挡住），但如果运维手工把 `pending/` 拷到另一个节点重放，记录级键就是最后一道闸。

### 3.7 单机多进程（8 rank）如何去重 NPU 指标

**原则：NPU 状态是"每节点每卡"的事实，与 rank 无关；因此每节点只允许一个 hw 采集者。**

| 场景 | 机制 |
|---|---|
| **(i) sidecar 模式（推荐，默认）** | 由启动脚本在 `torchrun` 之外启动 **1 个** sidecar 进程；它持 `client.role="sidecar"`，独自负责 hw + 日志解析（日志里只有 rank0 会打 iteration 行，见 README）。无需选举 |
| **(ii) `import` 模式（8 个 rank 都 import 了包）** | 每个 rank 都尝试 `fcntl.flock(hw.lock, LOCK_EX \| LOCK_NB)`；**成功者**成为本节点 hw leader（`role="rank0"`，实际身份用 `client.local_rank` 如实上报），失败者只做自己的 `metrics` 上报（若该 rank 产生了指标）。leader 进程死亡 ⇒ 锁自动释放 ⇒ 其他 rank 在下一个采样周期（≤15 s）自动接管 |
| **metrics 上报** | 默认 `trainlive.init(rank_gate="auto")`：只有 **全局 rank 0** 上报（`rank==0 and local_rank==0`）；其他 rank 的 `log_metrics()` 直接返回（不排队、不建连接）。理由：MindSpeed-MM 的 iteration 行只由 rank0 打印，多 rank 上报只会制造重复 step |
| **多机** | hw leader 是**节点级**的，每节点各一个 ⇒ 总采样行数 = 节点数 × 采样次数（§2.5 的 `(run_id,node_id,sample_seq)` 唯一键） |

`hw.lock` **必须在本地盘**：`flock` 在 NFS 上的语义依赖服务端 `lockd`，不可靠（这正是"缓冲目录不放 NFS"的同一原因）。

### 3.8 TLS 与自签 CA（把已知坑写死）

```python
# 唯一正确的客户端 TLS 初始化方式（stdlib）
ctx = ssl.create_default_context(cafile=cfg.ca_bundle)   # 显式传 cafile，不依赖系统库/certifi
ctx.minimum_version = ssl.TLSVersion.TLSv1_2
conn = http.client.HTTPSConnection(host, port, timeout=10, context=ctx)
```

| 坑 | 现象 | 本设计的规避 |
|---|---|---|
| Python 不读系统信任库（用 certifi/或自己的 bundle） | `SSLCertVerificationError: unable to get local issuer certificate`，且被重试退避掩盖成"长时间挂起"（CP0 实测） | **显式 `cafile=`**；不引入 `requests`，从根本上没有 certifi 路径 |
| CA 未指定时默认失败 | 同上 | 启动自检：`trainlive selftest` 依次做 `/healthz` + `/time`，失败打印精确原因并退出 sidecar（**训练照跑**） |
| 为省事关校验 | `--insecure` 一旦进生产，中间人可注入假指标 | `--insecure` 需同时给 `--i-know-what-i-am-doing`，且每次启动在 sidecar 日志与 `sys.snapshot.collection.warnings` 里留痕；UI 对 insecure 会话打红角标 |
| 证书 SAN 缺 IP / 用了域名 | 浏览器/客户端报主机名不匹配 | 新证书 SAN 必须含 `IP:172.16.12.75`、`IP:10.26.15.53`、`IP:10.13.13.2` + `DNS:cpu75`（task-2 §二项 4 已核实：`*.cpu75.internal` **不解析**，域名 SAN 只是占位，UI 一律用 IP） |
| 时间不同步导致证书校验失败 | `certificate is not yet valid` | §2.11 的时钟校正**只用于数据**，证书校验用系统时钟。cpu75 侧已确认正常（`chronyc tracking` Stratum 3，偏差 **-0.000197 s**，task-2 §附录）；**CP0 侧待 task-1 回填**；客户端启动时若发现本地时间与服务器差 >5 min 直接发 `client.clock_skew(error)` |

### 3.9 超时/重试/限流数值表（直接实现）

| 参数 | 默认 | 说明 |
|---|---|---|
| `connect_timeout_s` | 3.05 | 沿用 `requests` 的经典取值，避免 TCP SYN 重传等待 |
| `read_timeout_s` | 10 | 单批 ≤1 MiB，10 s 足够；**不做无期限等待** |
| `total_deadline_s` | 20 | 单次 POST 的墙钟上限（含连接+发送+读） |
| `max_attempts_network` | 20 | 网络类失败 |
| `max_attempts_http5xx` | 20 | 5xx |
| `backoff_base_s` / `backoff_cap_s` | 1 / 60 | 指数退避 + 抖动 |
| `retry_after_honor` | true | 429/503 的 `Retry-After` |
| `replay_rate_max_bps` | 8 MB/s | 回放限速 |
| `replay_max_inflight` | 8 | 回放并发批数 |
| `keepalive_idle_s` | 60 | 长连接空闲上限 |
| `max_batch_records` / `max_batch_bytes` | 1000 / 1 MiB | 服务端硬限，客户端发送前自行切批 |
| `user_agent` | `trainlive/0.1.0 (python-urllib; node=cp0)` | 便于 nginx 日志区分来源 |
| `request_header` | `X-TL-Schema: 1.0`, `X-TL-Node: cp0`, `X-TL-Session: …`, `X-TL-Replay: 0/1` | 排障与限流分桶 |

---

## 4. 客户端包形态（`trainlive`）

### 4.1 发布与安装（绕开无公网 PyPI）

| 方式 | 做法 | 取舍 |
|---|---|---|
| **A. 纯目录 + `PYTHONPATH`（推荐首发）** | `scp -r trainlive CP0:/home/finetune_qwen3_6_35B/MindSpeed-MM/`；启动脚本 `export PYTHONPATH=$PWD:$PYTHONPATH`；`python3 -m trainlive sidecar …` | **零安装、零依赖、零 pip 副作用**。CP0 的 `pip install` 有降级 protobuf 的前科，能不装就不装。升级=覆盖目录，回滚=`cp -r` 旧目录 |
| B. 纯 Python wheel（无平台/无 ABI 标签） | `python3 -m pip wheel --no-deps .`（在 cpu75 或本地打包）得到 `trainlive-0.1.0-py3-none-any.whl`，scp 后 `pip install --no-index --no-deps` | 便于多机统一版本；但引入了"装包"动作。**若选 B，必须在安装前后各跑一次 `pip list > before/after` 并 diff，确认零依赖变化**（把 C1 变成可验证的门禁） |
| C. 单文件脚本 | 全部塞进一个 `.py` | 便于分发但难维护（>1500 行）；不推荐，只适合应急 |

`trainlive` 的运行要求：**Python ≥ 3.9**（CP0 是 3.11.15，cpu75 是 3.9，服务端不复用此包）。导入期不做任何 IO（不读文件、不连网、不起线程），保证 `import trainlive` 的代价 ≈ 0（<1 ms）。

### 4.2 模块划分

```
trainlive/
├── __init__.py        # 公共 API 导出（init/log_metrics/log_event/note/finish/register_*），__version__
├── __main__.py        # python3 -m trainlive {sidecar|selftest|archive|dataset|report}
├── config.py          # Config dataclass；优先级 命令行 > 环境变量 > JSON 配置文件 > 默认值
├── records.py         # 8 种记录的 dataclass + to_wire()；schema_version 常量；时间戳三元组工具
├── clock.py           # /time 三次取样、EWMA offset、skew 告警
├── transport.py       # HTTPSConnection 复用、gzip、鉴权、批切分、重试/退避、多 sink
├── buffer.py          # 磁盘 WAL：tmp→pending→inflight→dead；配额与优先级丢弃；崩溃回收
├── pipeline.py        # 内存队列 + 优先级 + 批聚合策略（§3.3）+ 丢弃计数
├── sampler_hw.py      # npu-smi 解析（8 卡配对）、host 指标、采样调度
├── sampler_sys.py     # sys.snapshot 采集（/proc、/etc/os-release、npu-smi -t board）
├── logtail.py         # 日志 tail（只跟踪新增行）+ 正则解析（iteration/val/checkpoint/错误）
├── assets.py          # checkpoint 清单（file_count/size/manifest_sha256）、路径与 storage 判定
├── datasets.py        # 数据集登记：采样前 N 行推 schema、清单哈希、元信息
├── archive.py         # 归档执行器（nfs-local / push-upload 两种节点侧模式）
├── yamlsnip.py        # 极简 YAML 值抽取（白名单键正则，不实现完整 YAML）
├── redact.py          # 环境变量/日志片段脱敏
├── api.py             # 进程内全局句柄 + 线程安全门面（供 import 模式使用）
└── cli.py             # 子命令实现与 --help 文案
```

**为什么拆 `pipeline` 与 `transport`**：训练线程只接触 `pipeline`（`put_nowait`，微秒级），网络/磁盘在 `transport`+`buffer` 的 daemon 线程里；这样"不阻塞训练"是**结构保证**而不是"记得加 try"。测试也可以只测 `pipeline`（喂 10 万条记录，断言主线程耗时 < 5 ms），不必起服务端。

### 4.3 最小 API 表面（签名级，直接照此实现）

```python
# ---------- trainlive/__init__.py 对外 API ----------
def init(
    run_name: str | None = None,
    *,
    project: str | None = None,          # 对应 MLflow experiment 的分组语义
    server: str | None = None,           # https://172.16.12.75:15001
    token: str | None = None,            # 一般不用传，从 token_file 读
    token_file: str = "/root/.trainlive_token",
    ca_bundle: str = "/root/trainlive_ca.crt",
    node_id: str | None = None,          # 默认 hostname 规范化
    config_path: str | os.PathLike | None = None,   # 训练 YAML（登记摘要+全文）
    script_path: str | os.PathLike | None = None,   # 启动脚本（登记+上传）
    log_path: str | os.PathLike | None = None,      # import 模式下由本进程直接解析
    hw_interval_s: float = 15.0,
    heartbeat_interval_s: float = 30.0,
    hw_enabled: bool = True,
    rank_gate: str = "auto",             # auto|always|never
    tags: Mapping[str, str] | None = None,
    enabled: bool | None = None,         # None → 看 TRAINLIVE_DISABLE / 配置
    buffer_dir: str = "/var/lib/trainlive/buffer",
    buffer_max_mb: int = 512,
    fail_open: bool = True,              # 恒为 True：任何异常都不抛给训练
) -> "RunHandle": ...

def log_metrics(step: int, values: Mapping[str, float], *, stream: str = "train") -> None: ...
def log_grad_norm(step: int, grad_norm: float) -> None:            # 语法糖
def log_loss(step: int, loss: float, *, stream: str = "train") -> None: ...
def log_event(kind: str, *, step: int | None = None, severity: str = "info",
              message: str | None = None, payload: Mapping | None = None,
              event_id: str | None = None) -> None: ...
def note(text: str, *, step: int | None = None) -> None: ...
def log_system_snapshot(force: bool = False) -> None: ...
def register_asset(kind: str, path: str, *, step: int | None = None, name: str | None = None,
                   keep: bool = False, compute_manifest: bool = True,
                   model_ref: Mapping | None = None) -> str | None: ...   # 返回 asset_id
def register_dataset(name: str, path: str, *, role: str, fmt: str | None = None,
                     meta: Mapping | None = None, tags: Sequence[str] | None = None,
                     scan_lines: int = 100) -> str | None: ...
def heartbeat() -> None: ...
def flush(timeout_s: float = 2.0) -> bool: ...       # 仅供收尾调用；训练中途不要用
def finish(status: str = "finished", *, exit_code: int | None = None,
           summary: Mapping | None = None) -> None: ...
def current_run() -> "RunHandle | None": ...

# ---------- RunHandle（上下文管理器） ----------
class RunHandle:
    run_id: str | None                  # 服务端返回（离线时可能为 None，稍后补）
    client_run_id: str
    def log_metrics(self, step: int, values: Mapping[str, float], *, stream: str = "train") -> None: ...
    def log_event(self, kind: str, **kw) -> None: ...
    def finish(self, status: str = "finished", *, exit_code: int | None = None) -> None: ...
    def __enter__(self) -> "RunHandle": ...
    def __exit__(self, exc_type, exc, tb) -> bool:      # 异常时 status="failed"；**返回 False（不吞训练异常）**
        ...
```

**契约（写进 docstring，测试要断言）**
1. **所有函数在 `fail_open=True`（默认）下永不抛异常**；内部异常只写 sidecar 日志 + 计数器。
2. `log_metrics` / `log_event` 的典型耗时 **< 50 µs**（一次 `queue.put_nowait` + dataclass 构造），最坏（队列满）< 200 µs。
3. `finish()` 的等待上限 = `flush(timeout_s=2.0)`；超时即放弃（未发数据留在磁盘，下次启动回放）。
4. `enabled=False` 时所有函数是空操作（可安全留在训练脚本里）。
5. 未 `init()` 就调用 ⇒ 空操作 + 一条 WARN（不抛）。

### 4.4 两种用法

**(i) 零侵入 sidecar（默认推荐）**

```bash
cd /home/finetune_qwen3_6_35B/MindSpeed-MM
export PYTHONPATH=$PWD
export TRAINLIVE_SERVER=https://172.16.12.75:15001
export TRAINLIVE_CA_BUNDLE=/root/trainlive_ca.crt

python3 -m trainlive sidecar \
  --log logs/train_20261008_003101.log \
  --config examples/qwen3_6/qwen3_6_35B_verify_config.yaml \
  --script finetune_qwen3_6_35B_verify.sh \
  --project qwen3.6-35b-verify --run-name qwen36-35b-verify-20261008 \
  --hw-interval 15 --checkpoint-root ./save_path \
  --register-assets --upload-config --upload-script \
  > logs/trainlive_20261008_003101.log 2>&1 &
```

启动脚本改动量：**新增 1 个后台进程 + 收尾 1 段 kill 逻辑**（与现有 `finetune_..._mlflow.sh` 同构，torchrun 行一字不改）。`TRAINLIVE_DISABLE=1` 一键旁路。

**(ii) 训练脚本内 `import`（手动打点 + 自动采集）**

```python
import trainlive

run = trainlive.init(
    run_name="qwen36-35b-verify-20261008",
    project="qwen3.6-35b-verify",
    config_path="examples/qwen3_6/qwen3_6_35B_verify_config.yaml",
    hw_interval_s=15,          # 自动起 hw 采集线程（flock 选主）
    log_path=None,             # 不 tail 文件：由训练循环手动打点
)
# 训练循环里（MindSpeed-MM 之外的自研脚本；框架源码不改）
trainlive.log_metrics(step, {
    "train/loss": loss, "train/lr": lr, "train/grad_norm": grad_norm,
    "train/iteration_time_ms": elapsed_ms, "train/consumed_samples": consumed,
    "train/global_batch_size": gbs,
})
trainlive.log_event("checkpoint.saved", step=step, payload={"path": ckpt_dir})
trainlive.register_asset("checkpoint.dcp", ckpt_dir, step=step, keep=True)
trainlive.finish("finished", exit_code=0)
```

**并列推荐**：`import` 模式**也可以**只调用 `trainlive.init(log_path=...)` 而不手动打点——此时包内起一个 tail 线程复用 sidecar 的解析器，训练脚本只多一行 `import trainlive; trainlive.init(...)`。这是"最小侵入"的中间档，建议作为实际落地方式（1 行代码 + 自动采集），而把纯手动打点留给自研训练循环。

### 4.5 "上报绝不影响训练"的工程实现要点（12 条 checklist）

| # | 要点 | 反例（必须避免） |
|---|---|---|
| 1 | 训练线程只做 `queue.put_nowait()`；**所有** socket/磁盘/子进程操作在 daemon 线程 | 在 `log_metrics()` 里同步 POST |
| 2 | 队列 `maxsize=2000`；`queue.Full` ⇒ 按优先级丢弃 + 计数，**绝不阻塞** | `queue.put()`（无超时）|
| 3 | `run.finish()` 最多等 2 s；`atexit` 钩子里同样 ≤2 s，之后 `os._exit` 级别的放弃 | `thread.join()` 无超时 |
| 4 | 所有采集函数（`npu-smi`、`/proc` 读、清单遍历）都有 `timeout`（subprocess 20 s、文件遍历 60 s） | `subprocess.run` 不带 timeout |
| 5 | 主线程不打开任何 socket；连接建立延迟到 sender 线程第一次发送 | `init()` 里同步握手 |
| 6 | 每类异常分别计数（`http_fail/parse_miss/npu_fail/buffer_drop`），心跳携带 | 只有一个 `except: pass` |
| 7 | 采集线程崩溃 ⇒ 用 `threading.excepthook` 记录并**不重启**（宁可停采，不起风暴） | 无限重启线程 |
| 8 | 大目录清单（131 GB/137 文件）在后台线程算，且**限制 rglob 深度与条目数**（>10 万条则只报 size/count 估算并标 `partial`） | 在训练线程里 `rglob` 一千万文件 |
| 9 | 子进程用固定 argv 列表（`[exe, "-t", "usages", "-i", str(nid)]`），不拼 shell 字符串 | `shell=True` 注入 |
| 10 | 所有输出写自己的日志文件，**不写 stdout**（避免污染 `tee` 出去的训练日志、破坏解析） | `print()` 到训练 stdout |
| 11 | `signal(SIGTERM)` 处理器里只设 flag，不做 IO；收尾在正常路径完成 | 信号处理器里发网络请求 |
| 12 | 用 `SIGPIPE`/`BrokenPipeError`/`ssl.SSLError`/`socket.timeout` 全部归入"网络类失败"走退避，不升级为致命 | 未捕获异常冒泡到训练脚本 |

### 4.6 日志解析：正则与容错（沿用实测格式）

```python
# 与 cpu75 scripts/log_training_run.py 同源；容忍空格差异
METRIC_RE = re.compile(
    r"iteration\s+(?P<step>\d+)\s*/\s*(?P<total>\d+)\s*\|"
    r"\s*consumed samples:\s*(?P<samples>\d+)\s*\|"
    r"\s*elapsed time per iteration \(ms\):\s*(?P<elapsed>[0-9.]+)\s*\|"
    r"\s*learning rate:\s*(?P<lr>[0-9.Ee+-]+)\s*\|"
    r"\s*global batch size:\s*(?P<batch>\d+)\s*\|"
    r"\s*loss:\s*(?P<loss>[0-9.Ee+-]+)\s*\|"
    r"\s*grad norm:\s*(?P<grad>[0-9.Ee+-]+)"
)
SAVE_RE = re.compile(
    r"(?:Saved checkpoint to[^\n]{0,200}?iter[_ ]?(?P<i1>\d+)"
    r"|Saving checkpoint at iteration[^\d]{0,10}(?P<i2>\d+))", re.IGNORECASE)
VAL_RE = re.compile(r"validation after iteration\s+(?P<iter>\d+).*?validation loss:\s*(?P<loss>[0-9.Ee+-]+)")
```

| 容错机制 | 规则 |
|---|---|
| 疑似行未命中 | 行内同时含 `iteration` 与（`loss` 或 `grad norm`）但 `METRIC_RE` 未命中 ⇒ `parse_miss_total += 1`，**最多保留 5 条原文样本**（每条截断 200 B）作为 `client.parser_miss` 事件 payload，然后停止采集样本（防日志洪水） |
| 多行块 | MindSpeed-MM 的 rank 前缀（`[Rank 0 \| Local Rank 0] …`）不影响 `search()`；若将来出现跨行输出，按"续行拼接上一次未完成行"处理（保留 last_line 缓冲，最多拼 4 KB） |
| step 回退/重复 | 同一 step 重复出现 ⇒ 上报两次，服务端 LWW 覆写（§2.9）；step 大幅回退（>100）⇒ 视为新一段训练，发 `client.parser_miss(warn, reason=step_regression)` |
| 日志轮转/重建 | 记录 inode + size；inode 变化或 size 变小 ⇒ 视为新文件，从 0 开始 tail 并记事件（不重放旧内容） |
| 编码 | `errors="replace"` 打开，避免非 UTF-8 字节导致线程崩溃 |
| 启动位置 | 默认 `SEEK_END`（只看新增）；`--from-start` 可重放历史（导入历史 run 用），并置 `is_replay=true` |

### 4.7 配置（优先级与全字段）

优先级：**命令行 > 环境变量 `TRAINLIVE_*` > `--config-file`(JSON) > 内置默认值**。选 JSON 而非 YAML 作客户端配置：stdlib 无 YAML，且 JSON 更适合"程序写、程序读"的配置文件。

```json
{
  "server": "https://172.16.12.75:15001",
  "ca_bundle": "/root/trainlive_ca.crt",
  "token_file": "/root/.trainlive_token",
  "node_id": "cp0",
  "project": "qwen3.6-35b-verify",
  "hw_interval_s": 15.0,
  "heartbeat_interval_s": 30,
  "metric_batch": { "max_records": 20, "max_wait_s": 2.0 },
  "hw_batch": { "max_records": 8, "max_wait_s": 5.0 },
  "buffer_dir": "/var/lib/trainlive/buffer",
  "buffer_max_mb": 512,
  "replay_rate_max_bps": 8388608,
  "connect_timeout_s": 3.05,
  "read_timeout_s": 10,
  "log_level": "info",
  "sinks": ["trainlive"]
}
```

环境变量（全部 `TRAINLIVE_` 前缀）：`SERVER`/`CA_BUNDLE`/`TOKEN`/`TOKEN_FILE`/`NODE_ID`/`PROJECT`/`RUN_NAME`/`HW_INTERVAL_S`/`BUFFER_DIR`/`BUFFER_MAX_MB`/`LOG_PATH`/`CONFIG_PATH`/`DISABLE`/`DEBUG`/`INSECURE_TLS`。

**训练节点 `node_id` 取值规则**（避免容器重建后改名导致历史断裂）：
1. 显式 `--node-id` 优先；
2. 否则读 `/etc/trainlive/node_id`（运维一次性写入的稳定标识）；
3. 否则 `hostname` 规范化（小写、截断 32 字符、非 `[a-z0-9-]` 替换为 `-`）；
4. 容器内 hostname 常为随机串 ⇒ **部署时必须在配置文件里写死 `node_id`**（本场景写 `cp0`），并在 `sys.snapshot` 里同时保留真实 hostname 与容器 ID 供追溯。

---

## 5. UI 信息架构

### 5.1 页面地图

```
/                       → 重定向到 /runs
/runs                   P0 运行总览（列表 + 过滤器 + 关键状态）
/runs/{run_id}          P1 运行详情（实时）  ── Tab: 概览 | 指标 | 硬件 | 配置 | 事件 | 资产 | 数据
/hardware               P2 硬件监控总览（所有节点 × 所有卡，实时）—— 见下方变更说明
/hardware/{node_id}     P2b 单节点 8 卡详情（热力 + 时序）—— 见下方变更说明
/models                 P3 模型归档（资产列表 + 一键存档 + 作业进度）
/datasets               P4 数据集（分条目 + 元信息）
/datasets/{dataset_id}  P4b 数据集详情（元信息 + 文件清单 + YAML/JSON 只读高亮查看器）
/settings               P5 系统信息（只读：节点/采集间隔/保留策略/服务版本）
```

> ⚠️ **变更（2026-10-16）**：`/hardware`、`/hardware/{node_id}` 这两个 **trainlive 路由已删除**
> （连同 `pages/hardware.html` 模板）。现在 `https://10.26.15.53:15001/hardware` 由 nginx
> `location /hardware/` **反向代理**到宿主机原生的 NPU 监控看板
> （`npu-mon.service`，`:8095`），页面内容就是那个看板：**集群节点级**硬件（18 节点 / 144 卡）。
> 单次训练的硬件视图仍在 `run_detail` 页的 `#hardware` 区块（复用
> `fragments/hw_matrix.html` 与 `GET /api/v1/nodes/hw/latest`）。

第一版（v1）**只做只读展示**，唯一写操作是"一键存档"与"登记条目"（§5.5）。

### 5.2 每页要素

**P0 `/runs` 运行总览**

| 区块 | 要素 |
|---|---|
| 过滤器 | 项目（多选）、状态（running/finished/failed/stale）、节点、时间范围、按 tag、全文搜索（run_name/client_run_id/launcher.command 子串） |
| 列表列 | run 名 · 项目 · 状态徽标 · 开始时间（本地时区）· 已运行时长 · 进度 `last_step/total_steps`（+进度条）· 最终/当前 `train/loss` · `val/loss`（若有）· 节点数×卡数 · 平均卡利用率（最新）· 资产数/总大小 · 采集健康（丢点/回放/解析 miss 角标）|
| 排序 | 开始时间（默认倒序）、loss、时长、磁盘占用 |
| 快捷区 | 顶部 4 个 KPI 卡：运行中 run 数、今日新增 run 数、`/share` 归档占用与余量、近 24 h 上报吞吐（批/分钟） |
| 行为 | 行点击进 P1；"复制 run_id"；"打开原始日志路径"（仅展示路径文本，不做远程文件浏览） |

**P1 `/runs/{run_id}` 运行详情（实时）**

| Tab | 要素 |
|---|---|
| 概览 | 状态与时长、进度（step/total + ETA：用最近 20 step 的平均 `iteration_time_ms` 外推）、关键指标 4 卡（当前 loss / 最优 val loss / lr / 采集健康）、节点与卡拓扑小图（8 卡网格 + 每卡 util 底色）、最近 5 条事件、最新 `sys.snapshot` 摘要（驱动/CANN/型号/卡数）|
| 指标 | `train/loss` 与 `val/loss` **同一张图**（val 用实线圆点 + 点旁数值标注）、`train/lr`、`train/grad_norm`、`train/iteration_time_ms`、派生吞吐（samples/s）；X 轴 step，Y 轴可切 log；loss 图**同时画原始值与 EMA 平均值**（EMA 0.25，UI 侧派生，见 §5.4）、区间缩放、hover 十字线显示精确值、图例可关单条；**下载 CSV**（当前视图范围）|
| 硬件 | 上：8 卡 × 指标的**热力带**（util/HBM/温度/功耗 四个小热力条，横轴时间）；下：折线图（默认 avg util + max temp + sum power 三条聚合线，可展开逐卡 8 条）；采样间隔变化以竖虚线标注（`interval_s` 变化点）；**缺采样以断线显示**（不做插值）；时间轴用校正后时间 |
| 配置 | 左：`config.key_params` 表格（lr/train_iters/save_interval/micro_batch_size/并行策略…）；右：YAML 原文只读查看器（语法高亮、行号、可复制、可全屏）；下方：启动脚本全文、`config.sha256` 与"同配置的其它 run"链接 |
| 事件 | 竖向时间线，按 `severity` 着色；每条显示 `kind`、step、时间、`message`、payload 折叠表格；支持按 kind 过滤；checkpoint 事件带"去归档"按钮（跳到 P3 并预填） |
| 资产 | 表格：kind/name/step/绝对路径/大小/文件数/创建时间/归档状态；操作：一键存档（打开确认对话框，含目标根目录、校验方式、是否删除源）；尚未登记的资产可手工"扫描 save_path 并登记" |
| 数据 | 本 run 关联的数据集条目（train/val 分组），点进 P4b |

**P2 `/hardware` 硬件监控**

| 区块 | 要素 |
|---|---|
| 节点选择 | 顶部节点标签（`cp0`、未来 `cp0-n2`…），带在线/离线（基于 `last_seen_ms`）|
| 卡网格 | 每节点一张卡片，内含 8 个小方格（卡号 + util% + HBM% + 温度）；颜色阈值：util <10% 灰、10–70% 蓝、>70% 绿；温度 >75 °C 橙、>85 °C 红；HBM >90% 红 |
| 节点表 | 节点名、IP、NPU 型号×数量、驱动/CANN、CPU/内存使用率、本地盘与 `/share` 余量、最近采样时间、采样间隔、丢失点数 |
| 实时曲线 | 选定节点+指标的滚动 30 分钟窗口（默认 avg util / max temp / sum power / sum HBM）|

**P3 `/models` 模型归档**

| 区块 | 要素 |
|---|---|
| 汇总 | 归档根目录、`/share` 用量条（阈值 70% 黄 / 85% 红）、已归档总大小、作业队列长度 |
| 资产列表 | 按模型族分组（`model_ref.family`）：run · step/里程碑 · 源路径 · 大小 · 文件数 · manifest sha256（可复制）· 创建时间 · 归档状态徽标 · 目标路径（归档后）|
| 一键存档 | 对话框：目标根目录（下拉白名单，默认 `/share/users/liangzhu/trainlive-archive/artifacts/<project>/<run_name>/<step>-<kind>`）、方式（自动/强制 `nfs-local`/`rsync-ssh`/`push-upload`）、限速（默认不限制，可填 MB/s）、校验（`manifest` 默认 / `sha256` 全量）、是否删除源（默认**否**，需二次确认勾选）|
| 作业进度 | 进度条（`bytes_done/bytes_total`）、速率、ETA、已传文件数、当前文件、日志尾部 20 行、可取消；失败显示 `error` 与"重试"；`retry` 幂等（已传文件按 size 跳过）|

**P4 `/datasets` 数据集**

| 区块 | 要素 |
|---|---|
| 分组 | 按 `role`（train/val/eval/test）分组，组内按 name 排序 |
| 列表 | 名称 · role · 格式 · 路径 · 大小 · 文件数 · 样本数 · sha256（短）· 来源 · 标签 · 关联 run 数 |
| 详情 | 元信息表（全部 `meta.*` 平铺 + `schema.fields` 表）、文件清单（相对路径/大小/修改时间）、"预览"按钮打开只读查看器 |
| 查看器 | **YAML/JSON 只读**：语法高亮（前端 Prism/highlight.js 本地打包，不引 CDN）、行号、折叠、搜索、复制；大文件按需分页（服务端 `GET /files/preview?offset=&limit=`，默认 256 KB / 2000 行上限）；**明确只读**（无编辑、无保存） |
| 登记 | 手工登记表单（name/role/path/format/meta/tags）或节点侧 `python3 -m trainlive dataset register …` |

**P5 `/settings` 系统信息（只读）**

节点清单与状态、每节点采集间隔（服务端 hint）、保留策略（§8.4）、schema 版本与 capabilities、服务版本/构建时间、`/share` 与根盘容量。**不放任何"启动/编辑训练"入口**。

### 5.3 实时刷新策略：轮询 vs SSE（必须穿过已开 gzip/http2 的 nginx）

| 维度 | 增量轮询（推荐 v1） | SSE（推荐二期） |
|---|---|---|
| 实现复杂度 | 低：一个 `GET` + `since_seq` 游标 | 中：服务端长连接管理、断线重连、`Last-Event-ID` |
| nginx 兼容 | 完全无感；gzip/http2 都是加分项 | **必须** `proxy_buffering off` + `proxy_read_timeout 3600s` + 响应头 `X-Accel-Buffering: no`；**且该 location 要 `gzip off`**（gzip 模块会缓冲，事件被压在缓冲区里直到满，实时性直接失效）|
| worker 占用 | 每次请求几十 ms，4 worker 够用 | **每连接占 1 个 worker**（gunicorn 同步 worker）；4 worker ⇒ 第 5 个观众开始排队。必须换 `--worker-class gthread --threads 8` 或独立 ASGI 进程 |
| HTTP/2 | 天然多路复用 | HTTP/2 下 SS​​E 可用，但浏览器对同域连接数限制在 h1 下会更明显（h2 缓解）|
| 断线恢复 | 游标天然支持"续传" | 需 `Last-Event-ID` + 服务端重放缓冲 |
| 延迟 | 2 s（可配 1 s） | < 200 ms |
| 适用 | 训练曲线（分钟级变化）、硬件（15 s 级） | 秒级日志流、事件即时提示 |

**结论：v1 用增量轮询，SSE 列二期并给出配置预案。**

```
页面              轮询周期   请求
/runs/{id} 实时tab  2 s      GET /api/v1/runs/{id}/incremental?since_seq=&since_ts=&max_points=2000
/hardware          5 s      GET /api/v1/nodes/hw/latest
/runs（列表）       10 s     GET /api/v1/runs?status=running&limit=50
/archive 作业进度    2 s（仅当有 running 作业） GET /api/v1/archive/jobs?state=running
静态页面             —       带 ETag / Cache-Control: max-age=60
```

**增量轮询为什么便宜（算术）** `[推算]`：`/incremental` 在 2 s 窗口内最多返回 1 条 metrics + 0–1 条 hw.sample + 0–2 条事件 + 计数器，gzip 前 ≈ 4 KB，**gzip 后 ≈ 0.6–2 KB**；2 s 一次 ⇒ **≤1 KB/s / 观众**，10 个观众也仅 10 KB/s。比"每次全量拉曲线"（数千点 200 KB+）小两个数量级。

**实现要点**
- 服务端为每个 run 维护单调 `record_seq`（服务端全局序列，非客户端 seq），`/incremental?since_seq=` 天然增量；
- 返回体自带 `next_seq` 与 `server_ts_unix_ms`，前端不猜；
- **不用** `Last-Modified`/`If-None-Match` 做实时（秒级变化下 ETag 复用率低，反增握手）；
- 页面隐藏（`document.hidden`）时自动降频到 30 s，可见时立即刷新一次（省 cpu75 与浏览器资源）；
- 轮询失败指数退避到最长 30 s，并在页面顶部显示"实时连接不稳定"。

**二期 SSE 的 nginx 片段（预置，不在 v1 启用）**

```nginx
location = /api/v1/stream/runs {
    proxy_pass http://trainlive-api:8080;
    proxy_http_version 1.1;
    proxy_set_header Connection "";
    proxy_buffering off;                 # 关键：SSE 必须关缓冲
    proxy_cache off;
    proxy_read_timeout 3600s;
    gzip off;                            # 关键：gzip 会缓冲，破坏实时性
    add_header X-Accel-Buffering no;
    add_header Cache-Control "no-cache";
}
```

### 5.4 图表与降采样

| 问题 | 做法 | 理由 |
|---|---|---|
| 长训 20,000 step × 多序列 | **服务端降采样**：`max_points`（默认 2000）用 **min/max 分桶**（每桶保留最小与最大两个点），而不是取平均 | 曲线上的尖峰（loss 突刺、温度峰值）必须保留；均值降采样会把尖峰抹平，等于骗人 |
| 硬件长期曲线 | `bucket_s` 参数（`raw`/`60`/`900`）选择读 `hw_samples` 还是 `hw_rollups` | 一年数据也能秒开（§8.4）|
| 前端渲染 | 单图 ≤ 4000 点；超过则拒绝渲染并提示"请缩小时间范围" | 避免浏览器卡死 |
| 采样间隔变化 | 图上用竖虚线 + tooltip 标注 `interval_s` 旧→新 | 采样密度变化必须可解释 |
| 缺失数据 | 断线（`null` gap），**绝不插值** | 插值会把"采集断了"伪装成"指标平稳" |
| 原始值 + 平均值同图 | 序列声明 `smooth: <alpha>` ⇒ 由 `charts.js` 从**源序列**派生一条 EMA 线，与原始值各画一条（相同 metric 靠 `key` 区分 series id） | 原始值看波动与突刺、平均值看趋势，同图对照不用切页 |
| 平滑的增量正确性 | 每次轮询**从完整源序列整体重算**（不是逐点递推累加），缺口处输出 `null` 且不更新累加器 | 增量幂等；补点/乱序插入后曲线不漂移、不跨缺口连线 |
| `train/loss` 与 `val/loss` | 合并到**同一张图**（val 稀疏 ⇒ 实线圆点 + 值标注） | 直接判断"验证 loss 是否跟随训练 loss 下降"，比两图来回对照直观 |
| 时间轴 | 统一用校正后 `ts_ms`；UI 全局时区 = 浏览器本地时区，tooltip 同时显示 UTC | 跨机对齐已由 §2.11 保证 |

### 5.5 v1 边界（明确非目标，防止范围蔓延）

**做**：运行/指标/硬件/事件/配置的只读展示；模型资产登记与**一键存档**；数据集条目登记与只读高亮查看器；节点与容量展示。

**不做（v1）**：
- ❌ 启动训练、编辑训练配置、停止/重启训练（用户诉求 5：需要账号管理，推迟）
- ❌ 账号与权限体系（UI 用 nginx `auth_basic` 单账号；token 由管理员用脚本签发）
- ❌ 在前端编辑/保存任何训练侧文件（数据集查看器严格只读）
- ❌ 在线推理/评测触发、模型注册表（Model Registry）语义、A/B 对比实验
- ❌ 移动端适配（仅要求 1280 px 以上桌面可用；响应式只做"不塌"）
- ❌ 与 SwanLab/MLflow 的双向同步（只保留 §1.3 的可选 mlflow sink）

**技术栈建议（供 Lead 汇总，非本任务强约束）**：后端 Python 标准库 `http.server`+`ThreadingHTTPServer` 或 FastAPI/uvicorn；前端 Vue3+Vite 或纯静态 + ECharts（**全部本地打包，不引 CDN**，因为 cpu75 内网浏览器可能无外网）；构建产物在 cpu75 上 `docker build` 时 `COPY` 进 nginx 镜像。

**构建可行性（task-2 已核实，直接照做）**：
- 基础镜像本地已有：`python:3.12-slim`（已 pull 成功，33.5 s）、`nginx:alpine`、`nginx:1.28-alpine`、`node:22-alpine`（前端构建用）、`repo.swanlab.cn/self-hosted/postgres:16.1`；**宿主机 python3 是 3.9.9，不要在宿主机跑服务端脚本，用容器内 3.12**；
- `docker.io` 直连不可达，但 registry-mirrors 可用 → 任何新基础镜像都要走 mirror 并在 compose/Dockerfile 里**记录 digest**；
- **离线可复现构建**：`requirements.txt` 全钉版本 → 用 `python:3.12-slim` 容器 `pip download -r requirements.txt -d wheelhouse --only-binary=:all:` → Dockerfile `COPY wheelhouse` + `pip install --no-index --find-links=/wheelhouse`；
- **镜像必须小**：根盘仅剩 106 GB，而 docker 已有 162.7 GB 镜像 + 89 GB build cache（task-2 §二项 3）→ 多阶段构建、`--no-cache-dir`、合并 RUN，**不要引入 CUDA/NPU 级大镜像**。

> 注意区分"客户端零依赖"与"服务端可用框架"：客户端在 CP0（无 PyPI）必须零依赖；服务端在 cpu75（有公网 + mirror）可以正常用框架。

### 5.6 交互与视觉约定

| 项 | 约定 |
|---|---|
| 状态色 | running=蓝、finished=绿、failed=红、aborted=灰、stale=黄（超过 3×heartbeat 无心跳自动置 `stale`） |
| 采集健康角标 | 绿=无缺口；黄=有丢弃/缺口但 <1%；红=≥1% 或有 `http_fail` 持续 >5 min；hover 展开计数器明细 |
| 单位展示 | 大小 `GB`（1024 进制，保留 2 位）、时长 `3d 4h 12m`、百分比 1 位小数、温度整数 |
| 空态 | 每个列表页给"为什么是空的 + 下一步怎么做"（例：`/models` 空态给注册命令示例） |
| 危险操作 | "一键存档"里的"删除源路径"默认不勾、需输入 run 名确认 |
| 无障碍/可复制 | 路径、sha256、run_id 一律提供一键复制；长路径中间省略但 tooltip 全文 |

---

## 6. REST API 端点清单（字段级）

### 6.1 通用约定

| 项 | 约定 |
|---|---|
| Base | `https://172.16.12.75:15001/api/v1` ✅端口已核实空闲（task-2 §二项 2）|
| 编码 | 请求/响应 `application/json; charset=utf-8`；上报端点接受 `Content-Encoding: gzip` |
| 认证 | 上报类：`Authorization: Bearer <node_token>`；查询类：由 nginx `auth_basic` 拦掉（应用侧不再鉴权，仅信任 nginx 注入的 `X-TL-User`）|
| 时间 | 所有响应时间字段同时给 ISO 字符串与 `*_unix_ms`（int，UTC ms）|
| 分页 | `?limit=`（默认 50，上限 500）+ `?cursor=`（不透明游标，来自 `next_cursor`）；**不用 offset**（长列表下 offset 会漂）|
| 排序 | 显式 `?sort=started_at|loss|size_bytes&order=desc`；默认 `started_at desc` |
| 幂等 | 所有 POST 都要求或生成幂等键（见各端点"幂等"列）；重复请求返回 200 + `duplicate=true` |
| 请求体上限 | 上报批 1 MiB（gzip 前）；blob 64 MiB；归档分块 256 MiB |
| 错误体 | `{"error": {"code": "...", "message": "...", "detail": {...}, "request_id": "..."}}` |
| 超时 | 服务端处理单个上报批 ≤ 5 s（`statement_timeout`）；上传/下载走流式 |
| 版本 | 所有请求可带 `X-TL-Schema: 1.0`；缺省视为 1.0 |

### 6.2 上报端点（CP0 → 服务端）

| # | 方法 | 路径 | 鉴权 | 请求体 | 响应 | 幂等键 |
|---|---|---|---|---|---|---|
| A1 | `POST` | `/time` | 免鉴权（仅返回时间，无敏感信息） | 无（空体） | `{"ts":"…+08:00","ts_unix_ms":1791387061123,"server_mono_ns":8123456789}` | — |
| A2 | `POST` | `/runs` | Bearer | 单条 `run.register` 记录（§2.2） | `201 {"run_id":"01J…","client_run_id":"…","created":true,"server_ts_unix_ms":…}`；已存在 ⇒ `200 {"created":false,"run_id":"<既有>"}` | `UNIQUE(project, client_run_id)` |
| A3 | `POST` | `/runs/{run_id}/batches` | Bearer | 信封（§2.1），`records[]` 为 `metrics`/`event`/`hw.sample`/`sys.snapshot`/`asset.register`/`dataset.register` 任意混合 | `200 {"ok":true,"duplicate":false,"applied":{"hw.sample":8},"rejected":[],"acked_seq_hi":407,"hints":{…}}` | `batch_id` + 记录级键 |
| A4 | `POST` | `/runs/by-client-id/{client_run_id}/batches` | Bearer | 同上 | 同上（若 run 不存在则**先自动建 run**：`status=running`、`run_name=client_run_id`、`nodes` 取信封 client 信息，`provisional=true`） | 同上 |
| A5 | `POST` | `/runs/{run_id}/heartbeat` | Bearer | 单条 `run.heartbeat` 记录 | `200 {"ok":true,"hints":{…}}` | 记录级（幂等无害） |
| A6 | `POST` | `/runs/{run_id}/finish` | Bearer | 单条 `run.finish` 记录 | `200 {"ok":true,"run_id":"…","status":"finished"}` | 同名 run 重复 finish ⇒ 末次覆盖，`server` 记 `finish_count` |
| A7 | `POST` | `/runs/{run_id}/blobs?name=&kind=` | Bearer | 原始字节（`Content-Type: text/plain\|application/x-yaml\|application/gzip`），≤64 MiB | `201 {"blob_id":"b-01J…","sha256":"…","size_bytes":8213}` | `sha256` 相同 ⇒ 复用既有 blob（`duplicate=true`） |
| A8 | `POST` | `/nodes/{node_id}/progress` | Bearer | 归档作业进度（节点侧执行器用，§7.3）| `200 {"ok":true,"cancel_requested":false}` | 作业内幂等（取最新） |

**A3 请求示例（硬件批）**

```http
POST /api/v1/runs/01J8ZQ7K3M9WQ2V0/batches HTTP/1.1
Authorization: Bearer <node_token>
Content-Type: application/json
Content-Encoding: gzip
X-TL-Schema: 1.0
X-TL-Node: cp0
X-TL-Session: s-20261008T003101+0800-7f3a
X-TL-Replay: 0
```
```json
{
  "schema_version": "1.0",
  "batch_id": "5c9f2a1e-8d3b-4a7e-9f10-2b6c4d8e0a11",
  "session_id": "s-20261008T003101+0800-7f3a",
  "client": { "name": "trainlive", "version": "0.1.0", "python": "3.11.15", "pid": 40213,
              "hostname": "cp0-train-01", "node_id": "cp0", "role": "sidecar", "local_rank": null },
  "sent_at": "2026-10-08T00:54:00.100+08:00", "sent_at_unix_ms": 1791388440100, "mono_ns": 12900123456,
  "clock": { "offset_ms": 12.5, "rtt_ms": 3.2, "synced_at_unix_ms": 1791388380000, "skew_warn": false },
  "stream": "hw", "seq_lo": 412, "seq_hi": 413, "is_replay": false,
  "records": [
    { "type": "hw.sample", "record_id": "d4e5…", "seq": 412, "ts": "2026-10-08T00:52:30.000+08:00",
      "ts_unix_ms": 1791388350000, "mono_ns": 12789123456,
      "stream": "hw", "node_id": "cp0", "sample_seq": 412, "interval_s": 15.0,
      "sample_duration_ms": 842, "partial": false,
      "cards": [ { "card_id": 0, "npu_id": 0, "chip_id": 0, "health": "OK", "bus_id": "0000:81:00.0",
                   "util_pct": 93, "aicore_pct": 88, "aivector_pct": 12, "hbm_bw_pct": 61,
                   "ctrlcpu_pct": 7, "hbm_used_mb": 28750.0, "hbm_total_mb": 32768.0,
                   "hbm_used_pct": 87.74, "temp_celsius": 63.0, "power_watts": 392.4, "freq_mhz": null } ],
      "host": { "cpu_util_pct": 41.2, "mem_used_mb": 183500.0, "mem_total_mb": 524288.0,
                "load1": 34.7, "net_rx_bytes_per_s": 104857600, "net_tx_bytes_per_s": 94371840,
                "local_disk_free_bytes": 2199023255552, "buffer_dir_free_bytes": 536870912 } }
  ]
}
```

**A3 响应示例（含部分拒绝）**

```json
{
  "ok": true, "duplicate": false,
  "applied": { "hw.sample": 1 },
  "rejected": [ { "index": 1, "reason": "missing_field: ts_unix_ms" } ],
  "server_ts_unix_ms": 1791388440130,
  "acked_seq_hi": 413,
  "hints": { "hw_interval_s": 15, "max_batch_records": 1000, "max_batch_bytes": 1048576,
             "retry_after_ms": null, "schema_version": "1.0" }
}
```

### 6.3 查询端点（UI → 服务端，只读）

| # | 方法 | 路径 | 查询参数 | 响应要点 |
|---|---|---|---|---|
| Q1 | `GET` | `/runs` | `project`(可重复)、`status`、`node_id`、`tag`(`k:v`)、`q`(全文)、`started_after`、`started_before`、`sort`、`order`、`limit`、`cursor` | `{"runs":[…],"next_cursor":…,"total_estimate":N}`；每个 run 项含列表页所需列（§5.2 P0）|
| Q2 | `GET` | `/runs/{run_id}` | — | run 全字段 + `counters`(含 `expected_missing` 各流) + `progress` + `eta_s` + `latest_hw`(聚合) + `asset_summary` + `dataset_refs` + `config.sha256` |
| Q3 | `GET` | `/runs/{run_id}/metrics` | `stream`(默认 `train`；`train,val` 逗号分隔可多流)、`metrics`(csv，默认全部)、`from_step`、`to_step`、`max_points`(默认 2000)、`decimation`(`minmax`\|`lttb`\|`none`)、`smooth`(`none`\|`ema:0.9`)、`format`(`json`\|`csv`) | `{"run_id":…,"streams":{"train":[{"metric":"train/loss","unit":"","points":[[step,value,ts_ms],…]}],"val":[…]}},"decimation":{"mode":"minmax","bucket":10,"returned":2000,"total":20000}}`；`format=csv` ⇒ `text/csv` |
| Q4 | `GET` | `/runs/{run_id}/events` | `kind`(可重复)、`severity`、`from_ts`、`to_ts`、`limit`、`cursor` | `{"events":[{event_id,kind,severity,step,ts,ts_unix_ms,message,payload}]}` |
| Q5 | `GET` | `/runs/{run_id}/hw` | `node_id`、`cards`(csv，`0,1,…` 或 `all`)、`metrics`(csv，如 `util_pct,hbm_used_pct,temp_celsius,power_watts`)、`from_ts`、`to_ts`、`bucket_s`(`raw`\|`60`\|`900`)、`max_points`(默认 2000)、`aggregate`(`true` 返回 avg/max/sum 三条聚合线) | `{"run_id":…,"nodes":{"cp0":{"interval_s":15,"series":[{"card":0,"metric":"util_pct","points":[[ts_ms,value],…]}],"aggregate":[{"metric":"avg/util_pct",…}]}},"gaps":[{"from_ts":…,"to_ts":…,"missing_samples":12}]}` |
| Q6 | `GET` | `/runs/{run_id}/hw/latest` | — | 每节点最新一次采样的**逐卡**数据 + `age_s`（距采样时刻）|
| Q7 | `GET` | `/runs/{run_id}/system` | `node_id`(可重复)、`history`(bool) | 最新 `sys.snapshot`；`history=true` 时附全部快照（用于"驱动被换过"的追溯）|
| Q8 | `GET` | `/runs/{run_id}/config` | `format`(`json`\|`raw`) | `json`：`key_params` + `sha256` + `blob_id`；`raw`：YAML 原文（`text/plain`，供只读查看器）|
| Q9 | `GET` | `/runs/{run_id}/incremental` | `since_seq`(服务端序列)、`max_points`、`include`(默认 `metrics,events,hw,counters`) | `{"next_seq":…,"server_ts_unix_ms":…,"run":{status,last_step,total_steps,counters},"metrics":[…]（增量点）,"events":[…],"hw_latest":{…},"assets":[…]}` |
| Q10 | `GET` | `/runs/{run_id}/assets` | `kind`、`include_archived`(默认 true) | 资产列表（含 `archive` 状态与目标路径）|
| Q11 | `GET` | `/projects` | — | 项目列表 + 每项目 run 数/最近活动时间 |
| Q12 | `GET` | `/nodes` | — | 节点清单（含 `last_seen_ms`、`online`、`driver/cann`、`npu` 型号×数量、`disk`）|
| Q13 | `GET` | `/nodes/hw/latest` | `node_id`(可重复) | 所有节点最新采样（P2 首页用）|
| Q14 | `GET` | `/nodes/{node_id}/hw` | 同 Q5（去掉 `node_id`） | 单节点时序 |
| Q15 | `GET` | `/stats` | `window`(`1h`\|`24h`\|`7d`) | 上报吞吐（批/min、记录/s、字节/s）、重复批占比、4xx/5xx 计数、`buffer` 丢弃事件数、DB 大小、`/share` 用量 |

**Q3 响应示例**

```json
{
  "run_id": "01J8ZQ7K3M9WQ2V0",
  "streams": {
    "train": [
      { "metric": "train/loss", "unit": "", "points": [[1,1.141715,1791387061400],[2,0.965545,1791387106500],[3,0.584178,1791387151700]] },
      { "metric": "train/grad_norm", "unit": "", "points": [[1,2.31,1791387061400],[2,1.87,1791387106500],[3,1.42,1791387151700]] }
    ],
    "val": [ { "metric": "val/loss", "unit": "", "points": [[30,0.0248,1791396700000]] } ]
  },
  "decimation": { "mode": "minmax", "bucket": 1, "returned": 6, "total": 6 }
}
```

### 6.4 归档 / 模型 / 数据集端点

| # | 方法 | 路径 | 鉴权 | 请求 | 响应 |
|---|---|---|---|---|---|
| M1 | `POST` | `/archive/jobs` | UI | `{"asset_id":"2a3b…","target_root":"/share/users/liangzhu/trainlive-archive/artifacts","method":"auto","verify":"manifest","delete_source":false,"bwlimit_kbps":null}` | `201 {"job_id":"aj-01J…","state":"queued","target_path":"/share/users/liangzhu/trainlive-archive/artifacts/qwen3.6-35b-verify/qwen36-35b-verify-20261008/0010-checkpoint.dcp","precheck":{"target_free_bytes":1539000000000,"needed_bytes":140445001728,"ok":true}}` |
| M2 | `GET` | `/archive/jobs` | UI/节点 | `state`、`asset_id`、`limit`、`cursor`；节点侧加 `node_id=cp0&lease=true&lease_s=300` | 列表；`lease=true` 时**原子领取**一个 `queued` 作业并返回 `lease_token`（节点侧执行器用）|
| M3 | `GET` | `/archive/jobs/{job_id}` | UI/节点 | — | 作业全字段 + 进度（`bytes_done/bytes_total/rate_bps/eta_s`）+ `log_tail` |
| M4 | `POST` | `/archive/jobs/{job_id}/cancel` | UI | — | `200 {"state":"canceled"}`；节点侧下次 `progress` 会拿到 `cancel_requested=true` |
| M5 | `POST` | `/archive/jobs/{job_id}/retry` | UI | `{"force_verify":false}` | `200`；已存在且 size 一致的文件**跳过**（幂等续传）|
| M6 | `PUT` | `/archive/jobs/{job_id}/files?relpath=&offset=` | 节点 | 分块裸字节，`Content-Range: bytes 0-268435455/140445001728`；或 `Expect: 100-continue` | `200 {"received":268435456,"next_offset":268435456}`；服务端写 `<target>/.trainlive-tmp/<relpath>.part` 后 `os.rename` 定稿 |
| M7 | `POST` | `/archive/jobs/{job_id}/progress` | 节点 | `{"bytes_done":…,"files_done":…,"rate_bps":…,"current_file":"…","log_tail":["…"]}` | `200 {"cancel_requested":false}` |
| M8 | `POST` | `/archive/jobs/{job_id}/complete` | 节点 | `{"ok":true,"manifest_sha256_dst":"…","delete_source_done":false,"error":null}` | `200`；服务端**独立复核** dst 清单后才把 `archive.state=archived` |
| M9 | `GET` | `/assets` | UI | `kind`、`project`、`model_family`、`archive_state`、`limit`、`cursor` | 资产列表（跨 run，供 P3）|
| M10 | `GET` | `/models` | UI | `family`、`project` | 按模型族聚合：族 → run → 里程碑资产；含归档占用合计 |
| M11 | `POST` | `/datasets` | UI/节点 | 单条 `dataset.register` 记录 | `201 {"dataset_id":…,"created":true}`；冲突 ⇒ `200 {"created":false}` |
| M12 | `GET` | `/datasets` | UI | `role`、`q`、`tag`、`limit`、`cursor` | 列表 + 每条的 `run_refs`（哪些 run 用过）|
| M13 | `GET` | `/datasets/{dataset_id}` | UI | — | 全字段（含 `schema.fields`、`meta`）|
| M14 | `GET` | `/datasets/{dataset_id}/files` | UI | `limit`、`cursor` | 文件清单（相对路径/大小/mtime）**若文件系统可达**；不可达 ⇒ `available:false` + 原因 |
| M15 | `GET` | `/files/preview` | UI | `path`（必须在白名单根内）、`offset`、`limit`（默认 256 KiB / 2000 行）、`kind`(`auto`\|`json`\|`yaml`\|`text`) | `{"kind":"yaml","language":"yaml","text":"…","truncated":true,"total_bytes":…,"lines_returned":2000}`；**服务端只做路径校验与读取，不做高亮**（高亮在前端，避免服务端引入解析库与 XSS 面）|
| M16 | `GET` | `/files/list` | UI | `path`（目录，白名单内）、`limit` | `{"entries":[{"name":…,"type":"file\|dir","size_bytes":…,"mtime_ms":…}]}` |

**M1 前置校验（服务端必须做，客户端不可信）**
1. `asset_id` 存在，且 `location.storage` 与 `target_root` 的 storage 类型可判定；
2. `target_root` 必须在**服务端白名单**（配置项 `archive.allowed_roots`，默认 `["/share/users/liangzhu/trainlive-archive/artifacts"]`）内，`os.path.realpath` 后前缀匹配，**拒绝 `..`/符号链接逃逸**；
3. 磁盘预检：`target_free_bytes - needed_bytes > 20% × target_total`（§8.6 阈值），否则 `409 insufficient_space` 并在响应里给出建议；
4. 同一 `asset_id` 已有 `queued/running` 作业 ⇒ 返回既有 `job_id`（幂等）。

**M15 的路径白名单**：`files.preview_roots` 默认 `["/home/finetune_qwen3_6_35B/MindSpeed-MM", "/share/users/liangzhu"]`；白名单外一律 `403 path_not_allowed`。查看器只读，不提供任何写端点。

### 6.5 运维端点

| # | 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|---|
| O1 | `GET` | `/healthz` | 免鉴权 | `200 {"ok":true,"db":"ok","version":"0.1.0","uptime_s":…}`（nginx 健康检查用；沿用 MLflow 的 `/health` 免认证模式）|
| O2 | `GET` | `/api/v1/capabilities` | UI | `{"schema_version":"1.0","features":["hw.sample","archive.nfs-local","archive.push-upload","files.preview","incremental"],"limits":{"max_batch_records":1000,"max_batch_bytes":1048576,"max_blob_bytes":67108864,"max_points":5000},"server_ts_unix_ms":…}` |
| O3 | `POST` | `/api/v1/nodes` | 管理员（一次性脚本，非 UI） | `{"node_id":"cp0","hostname":"…","tags":{}}` ⇒ `201 {"node_id":"cp0","token":"<仅此一次返回>"}`；库中只存 `token_sha256` |
| O4 | `POST` | `/api/v1/nodes/{node_id}/rotate-token` | 管理员 | 同上；旧 token 立即失效（`auth_cache_ttl` 设为 0，避免像 MLflow 那样有 60 s 延迟）|
| O5 | `GET` | `/api/v1/retention/policy` | UI | 返回 §8.4 的生效策略（只读展示，P5 页用）|
| O6 | `POST` | `/api/v1/admin/retention/run` | 管理员 | 手工触发一次降采样/清理（默认由容器内定时任务执行）|

### 6.6 错误码表

| code | HTTP | 触发 | 客户端动作 |
|---|---|---|---|
| `invalid_json` | 400 | 体不是合法 JSON | 进 `dead/`，不重试 |
| `invalid_schema` | 400 | 缺必填/类型错/单位后缀缺失 | 进 `dead/`，不重试；同时发 `client.parser_miss(error)` |
| `unauthorized` | 401 | token 缺失/错误/被吊销 | 退避重试（可能只是短期抖动）；连续 20 次后进 `dead/` 并只在本地告警（**不影响训练**）|
| `forbidden_node` | 403 | token 与 `node_id` 不匹配 | 同 401 处理；这类是配置错误，需人工 |
| `path_not_allowed` | 403 | 预览/归档路径越界 | UI 提示，不重试 |
| `not_found` | 404 | run/asset/job 不存在 | 不重试 |
| `conflict_client_run_id` | 409 | 同 `client_run_id` 但 project 不同 | 不重试，提示人工 |
| `insufficient_space` | 409 | 归档预检磁盘不足 | 不重试，UI 提示换目标或清理 |
| `payload_too_large` | 413 | 批 > 1 MiB 或 blob > 64 MiB | 客户端**自动切批重发**（不算失败）|
| `unsupported_schema_version` | 422 | 主版本不符 | 进 `dead/`，打告警（需升级客户端）|
| `rate_limited` | 429 | 超限（回放风暴） | 按 `Retry-After` 退避；降低回放速率 |
| `db_unavailable` | 503 | 数据库不可用（重启/迁移） | 退避重试，最长 60 s 一次；数据留在缓冲 |
| `internal_error` | 500 | 未预期异常 | 退避重试（带 `request_id` 便于查日志）|

### 6.7 API 与 schema 的对应关系（实现检查表）

| schema 记录 | 上报端点 | 落库表 | 查询端点 |
|---|---|---|---|
| `run.register` | A2 | `runs` | Q1/Q2/Q9/Q11 |
| `run.heartbeat` | A5 | `runs.counters/last_heartbeat_ms` | Q1/Q2/Q9/Q15 |
| `run.finish` | A6 | `runs.status/finished_at_ms` | Q1/Q2 |
| `metrics` | A3 | `metric_points` | Q3/Q9 |
| `event` | A3 | `events` | Q4/Q9 |
| `hw.sample` | A3 | `hw_samples`(+`hw_rollups`) | Q5/Q6/Q13/Q14 |
| `sys.snapshot` | A3 | `sys_snapshots` | Q7 |
| `asset.register` | A3 | `assets` | Q10/M9/M10 |
| `dataset.register` | A3、M11 | `datasets` | M12/M13/M14 |
| `config.yaml`/`script.sh` 全文 | A7 | `blobs` + `assets` | Q8/M15 |

---

## 7. 关键业务流程

### 7.1 训练启动 → 注册 → 实时上报

```
启动脚本                          sidecar 进程                       cpu75 trainlive-api
   │                                  │                                    │
   │ 1. 起 sidecar（后台，独立进程）   │                                    │
   ├─────────────────────────────────►│                                    │
   │                                  │ 2. 读配置/token/CA，selftest         │
   │                                  │ 3. POST /time ×3 → offset           │
   │                                  ├───────────────────────────────────►│
   │                                  │ 4. 采集 sys.snapshot（后台线程）      │
   │                                  │ 5. POST /runs (run.register)        │
   │                                  ├───────────────────────────────────►│ 建 run
   │                                  │ 6. 启动 3 个 daemon 线程：           │
   │                                  │    tail 日志 / hw 采样 / sender      │
   │ 7. torchrun 训练开始（源码不动）   │                                    │
   ├─────────────────────────────────►│ 8. 解析 iteration 行 → queue        │
   │                                  │ 9. 每 15 s npu-smi → queue          │
   │                                  │ 10. 批聚合 → gzip → POST batches    │
   │                                  ├───────────────────────────────────►│ 落库+幂等
   │                                  │ 11. 每 30 s heartbeat（含 counters） │
   │ 12. 训练结束，脚本等 sidecar 收尾  │ 13. run.finish + register 最终资产   │
   │                                  ├───────────────────────────────────►│
```

**离线冷启动的细节**：若步骤 3/5 失败（网络未就绪），sidecar **不退出**，而是：
- 生成 `client_run_id`（本地，写入 `state/session.json`）；
- 按 §3.4 把批写 `pending/`，`POST /runs/by-client-id/{client_run_id}/batches`（A4）作为统一入口（run 不存在时服务端自动建 provisional run）；
- 服务端一旦可写，回放的 `run.register` 会把 provisional run "补全"（`provisional=false` + 完整 launcher/config/nodes）。

这样设计的原因：训练不能因为"平台还没起来"而丢数据或等待——这是 C2（不阻塞训练）在**冷启动**路径上的体现。

### 7.2 checkpoint 落盘 → 资产登记

| 阶段 | 触发 | 动作 |
|---|---|---|
| 1. 保存开始 | 日志匹配 `Saving checkpoint at iteration N` 或目录 `save_path/iter_XXXXXXX` 出现 | 发 `checkpoint.saving` 事件（可关） |
| 2. 保存完成 | 日志匹配 `Saved checkpoint to …/iter_0000010` **且** 目录存在 | 后台线程遍历目录：`file_count`/`total_bytes`/`largest_file_bytes`/`manifest_sha256`（阈值：>10 万文件只报 count+size 并 `partial`）|
| 3. 登记 | 上一步完成 | A3 发 `asset.register`（`kind=checkpoint.dcp`）+ `event(checkpoint.saved, payload=同)` |
| 4. 展示 | UI | P1「资产」tab 出现条目：绝对路径、130.8 GB、137 文件、创建时间、归档状态 `none` |
| 5. 里程碑标记 | 策略或人工 | `keep=true` / `tags.milestone=true`（例如 step==train_iters 或 val/loss 最优）|

**为什么清单哈希而不是内容哈希**：`manifest_sha256 = sha256(排序后的 "relpath\tsize\n" 文本)`。实测一次 checkpoint 131 GB，全量内容哈希在 200 MB/s 下需 11 分钟且会污染页缓存、干扰训练 IO；清单哈希毫秒级完成，且足以发现"文件缺失/大小异常"。**内容级校验作为归档作业的可选项**（§7.3），默认不开启。

### 7.3 一键存档（三种模式 + 状态机 + 幂等续传）

**模式决策树（服务端在 M1 时判定，`method=auto` 时按此顺序）**

```
asset.location.storage == "nfs:/share" 且 target_root 同一 storage
      └─ 是 → 模式① nfs-local：节点侧（或服务端）在 NFS 内 rsync/cp
             优点：不跨机、不占 cpu75 入口带宽；缺点：需要 CP0 挂载 /share
      └─ 否 → cpu75 → CP0 ssh 可达（免密）?
              └─ 是 → 模式③ rsync-ssh：archive worker 容器内
                      rsync -a --partial --bwlimit=… -e "ssh -i /run/secrets/cp0_ssh"
                      cp0:<src>/ <target>/
                      优点：不依赖 CP0 侧改动；缺点：cpu75 需持有 CP0 凭据
              └─ 否 → 模式② push-upload：节点侧 trainlive archive 领取作业，
                      按文件分块 PUT（M6），断点续传
                      优点：零 ssh 凭据、可断点；缺点：131 GB 走 HTTPS，必须限速
```

`[待回填]`：CP0 是否挂载 `/share`（task-1 第 5 项）、cpu75→CP0 ssh 是否免密 —— 这两条决定默认模式。**三种模式的服务端侧代码路径必须都实现**，因为节点/存储拓扑会变（新节点、换存储）。

**作业状态机**

```
queued ──lease──► leased ──agent start──► running ──copy ok──► verifying ──ok──► done
   │                 │                       │                    │
   │                 └─lease 过期(默认300s)────┘                    └─不一致──► failed
   └─cancel──────────────────────────────────► canceled             （可 retry，幂等续传）
```

| 字段 | 语义 |
|---|---|
| `lease_owner` / `lease_expires_ms` | 执行者标识与租约；**至少一次**语义：租约过期后作业重新可领，续传靠"已传文件 size 一致则跳过" |
| `attempts` | 领取次数；>5 次 ⇒ 自动置 `failed` 并要求人工介入（避免无限重试打满带宽）|
| `verify_mode=manifest` | 目标侧重算清单哈希，与 `manifest_sha256_src` 比对（默认）|
| `verify_mode=sha256` | 逐文件内容哈希（131 GB ≈ 11 min @200 MB/s），仅"重要存档"使用 |
| `delete_source` | 只有 `state=done` **且** 校验通过后才执行；执行前再次确认 `target` 可读（`os.path.exists(target/manifest)`）；执行后源目录重命名为 `iter_XXXXXXX.deleted.<ts>` **保留 24 h** 再真删 |
| `bwlimit_kbps` | 默认 `null`（不限）；建议训练期间设 `200000`（200 MB/s 上限）以免抢 NFS 与训练 IO |

**断点续传（模式②/③统一）**
1. 生成源清单（相对路径 + size），与作业一起持久化；
2. 目标侧逐文件比对：存在且 size 相同 ⇒ 跳过（进度累加）；否则从头传该文件（文件级断点，不做块级，简化实现且 2 GB 单文件重传代价可接受）；
3. 每传完 1 个文件 `POST progress`（M7），服务端据此算 `rate_bps/eta_s`；
4. 全部完成后 `POST complete`（M8）；服务端**独立复核**目标清单（不信客户端），一致才 `done`。

**服务器侧复核为什么必要**：客户端可能因为进程被杀而"以为传完了"；服务端复核是唯一的真相来源，也是"存档"这个词对用户承诺的兑现。

### 7.4 数据集登记与只读查看器

| 步骤 | 动作 |
|---|---|
| 1. 登记 | 节点侧 `python3 -m trainlive dataset register --name … --role train --path …`；或训练启动时由配置里的 `data.dataset_param.basic_parameters` 自动登记（train/val 各一条） |
| 2. 扫描（受限） | 只读前 `scan_lines`（默认 100）行推 `schema.fields`；`json`/`jsonl` 用 `json.loads` 逐行；`parquet`/`arrow` **不解析**（无依赖），只登记路径与大小并标 `schema=null` |
| 3. 哈希 | 单文件 ⇒ 流式 sha256（大文件限速读，避免影响训练 IO）；目录 ⇒ 清单哈希 |
| 4. 上传预览 | 若文件 < 512 KB 且为文本 ⇒ 作为 blob 上传（`kind=dataset.preview`），UI 无需回源 |
| 5. 查看 | UI 走 M15 从服务器读（白名单路径需 cpu75 能访问该路径；否则只展示 blob 预览或元信息），前端高亮、只读 |
| 6. 关联 | run 详情「数据」tab 通过 `datasets.meta`/`path` 与 `config.key_params.dataset` 匹配展示 |

**为什么"不解析 parquet/arrow"**：解析需要 `pyarrow`（重依赖、有 ABI 风险）。v1 以"展示与归档"为目标，元数据以声明式为主；真正的数据内容分析属于后续需求。

### 7.5 节点失联与恢复

| 场景 | 检测 | 行为 |
|---|---|---|
| 网络闪断 ≤ 1 min | POST 失败 | 进缓冲；UI 曲线出现 ≤1 个缺口；恢复后回放（`is_replay=true`），缺口自动补齐 |
| 断网 1 h | 缓冲积压 | 每 30 s heartbeat 时 `buffer_backlog_bytes` 会（在恢复后）显示历史积压；回放限速 8 MB/s |
| 平台侧重启/维护 | 503/连接拒绝 | 客户端退避最长 60 s；训练侧零感知 |
| sidecar 进程被杀 | 训练脚本 `kill -0` 检测（每 30 s） | 启动脚本可选择自动重启 sidecar（`TRAINLIVE_RESTART=1`，最多 3 次）；重启后从 `state/session.json` 续写 seq 与 pending 缓冲 |
| 训练机断电/容器重建 | 无心跳 | 服务端 3×heartbeat（90 s）后置 `stale`，不置 `failed`（无法区分"挂了"和"网断了"）；恢复后自动回到 `running` |
| 训练进程崩溃 | sidecar 检测日志终止 + 退出码 | 发 `run.failed` + `error_excerpt`；已上报数据完整保留 |

---

## 8. 容量估算与保留策略

### 8.1 假设（含来源）

| 参数 | 取值 | 来源 |
|---|---|---|
| 卡数/节点 | 8 | 实测（910B4 ×8） |
| 单卡 HBM | 32768 MB | 实测（`hbm_used_mb/total` 报文，峰值 74.77% ≈ 24500 MB） |
| 单 step 耗时 | 45 s（验证跑）/ 20 s（乐观长训） | 实测 30 iter ≈ 25 min（含加载与保存）→ 45 s/iter |
| DCP checkpoint | **130.8 GB / 137 文件**，保存 ≈ 151 s | 实测 `summary/checkpoint_total_gb=130.8`、`file_count=137`、tlog 时间差 |
| `/share` 可用 | 1.4 TB（≈1433 GB） | AGENTS.md §2.3 |
| 根盘可用 | ≈107 GB | AGENTS.md §6-2 |
| hw 采样间隔 | 15 s（默认）/ 5 s（激进）/ 1 s（上限） | `mlflow_trace.py` 注释经验：`npu-smi` 有开销，不建议 <5 s |
| 指标 key 数 | 6（loss/lr/grad_norm/iter_time/consumed/gbs）+ val/loss | 用户诉求 1(d)(e) |

### 8.2 单条记录体积算术 `[推算]`

**A. `metric_points` 一行（narrow 表）**

```
堆元组头 23 B + run_id(26) + stream(5) + step(4) + metric(16) + value(8) + seq(8) + ts_ms(8) + 对齐 ≈ 100 B
主键 btree ≈ 40 B        （run_id,stream,step,metric）
查询索引 btree ≈ 60 B     （run_id,stream,metric,step）
────────────────────────────────────────────────
≈ 200 B / 点（按 200 B 预算，含索引与膨胀余量）
```

**B. `hw_samples` 一行（wide 表，cards 为 JSONB）**

```
单卡 JSON 文本:
  {"card_id":0,"npu_id":0,"chip_id":0,"health":"OK","bus_id":"0000:81:00.0",
   "util_pct":93,"aicore_pct":88,"aivector_pct":12,"hbm_bw_pct":61,"ctrlcpu_pct":7,
   "hbm_used_mb":28750.0,"hbm_total_mb":32768.0,"hbm_used_pct":87.74,
   "temp_celsius":63.0,"power_watts":392.4,"freq_mhz":null}
  ≈ key 220 B + 数值 110 B ≈ 330 B
8 卡 ≈ 2.6 KiB 文本  →  JSONB 二进制比文本大 ~5%（≈2.7 KiB）
超 2 KB 触发 TOAST；pglz 对高重复 key 压缩比 ≈ 5×  → 行内/行外净 ≈ 0.55 KiB
host JSON ≈ 150 B（同样压缩后 ≈ 120 B）
行头/主键/索引 ≈ 130 B
────────────────────────────────────────────────
典型 ≈ 0.8 KiB / 样本；最坏（压缩失效）≈ 2.9 KiB / 样本
```

→ 后续一律用 **0.8 KiB/样本（典型）** 与 **2.9 KiB/样本（最坏）** 两个数。**全部容量数字按 1 KiB=1024 B、1 MiB=1024 KiB 计算。**

**C. 事件 ≈ 400 B/条**（含 JSONB payload 与索引）。

**D. 上传字节（gzip 后）**：`hw.sample` 批（8 条 ≈ 21 KiB 原文）→ 约 2.4 KiB（压缩比 ≈ 8.7×）；即 **≈0.3 KiB/样本**。`metrics` 批 20 条（5.2 KiB）→ ≈0.6 KiB，即 **≈30 B/点**。

### 8.3 三档场景总量 `[推算]`

| 场景 | A 验证跑 | B 正式长训 | C 满配多机 |
|---|---|---|---|
| step 数 | 30 | 5,000 | 20,000 |
| step 耗时 | 45 s | 45 s | 20 s |
| 总时长 | 25 min | **225,000 s = 62.5 h** | **400,000 s = 111.1 h** |
| 节点 × 卡 | 1 × 8 | 1 × 8 | 3 × 8 |
| hw 间隔 | 15 s | 15 s | 15 s |
| `metric_points` 行数 | 30 × 6 = 180 | 5,000 × 6 = 30,000 | 20,000 × 6 = 120,000 |
| 指标存储（200 B/点） | 36,000 B = **35.2 KiB** | 6,000,000 B = **5.72 MiB** | 24,000,000 B = **22.9 MiB** |
| hw 采样数/节点 | 1,500/15 = 100 | 225,000/15 = 15,000 | 400,000/15 = 26,667 |
| hw 存储（典型 0.8 KiB/样本） | 100 × 0.8 = **80 KiB** | 15,000 × 0.8 = 12,000 KiB = **11.7 MiB** | 26,667 × 0.8 × 3 = 64,000 KiB = **62.5 MiB** |
| hw 存储（最坏 2.9 KiB/样本） | 290 KiB | 43,500 KiB = **42.5 MiB** | 232,000 KiB = **226.6 MiB** |
| 事件（400 B/条） | 20 条 = 7.8 KiB | 500 存档 + 7,500 心跳（心跳只更新一行）= 0.19 MiB | 2,000 条 = **0.76 MiB** |
| **合计（典型）** | 35.2+80+7.8 ≈ **123 KiB** | 5.72+11.7+0.19 ≈ **17.6 MiB（≈18 MB）** | 22.9+62.5+0.76 ≈ **86.2 MiB（≈0.09 GB）** |
| 合计（含索引膨胀 ×1.5） | ≈0.18 MiB | ≈26.4 MiB | ≈129 MiB |

**结论 1**：遥测存储量小到可以忽略（满配长训 ≈0.09 GiB/run，含索引 ≈0.13 GiB）。**容量规划的重心必须放在 checkpoint（§8.6），而不是指标与采样。**

**结论 2（写入速率）**：场景 C 下 `hw` 3 rows/15 s = 0.2 rows/s，`metrics` 6 rows/20 s = 0.3 rows/s ⇒ **≈0.5 rows/s，≈43,000 行/天**。若把 hw 间隔压到 1 s 或节点数扩到 10：`3.0 + 0.3 = 3.3 rows/s`。**单实例 PostgreSQL 有余量 3 个数量级**；SQLite 也能承受（写串行化在 3 rows/s 下不是瓶颈），但 SQLite 只有单写者，且并发读会被写锁影响。**✅ task-2 结论一致：PG 16.1（本地镜像已有 `repo.swanlab.cn/self-hosted/postgres:16.1`）数据目录放根盘 docker 命名卷，不放 `/share`。**

**结论 3（节点侧磁盘缓冲）**：缓冲存 gzip 后 JSON，≈**0.3 KiB/样本**；15 s 间隔 ⇒ **1.69 MiB/天**；1 s 间隔 ⇒ **25.3 MiB/天**。**512 MiB 配额足够缓存 300 天（15 s）或 20 天（1 s）的断网数据**——除非真的"断网且训练不停跑一个月"，否则配额不会触发丢数。

**结论 4（每日公式，便于扩容时重算）**

```
每节点每日存储 = (86400 / T_hw) × 0.8 KiB        [hw 典型]
每节点每日上传 = (86400 / T_hw) × 0.3 KiB        [gzip 后]
每 run 每日指标 = (86400 / t_step) × 6 × 200 B
  T_hw = 15 s → 4.5 MiB/天·节点（存储）/ 1.69 MiB/天·节点（上传）
  T_hw = 5 s  → 13.5 MiB/天·节点 / 5.06 MiB/天·节点
  T_hw = 1 s  → 67.5 MiB/天·节点 / 25.3 MiB/天·节点
  t_step = 45 s → 2.2 MiB/天·run（指标）；t_step = 20 s → 4.94 MiB/天·run
```

**结论 5（与 task-2 的独立估算交叉验证）**：task-2 §二项 8 用**窄表**口径（每卡一行、120 B/行、5 s 间隔）估算为 `8 行/样本 ÷ 5 s = 1.6 行/s ≈ 138k 行/天 ≈ 16.6 MB/天 ≈ 6 GB/年`；本文档用**宽表**口径（一次采样一行 JSONB、0.8 KiB/样本、15 s）估算为 `4.5 MiB/天·节点`（@5 s 则为 13.5 MiB/天）。两者在"每天十几 MB、每年几 GB"这一量级上**一致**，差异只来自表结构与采样间隔假设 → **两条独立路径互相印证，DB 落根盘成立**。

### 8.4 降采样、滚动聚合与保留策略

**阶梯式保留（推荐默认）**

| 层 | 分辨率 | 保留 | 表 | 每节点稳态占用 `[推算，1 MiB=1024 KiB]` |
|---|---|---|---|---|
| L0 原始 | 15 s（配置间隔） | **30 天** | `hw_samples` | 5,760 样本/天 × 0.8 KiB = 4.5 MiB/天 × 30 = **135 MiB** |
| L1 | 1 分钟 min/max/avg | **90 天** | `hw_rollups(bucket_s=60)` | 1,440 行/天 × 0.55 KiB = 0.77 MiB/天 × 90 = **69.6 MiB** |
| L2 | 15 分钟 | **永久** | `hw_rollups(bucket_s=900)` | 96 行/天 × 0.55 KiB = 52.8 KiB/天 = **18.8 MiB/年** |
| 指标 | 原始 step 粒度 | **永久** | `metric_points` | 1,920 step/天 × 6 × 200 B = 2.2 MiB/天 → **0.79 GiB/年**（@45 s/step） |
| 事件 | 原始 | **永久** | `events` | 500 条/run × 400 B ≈ 0.19 MiB/run，可忽略 |
| 系统快照 | 变化时 | **永久**（每 run 每节点 ≤ 几十份） | `sys_snapshots` | 可忽略 |
| 资产元数据 | 原始 | **永久** | `assets` | 可忽略 |

**每节点稳态总量 ≈ 135 + 70 + 19 ≈ 0.22 GiB；3 节点 ≈ 0.66 GiB；加上一年 20 个满配 run 的指标（20 × 22.9 MiB ≈ 0.45 GiB）≈ 1.1 GiB，含索引膨胀 ×1.5 ≈ 1.7 GiB/年。** 根盘 107 GB 完全承受。

**L1/L2 聚合字段（`hub_rollups.agg` 结构，字段级）**

```json
{
  "n_samples": 4,
  "card":      [0, 1, 2, 3, 4, 5, 6, 7],
  "util_avg":  [91.2, 90.4, 92.1, 89.8, 91.5, 90.9, 88.7, 92.4],
  "util_p95":  [97, 96, 98, 95, 97, 96, 94, 98],
  "util_max":  [99, 98, 99, 97, 98, 98, 96, 99],
  "aicore_avg":[86.5, 85.1, 87.2, 84.3, 86.9, 85.7, 83.8, 87.6],
  "hbm_used_max_pct": [87.74, 87.55, 88.01, 87.20, 87.68, 87.44, 86.95, 88.12],
  "hbm_used_avg_mb":  [28750.0, 28690.0, 28840.0, 28580.0, 28730.0, 28660.0, 28490.0, 28880.0],
  "temp_max":  [63, 62, 64, 61, 63, 62, 61, 64],
  "temp_avg":  [61.4, 60.9, 62.1, 60.2, 61.6, 61.0, 60.1, 62.4],
  "power_avg": [392.4, 388.1, 396.8, 385.2, 393.1, 389.6, 384.0, 397.2],
  "power_max": [402.1, 399.0, 406.3, 394.7, 403.0, 400.2, 393.1, 407.5]
}
```

**为什么必须保留 `*_max` 与 `p95` 而不只是 avg**：硬件问题的信号是**尖峰**（温度瞬时 90 °C、HBM 瞬时 99%、功耗墙）。只留 avg 会让"过温降频"完全消失。这也是 §5.4 图表用 min/max 分桶的同一原则。

**聚合任务**：由 **sidecar cron 容器** `trainlive-cron` 执行（`python -m trainlive.server.retention`，纯 SQL；同时承担 `pg_dump → /share/.../trainlive-archive/backup/`）——cpu75 上 liangzhu **无宿主机 crontab 权限**（实测被拒），`swanlab-logrotate` 用容器内 cron 已是既有先例（task-2 §二项 7）。核心 SQL：
```sql
-- L0 → L1（幂等：按 bucket 主键 ON CONFLICT DO UPDATE）
INSERT INTO hw_rollups (run_id,node_id,bucket_s,bucket_start_ms,n_samples,agg)
SELECT run_id, node_id, 60,
       (ts_ms/60000)*60000, count(*), <聚合 jsonb>
FROM hw_samples
WHERE ts_ms >= $1 AND ts_ms < $2
GROUP BY run_id,node_id,(ts_ms/60000)
ON CONFLICT (run_id,node_id,bucket_s,bucket_start_ms) DO UPDATE SET n_samples=EXCLUDED.n_samples, agg=EXCLUDED.agg;
-- L1 已覆盖后才删 L0
DELETE FROM hw_samples WHERE ts_ms < now_ms() - 30*86400000;
```
调度：每小时跑一次，处理"上一个完整小时"（避免删到还在被聚合的区间）；`DELETE` 分批（每批 10 万行）以免长事务。

**指标永不降采样**的理由：`metric_points` 一年也就 0.79 GiB（§8.4 阶梯表），且 loss 曲线的每个 step 都可能有诊断价值（nan、突刺）。**降采样只对硬件通道做**。

### 8.5 落盘位置决策

| 数据 | 位置 | 容量预算 | 理由 |
|---|---|---|---|
| PostgreSQL 数据 | docker 命名卷（根盘 `/var/lib/docker`） | ≤ 5 GB（告警线） | ✅ task-2 已核实：`/share` 是 `nfs4 vers=4.2 **hard**` 挂载、经 bond1 单路径 → 抖动即让写库进程进入不可中断 D 状态并拖垮 UI；且 NFS 上 SQLite/PG 锁语义不可靠。参照量级：`mlflow-prod_postgres-data` 跑一年仅 **104.8 MB**（task-2 §二项 8），本文档估算的 1.7 GiB/年同量级，根盘 106 GB 足够 |
| `blobs`（配置/脚本/日志/manifest/预览） | docker 卷（根盘） | 10 GB 配额，LRU 清理（保留 config/manifest，优先删 `log.train`） | 小文本、读取频繁；不宜放 NFS。**同时受"根盘仅剩 106 GB、docker 已占 162.7 GB 镜像 + 89 GB build cache"约束（task-2 §二项 3）→ 平台镜像与数据都必须小** |
| 归档的 checkpoint/模型 | **`/share/users/liangzhu/trainlive-archive/`** ✅ task-2 已实测可写（touch 3 ms / mkdir 2 ms / 8 MiB 20 ms，容器 root 可写即未做 root squash）；建议子目录 `artifacts/`、`backup/`、`logs/`、`exports/` | 见 §8.6（唯一的大户） | 1.4 TB NFS；与 MLflow artifacts 同盘需统一配额管理。**该目录当前不存在，部署时创建**（task-2 §一-9） |
| 节点侧缓冲 | CP0 本地盘 `/var/lib/trainlive/buffer` | 512 MiB | 本地盘才可靠（flock/fsync/NFS 语义）；且不能与 NFS 的 `hard` 语义扯上关系 |
| 前端静态资源 | nginx 镜像内 | — | 无状态，随镜像发布 |
| 定时任务（备份/降采样/清理） | **sidecar cron 容器**（`trainlive-cron`，照抄 cpu75 上 `swanlab-logrotate` 用容器内 cron 的先例） | — | task-2 §二项 7：liangzhu **无宿主机 crontab 权限**（明确拒绝）、`/etc/systemd/system` 不可写、`sudo` 需密码 → 唯一可行的自动化位置是容器内 cron |

**与 MLflow 共享 `/share` 的提醒**：`mlflow-prod` 的 artifacts 也在 `/share/users/liangzhu/mlflow-data/artifacts`。两者相加可能触发 NFS 容量上限。**建议执行层面的统一约定**：`trainlive-archive` 目录单独配额（`/share` 剩余 20% 作为硬底线），并在 P3 页面同时展示"MLflow artifacts 占用"（通过 `du` 定时采样，只读）以便一眼看清全盘。

### 8.6 真正的主角：checkpoint 与归档容量 `[推算，基于实测 130.8 GiB/个]`

```
单个 DCP checkpoint = 130.8 GiB = 133,939 MiB = 140,445,001,728 B（实测：130.8 / 137 文件）
/share 可用 = 1.4 TiB = 1,433 GiB
可放个数（不留余量） = 1,433 / 130.8 = 10.95 → 10 个
留 20% 安全余量 = 1,146 GiB → 8 个

长训（5,000 step, save_interval=10）产生的 checkpoint 数 = 500
所需空间 = 500 × 130.8 GiB = 65,400 GiB = 63.9 TiB ≫ 1.4 TiB（差 45 倍）

→ 结论：不可能"全量归档"，必须选择性归档。
   保留 best + final + ≤2 个里程碑 = 4 × 130.8 GiB = 523 GiB（占 1.4 TiB 的 37%）
   剩余 ≈ 910 GiB 可留给 MLflow artifacts 与后续 run。

优化项（按收益排序）：
   ① DCP → HF bf16 导出：35B × 2 B = 70 GiB，比 DCP 130.8 GiB 省 46%
      4 个 → 280 GiB（省 243 GiB）
   ② 归档时保持 `no_save_optim: true`（当前配置已是，勿关）
   ③ 传输时间：133,939 MiB @ 100 MiB/s = 1,339 s ≈ 22 min
                           @ 10 MiB/s  = 13,394 s = 3.7 h（限速场景，必须显示 ETA 与可取消）
   ④ 遥测 : 单个 checkpoint = 17.6 MiB : 133,939 MiB ≈ 1 : 7,600
      —— 再次说明：**容量告警必须盯着归档与 MLflow artifacts，不是数据库。**
```

**归档命名规范（保证可读 + 可回滚）**

```
/share/users/liangzhu/trainlive-archive/          # ✅ task-2 已实测父目录可写、容器 root 可写
├── artifacts/<project>/<run_name>/<step>-<asset_kind>/    # ← 归档落点（本文档用）
│      ├── iter_0000010/…        # 原样目录（asset 本体）
│      ├── .trainlive-manifest.tsv   # 相对路径\tsize
│      ├── .trainlive-meta.json      # asset_id/run_id/manifest_sha256/归档时间/来源路径
│      └── .trainlive-tmp/           # 传输中（完成后删除）
├── backup/                      # pg_dump（由 trainlive-cron 执行）
├── logs/                        # 服务与归档作业日志
└── exports/                     # 预留：DCP→HF 转换产物
```

### 8.7 告警阈值

| 指标 | 警告 | 阻断 |
|---|---|---|
| `/share` 使用率 | > 70% | > 85%：拒绝 >50 GB 的归档作业；> 92%：拒绝全部归档 |
| 根盘使用率 | > 80% | > 90%：停止接收新 blob（仍接收指标） |
| 数据库大小 | > 5 GB | > 20 GB：强制跑一次 retention |
| 节点缓冲占用 | > 80% 配额（发 `client.buffer_dropped` 前兆） | > 100%：按优先级丢弃 |
| 上报失败率（5 min 窗口） | > 10% | > 50%：UI 顶部全局横幅"数据接收异常" |
| 重复批占比 | > 5%（可能客户端重试风暴） | > 30%：排查客户端版本 |
| 丢点率（`expected_missing / expected_total`） | > 0.1% | > 1%：P1 页面红色角标 + 事件 |

---

## 9. 风险清单与缓解（14 条）

| # | 风险 | 触发条件 | 影响 | 缓解措施 | 检测/告警 |
|---|---|---|---|---|---|
| R1 | **上报拖慢/阻塞训练** | 网络抖动 + 同步调用 + 大目录哈希 | 训练 step 时间被拉长，甚至卡死 | 结构隔离：训练线程只 `put_nowait`（§4.5-1/2）；磁盘/网络全在 daemon 线程；`npu-smi` 20 s 超时；清单哈希后台化 + 条目上限；`fail_open` 契约 | sidecar 记录"主线程最慢调用耗时"；主线程 >50 ms 计数上报为 `client.parser_miss(warn)` 类事件 |
| R2 | **节点缓冲写满丢数据** | 长时间断网 + 继续训练 | 指标/硬件曲线出现缺口 | 512 MB 配额 + 优先级丢弃 + P0 永不丢（§3.5）；丢弃必留 `client.buffer_dropped` 事件；UI 显示缺口语义（断线不插值）| `buffer_backlog_bytes` 进 heartbeat；配额 80%/100% 两级告警 |
| R3 | **时钟漂移造成曲线错位** | CP0 与 cpu75 时钟不同步（AGENTS.md §6-7 已列风险）| 事件/指标与硬件曲线错位，误判因果 | `/time` 三次取样 + EWMA 校正（§2.11）；`mono_ns` 提供进程内单调排序；偏差 >5 s 发 `client.clock_skew`；UI 角标。**cpu75 侧已确认正常**（chrony Stratum 3、偏差 -0.000197 s，task-2 §附录）；**CP0 侧待 task-1 核实** | 每次 heartbeat 记录 offset；UI 展示 `clock_offset_ms` 时间线 |
| R4 | **8 rank 重复上报 / flock 失效** | `import` 模式下 8 个 rank 同时采样；缓冲/锁放在 NFS | NPU 指标 8 倍冗余、seq 冲突、写放大 | hw leader 用**本地盘** `flock`；`rank_gate` 默认只允许 global rank0 报指标；服务端复合唯一键兜底 | `ingest_batches` 按 session 统计重复率；同 node 同秒多 session ⇒ 告警 |
| R5 | **`npu-smi` 开销与失败** | 8 卡 × `-t usages` 子进程；设备忙/权限不足返回空 | 采样缺失或训练机 CPU 被占 | 默认 15 s（实测经验 <5 s 不建议，§8.1）；一次采样只在**一个**后台线程串行执行；失败 ⇒ `partial=true` 而不是造 0；连续 5 次失败 ⇒ 自动把间隔翻倍（退避） | `npu_sample_fail_total`、`sample_duration_ms` 分布；UI 展示采样耗时 |
| R6 | **自签证书处理不当 ⇒ 长时间挂起** | Python 不读系统信任库；重试退避掩盖 SSL 错 | 上报静默全丢，且误判为"网络不通"（CP0 已实测） | 显式 `cafile=`（§3.8）；不引入 requests；`--insecure` 双重确认 + 留痕；`selftest` 启动自检 | `http_fail_total` 与 `last_ok_unix_ms` 进 heartbeat；连续失败 >5 min 告警 |
| R7 | **断网恢复后的回放风暴** | 断网数小时后一次性回放 | 打满内网、拖慢服务端、影响训练自身指标上报 | 回放限速 8 MB/s + 并发 ≤8 + `is_replay` 标记；服务端可对回放批降优先级/限流（429）| `replayed_batches`、`replay_duration_s` 事件；Q15 吞吐图 |
| R8 | **schema 演进破坏兼容** | 客户端/服务端版本错配（离线部署，升级不同步） | 新客户端被拒或字段静默丢失 | 主版本严格、次版本只增（§2.12）；服务端忽略未知字段；`unsupported_schema_version` 明确报错；`GET /capabilities` 协商 | `rejected[]` 计数 + `ingest_batches.error` 统计 |
| R9 | **日志格式变化导致指标静默丢失** | MindSpeed-MM 升级/换脚本，iteration 行改版 | 曲线空、用户以为训练没跑 | 疑似行未命中 ⇒ `client.parser_miss` 事件带原文样本；UI 显示"解析失败 N 行"；提供 `--from-start` 事后补录；`import` 手动打点作为逃生通道 | `parse_miss_total`；曲线断点与事件时间线联动 |
| R10 | **131 GB 归档中断/校验失败** | 大文件传输超时、NFS 抖动、进程被杀 | 归档不完整却显示成功（最坏情况：误删源） | 文件级断点续传 + 服务端独立复核目标清单（§7.3）；`delete_source` 仅在 `done` 后、且源目录先改名保留 24 h；作业 lease 至少一次语义 | 作业进度与 `rate_bps/eta_s`；`verifying` 阶段比对清单哈希 |
| R11 | **磁盘/NFS 容量耗尽** | checkpoint 只增不减（AGENTS.md §2.3 已警示） | 训练写 checkpoint 失败（真伤训练）、服务不可用 | 归档前预检（`needed` vs `free`，留 20%）；85%/92% 两级阻断；`keep=false` 资产按策略清理；P3 页面显示"遥测:归档"对比，引导用户关注正确的量级（§8.6）| `du` 定时采样（`/share`、根盘、`trainlive-archive`、MLflow artifacts）；阈值告警 |
| R12 | **安全：token 泄漏 / 路径穿越 / 越权读取** | token 进命令行或日志；`files/preview` 传 `../../etc/shadow`；归档目标写任意路径 | 数据泄露或被写坏 | token 只从 0600 文件读、不进 argv；环境变量白名单 + 正则脱敏（§2.2）；预览/归档路径 `realpath` + 白名单前缀（§6.4）；UI 全部只读；nginx basic auth + 内网绑定 | nginx access log 中 4xx 突增；`403 path_not_allowed` 计数 |
| R13 | **UI 长连接耗尽 worker** | 若 v1 误用 SSE 且观众 >worker 数 | 整个 UI 卡住 | v1 用增量轮询（§5.3）；SSE 仅在换 `gthread` worker + 连接上限（默认 50）后启用；`/healthz` 与静态资源独立 location 不受影响 | 监控活跃连接数与 `/healthz` 延迟 |
| R14 | **多节点 node_id 冲突/漂移** | 容器重建后 hostname 变化；两台机同名 | 历史数据被错误合并，逐卡曲线串台 | 部署时把 `node_id` 写进配置文件（§4.7）；服务端 `nodes` 表由管理员签发 token 时才创建 `node_id`，未登记的 `node_id` 直接 403；`sys.snapshot` 保留真实 hostname/容器 ID 供对账 | `forbidden_node` 计数；同一 `node_id` 出现不同 hostname ⇒ 告警 |

---

## 10. 待回填项（task-2 已回填 4 项，其余待 task-1）

### 10.1 ✅ 已由 task-2 回填（来源：[cpu75-infra.md](cpu75-infra.md)）

| # | 结论 | 已落到本文档 |
|---|---|---|
| B1 | **端口 15001 空闲可用**（`BIND_OK`）；绑定只能写 `172.16.12.75:15001:443`，**不能绑 `10.26.15.53`**（那是校园侧 1:1 NAT，不在本机）；cpu75 自己访问 `10.26.15.53` 不通（无 hairpin），自检必须用 `172.16.12.75` | §3.2、§6.1 |
| B2 | 归档根目录 **`/share/users/liangzhu/trainlive-archive/`**（需部署时创建；touch 3 ms / mkdir 2 ms / 8 MiB 20 ms，容器 root 可写），子目录 `artifacts/`+`backup/`+`logs/`+`exports/` | §6.4 M1、§7.3、§8.5、§8.6 |
| B3 | 镜像可构建：`python:3.12-slim` 等基础镜像本地已有、容器内 pip 可用、docker.io 直连不可达但 mirror 可用；采用 **wheelhouse 离线可复现构建**；根盘紧张 ⇒ 镜像必须小 | §5.5 |
| B11 | **DB（PostgreSQL 16.1）落根盘 docker 命名卷，不放 `/share`**（`/share` 为 `nfs4 hard` 挂载、经 bond1 单路径，抖动即 D 状态）；参照 mlflow PG 一年仅 104.8 MB | §8.3、§8.5 |
| 附 | 定时任务只能用**容器内 cron**（liangzhu 无宿主机 crontab 权限）；容器命名避开 `npu-collector`/`hpc-stats`，统一 `trainlive-` 前缀；cpu75 时钟已同步 | §8.4、§8.5、§3.2、§2.11/R3 |

### 10.2 ⏳ 仍待 task-1（CP0 侧）回填

| # | 待定项 | 影响的字段/决策 | 回填位置 | 当前默认值（可直接开工） |
|---|---|---|---|---|
| B4 | **CP0 是否挂载 `/share`** | 归档模式默认值：`nfs-local` vs `rsync-ssh` vs `push-upload` | §7.3 决策树 | `method=auto`，运行时按 `mounts[]` 探测；探测不到则用 `push-upload` |
| B5 | cpu75 → CP0 ssh 是否免密 | 是否实现模式③ `rsync-ssh` | §7.3 | 视为不可用，先只实现①与② |
| B6 | `npu-smi` 一次全量采集耗时（8 卡） | `hw_interval_s` 下界 | §3.3、§8.1 | **15 s**（<5 s 不建议，沿用 `mlflow_trace.py` 经验）|
| B7 | `npu-smi info -t board` / `health` / `power` 的实际字段名 | `sys.snapshot` 与 `hw.sample` 的字段映射细节 | §2.5、§2.6 | 沿用 `mlflow_trace.py` 已验证的解析（行 A/行 B 配对 + `-t usages` 6 字段）|
| B8 | MindSpeed-MM 日志的更多真实样例（val/结束时行） | `VAL_RE`、`run.failed` 关键词表 | §4.6 | 沿用已验证的 3 条正则 + 疑似行兜底 |
| B9 | CP0 `python3` 版本、本地盘余量 | 缓冲区落盘位置与配额 | §3.4、§8.5 | py3.11.15（已知）、缓冲 512 MiB 在 `/var/lib/trainlive/buffer` |
| B10 | CP0 与 cpu75 的时钟差量级 | `clock.skew_warn` 阈值 | §2.11 | 阈值 5 s，先按 cpu75 侧正常（-0.2 ms）预期 |

**在 B4–B10 回填之前，实现可以照本文档开工**：所有待定项都有明确默认值（端口 15001 已确认、归档模式由运行时探测、间隔 15 s），回填只需改配置与少量分支，**不动 schema 与 API 形状**。

---

## 附录 A：Schema v1 JSON Schema（draft-07，可直接用于服务端校验）

```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "$id": "https://trainlive.internal/schema/v1/envelope.json",
  "title": "trainlive envelope v1",
  "type": "object",
  "required": ["schema_version", "batch_id", "session_id", "client", "sent_at", "sent_at_unix_ms", "stream", "seq_lo", "seq_hi", "records"],
  "additionalProperties": true,
  "properties": {
    "schema_version": { "type": "string", "pattern": "^1\\.[0-9]+$" },
    "batch_id": { "type": "string", "format": "uuid" },
    "session_id": { "type": "string", "minLength": 8, "maxLength": 64 },
    "client": {
      "type": "object",
      "required": ["name", "version", "node_id", "role"],
      "properties": {
        "name": { "const": "trainlive" },
        "version": { "type": "string" },
        "python": { "type": "string" },
        "pid": { "type": "integer" },
        "hostname": { "type": "string" },
        "node_id": { "type": "string", "pattern": "^[a-z0-9][a-z0-9-]{0,31}$" },
        "role": { "enum": ["rank0", "rankN", "sidecar"] },
        "local_rank": { "type": ["integer", "null"] }
      }
    },
    "sent_at": { "type": "string", "format": "date-time" },
    "sent_at_unix_ms": { "type": "integer", "minimum": 1600000000000 },
    "mono_ns": { "type": "integer", "minimum": 0 },
    "clock": {
      "type": "object",
      "required": ["offset_ms", "rtt_ms"],
      "properties": {
        "offset_ms": { "type": "number", "minimum": -600000, "maximum": 600000 },
        "rtt_ms": { "type": "number", "minimum": 0 },
        "synced_at_unix_ms": { "type": "integer" },
        "skew_warn": { "type": "boolean" }
      }
    },
    "stream": { "enum": ["run", "train", "val", "hw", "sys", "asset", "dataset", "events"] },
    "seq_lo": { "type": "integer", "minimum": 1 },
    "seq_hi": { "type": "integer", "minimum": 1 },
    "is_replay": { "type": "boolean" },
    "records": { "type": "array", "minItems": 1, "maxItems": 1000,
      "items": { "oneOf": [
        { "$ref": "#/definitions/run_register" },
        { "$ref": "#/definitions/run_heartbeat" },
        { "$ref": "#/definitions/run_finish" },
        { "$ref": "#/definitions/metrics" },
        { "$ref": "#/definitions/event" },
        { "$ref": "#/definitions/hw_sample" },
        { "$ref": "#/definitions/sys_snapshot" },
        { "$ref": "#/definitions/asset_register" },
        { "$ref": "#/definitions/dataset_register" }
      ] } }
  },
  "definitions": {
    "record_base": {
      "type": "object",
      "required": ["type", "record_id", "seq", "ts", "ts_unix_ms", "mono_ns"],
      "properties": {
        "type": { "type": "string" },
        "record_id": { "type": "string", "format": "uuid" },
        "seq": { "type": "integer", "minimum": 1 },
        "ts": { "type": "string", "format": "date-time" },
        "ts_unix_ms": { "type": "integer", "minimum": 1600000000000 },
        "mono_ns": { "type": "integer", "minimum": 0 },
        "extra": { "type": "object" }
      }
    },
    "run_register": {
      "allOf": [ { "$ref": "#/definitions/record_base" },
        { "type": "object",
          "required": ["client_run_id", "run_name", "project", "status", "nodes"],
          "properties": {
            "type": { "const": "run.register" },
            "client_run_id": { "type": "string", "minLength": 4, "maxLength": 128 },
            "run_name": { "type": "string", "minLength": 1, "maxLength": 200 },
            "project": { "type": "string", "minLength": 1, "maxLength": 100 },
            "status": { "enum": ["running"] },
            "started_at": { "type": "string", "format": "date-time" },
            "started_at_unix_ms": { "type": "integer" },
            "nodes": { "type": "array", "minItems": 1, "items": {
              "type": "object",
              "required": ["node_id", "role"],
              "properties": {
                "node_id": { "type": "string" },
                "role": { "enum": ["trainer", "evaluator", "preprocess"] },
                "hostname": { "type": "string" },
                "ip": { "type": "string" },
                "world_size": { "type": "integer", "minimum": 1 },
                "rank_offset": { "type": "integer", "minimum": 0 }
              } } },
            "launcher": { "type": "object" },
            "framework": { "type": "object" },
            "config": { "type": "object" },
            "expected": { "type": "object" },
            "tags": { "type": "object", "additionalProperties": { "type": "string" } }
          } } ]
    },
    "run_heartbeat": {
      "allOf": [ { "$ref": "#/definitions/record_base" },
        { "type": "object", "required": ["status", "counters"],
          "properties": {
            "type": { "const": "run.heartbeat" },
            "status": { "enum": ["running", "finishing"] },
            "last_step": { "type": ["integer", "null"] },
            "total_steps": { "type": ["integer", "null"] },
            "progress": { "type": "object" },
            "counters": { "type": "object" },
            "client_state": { "type": "object" }
          } } ]
    },
    "run_finish": {
      "allOf": [ { "$ref": "#/definitions/record_base" },
        { "type": "object", "required": ["status", "finished_at_unix_ms"],
          "properties": {
            "type": { "const": "run.finish" },
            "status": { "enum": ["finished", "failed", "aborted"] },
            "exit_code": { "type": ["integer", "null"] },
            "finished_at": { "type": "string", "format": "date-time" },
            "finished_at_unix_ms": { "type": "integer" },
            "duration_s": { "type": "number", "minimum": 0 },
            "final": { "type": "object" },
            "summary": { "type": "object" },
            "counters": { "type": "object" }
          } } ]
    },
    "metrics": {
      "allOf": [ { "$ref": "#/definitions/record_base" },
        { "type": "object", "required": ["stream", "step", "values"],
          "properties": {
            "type": { "const": "metrics" },
            "stream": { "enum": ["train", "val", "aux"] },
            "step": { "type": "integer", "minimum": 0 },
            "values": { "type": "object", "minProperties": 1,
              "additionalProperties": { "type": "number" } }
          } } ]
    },
    "event": {
      "allOf": [ { "$ref": "#/definitions/record_base" },
        { "type": "object", "required": ["event_id", "kind", "severity"],
          "properties": {
            "type": { "const": "event" },
            "event_id": { "type": "string", "format": "uuid" },
            "kind": { "type": "string", "pattern": "^[a-z][a-z0-9_.]{2,63}$" },
            "severity": { "enum": ["info", "warn", "error"] },
            "step": { "type": ["integer", "null"] },
            "message": { "type": ["string", "null"], "maxLength": 2000 },
            "payload": { "type": "object" }
          } } ]
    },
    "hw_sample": {
      "allOf": [ { "$ref": "#/definitions/record_base" },
        { "type": "object", "required": ["node_id", "sample_seq", "interval_s", "cards"],
          "properties": {
            "type": { "const": "hw.sample" },
            "node_id": { "type": "string" },
            "sample_seq": { "type": "integer", "minimum": 1 },
            "interval_s": { "type": "number", "minimum": 0.5, "maximum": 3600 },
            "sample_duration_ms": { "type": "number", "minimum": 0 },
            "partial": { "type": "boolean" },
            "cards": { "type": "array", "minItems": 1, "maxItems": 64, "items": {
              "type": "object",
              "required": ["card_id", "util_pct", "hbm_used_mb", "hbm_total_mb", "temp_celsius", "power_watts"],
              "properties": {
                "card_id": { "type": "integer", "minimum": 0, "maximum": 63 },
                "npu_id": { "type": ["integer", "null"] },
                "chip_id": { "type": ["integer", "null"] },
                "health": { "type": ["string", "null"] },
                "bus_id": { "type": ["string", "null"] },
                "util_pct": { "type": ["number", "null"], "minimum": 0, "maximum": 100 },
                "aicore_pct": { "type": ["number", "null"], "minimum": 0, "maximum": 100 },
                "aivector_pct": { "type": ["number", "null"], "minimum": 0, "maximum": 100 },
                "hbm_bw_pct": { "type": ["number", "null"], "minimum": 0 },
                "ctrlcpu_pct": { "type": ["number", "null"], "minimum": 0 },
                "hbm_used_mb": { "type": ["number", "null"], "minimum": 0 },
                "hbm_total_mb": { "type": ["number", "null"], "minimum": 0 },
                "hbm_used_pct": { "type": ["number", "null"], "minimum": 0, "maximum": 100 },
                "temp_celsius": { "type": ["number", "null"], "minimum": -40, "maximum": 150 },
                "power_watts": { "type": ["number", "null"], "minimum": 0 },
                "freq_mhz": { "type": ["number", "null"] }
              } } },
            "host": { "type": "object" }
          } } ]
    },
    "sys_snapshot": {
      "allOf": [ { "$ref": "#/definitions/record_base" },
        { "type": "object", "required": ["node_id", "snapshot_id", "host", "accelerator"],
          "properties": {
            "type": { "const": "sys.snapshot" },
            "node_id": { "type": "string" },
            "snapshot_id": { "type": "string", "format": "uuid" },
            "host": { "type": "object", "required": ["hostname", "os", "arch"] },
            "accelerator": { "type": "object", "required": ["model", "count"] },
            "software": { "type": "object" },
            "nics": { "type": "array" },
            "mounts": { "type": "array" },
            "topology": { "type": "object" },
            "collection": { "type": "object" }
          } } ]
    },
    "asset_register": {
      "allOf": [ { "$ref": "#/definitions/record_base" },
        { "type": "object",
          "required": ["asset_id", "kind", "name", "path", "location", "size_bytes"],
          "properties": {
            "type": { "const": "asset.register" },
            "asset_id": { "type": "string", "format": "uuid" },
            "kind": { "enum": ["checkpoint.dcp", "checkpoint.hf", "checkpoint.ptr", "log.train",
                               "log.sidecar", "config.yaml", "script.sh", "manifest", "eval.report"] },
            "name": { "type": "string" },
            "step": { "type": ["integer", "null"] },
            "path": { "type": "string", "pattern": "^/" },
            "location": { "type": "object", "required": ["node_id", "storage"] },
            "size_bytes": { "type": "integer", "minimum": 0 },
            "file_count": { "type": ["integer", "null"] },
            "largest_file_bytes": { "type": ["integer", "null"] },
            "manifest_sha256": { "type": ["string", "null"] },
            "manifest_ref": { "type": ["string", "null"] },
            "format": { "type": ["string", "null"] },
            "keep": { "type": "boolean" },
            "model_ref": { "type": ["object", "null"] },
            "tags": { "type": "object" }
          } } ]
    },
    "dataset_register": {
      "allOf": [ { "$ref": "#/definitions/record_base" },
        { "type": "object",
          "required": ["dataset_id", "name", "role", "format", "path", "sha256", "previewable"],
          "properties": {
            "type": { "const": "dataset.register" },
            "dataset_id": { "type": "string", "format": "uuid" },
            "name": { "type": "string", "minLength": 1 },
            "role": { "enum": ["train", "val", "eval", "test", "other"] },
            "format": { "enum": ["json", "jsonl", "parquet", "arrow", "hf-dataset-dir", "image-dir", "mixed"] },
            "path": { "type": "string" },
            "location": { "type": "object" },
            "file_count": { "type": ["integer", "null"] },
            "size_bytes": { "type": ["integer", "null"] },
            "sha256": { "type": "string", "pattern": "^[0-9a-f]{64}$" },
            "num_samples": { "type": ["integer", "null"] },
            "num_tokens": { "type": ["integer", "null"] },
            "schema": { "type": ["object", "null"] },
            "meta": { "type": "object" },
            "tags": { "type": "array", "items": { "type": "string" } },
            "previewable": { "type": "boolean" }
          } } ]
    }
  }
}
```

**校验策略（服务端实现要点）**
1. 先按 `type` 分派到对应 definition（`oneOf` 全量校验代价高，实际实现用"按 type 取子 schema"）；
2. **未知字段不报错**（`additionalProperties: true`）——这是前向兼容的前提；
3. `null` 合法（表示"采不到"），但**必填键必须存在**（区分"缺字段"与"值为空"）；
4. 数值范围校验失败 ⇒ 进 `rejected[]`（部分失败），不整批回滚；
5. 结构/类型错误（如 `records` 不是数组）⇒ 整批 400。

---

## 附录 B：字段命名与单位速查

| 后缀 | 单位 | 示例 |
|---|---|---|
| `_s` / `_ms` / `_ns` | 秒 / 毫秒 / 纳秒 | `duration_s`、`ts_unix_ms`、`mono_ns` |
| `_bytes` | 字节（1024 进制换算在 UI） | `size_bytes`、`free_bytes` |
| `_mb` / `_gb` | MiB / GiB（**仅 UI 冗余字段**） | `hbm_used_mb`、`total_gb` |
| `_pct` | 百分比 0–100 | `util_pct`、`hbm_used_pct` |
| `_celsius` | 摄氏度 | `temp_celsius` |
| `_watts` | 瓦 | `power_watts` |
| `_mhz` | 兆赫 | `freq_mhz` |
| `_per_s` | 每秒速率 | `net_rx_bytes_per_s` |
| `_at` / `_at_unix_ms` | 时刻（字符串 / 整数） | `started_at` / `started_at_unix_ms` |
| `_seq` | 单调序号 | `sample_seq` |
| `_id` | 标识 | `run_id`、`asset_id`、`batch_id` |
| `_sha256` | 十六进制哈希 | `manifest_sha256` |

**指标键命名**：`<域>/<名>`，域 ∈ `train` `val` `eval` `aux`；名用 snake_case（`train/iteration_time_ms`）。硬件字段不使用斜杠域，而是**结构化**放在 `cards[]`/`host` 里（因为要保留"同一次采样"的原子性）。

---

## 附录 C：与 MLflow 的命名映射（可选 mlflow sink 用）

| trainlive | MLflow metric 名 | 备注 |
|---|---|---|
| `metrics[stream=train].values["train/loss"]` | `train/loss` | 同名 |
| `train/lr` | `train/learning_rate` | 更名 |
| `train/grad_norm` | `train/grad_norm` | 同名 |
| `train/iteration_time_ms` | `train/iteration_time_s` | 单位换算（÷1000，取 2 位） |
| `train/consumed_samples` | `train/consumed_samples` | 同名（float） |
| `train/global_batch_size` | `train/global_batch_size` | 同名（float） |
| `val/loss` | `val/loss` | 同名 |
| `hw.sample.cards[i].util_pct` | `npu/<i>/utilization_pct` | 逐卡展开（sink 时按 `step` 挂到当前 step）|
| `hw.sample.cards[i].hbm_used_mb` | `npu/<i>/hbm_used_mb` | 同上 |
| `hw.sample.cards[i].hbm_used_pct` | `npu/<i>/hbm_used_pct` | 同上 |
| `hw.sample.cards[i].aicore_pct` | `npu/<i>/aicore_usage_pct` | 同上 |
| `hw.sample.cards[i].temp_celsius` | `npu/<i>/temp_c` | 同上 |
| `hw.sample.cards[i].power_watts` | `npu/<i>/power_w` | 同上 |
| `event(checkpoint.saved).payload.total_bytes` | `checkpoint/total_gb` | ÷1024³ |
| `asset.register(path)` | MLflow artifact / tag | sink 时登记为 tag `asset.<kind>=<path>` |

**注意**：mlflow sink 需要 `mlflow` 客户端（会引入依赖与 protobuf 风险），**默认关闭**；只在明确接受的节点上开启（`sinks: ["trainlive","mlflow"]`）。

---

## 附录 D：验收自检清单（实现完成后逐条打勾）

| # | 检查项 | 通过标准 |
|---|---|---|
| 1 | 幂等 | 同一批 `batch_id` 重发 10 次 ⇒ `metric_points`/`hw_samples` 行数不变；`ingest_batches` 只有 1 行 |
| 2 | 不阻塞训练 | 服务端停机时仍跑完 100 step 的端到端训练，**单 step 耗时 p99 增幅 < 1%**（对比无客户端基线） |
| 3 | 离线缓冲 | 断网 10 分钟后恢复，缺口在 60 s 内补齐；`expected_missing=0` |
| 4 | 背压 | 人为把网络限到 10 KB/s，缓冲涨到 100% 后：P0 事件仍到达、`client.buffer_dropped` 事件可见、训练不受影响 |
| 5 | 8 rank 去重 | `import` 模式起 8 rank，`hw_samples` 每节点每周期只有 1 行；`client_sessions` 只有 1 个 hw session |
| 6 | 时钟 | 人为把节点时间拨快 30 s，曲线不出现错位（校正后时间对齐），且有 `client.clock_skew` 事件 |
| 7 | 部分拒绝 | 构造一条缺 `ts_unix_ms` 的记录，整批其余记录落库，`rejected` 返回下标 |
| 8 | 归档 | 一次真实/模拟 131 GB 归档：中断后续传、清单校验一致、`delete_source=false` 时源完整 |
| 9 | 容量 | 跑满 3 节点 × 26,667 采样后 DB 体积符合 §8.3 估算（±50%） |
| 10 | UI 实时 | `/runs/{id}/incremental` 平均响应 < 150 ms（含 gzip），10 个并发观众不拖慢 `/healthz` |
| 11 | 只读边界 | 全站无任何"启动/编辑训练"入口；数据集查看器无编辑/保存按钮 |
| 12 | 安全 | 预览接口对 `../../../etc/passwd` 返回 403；token 不出现在任何日志/UI/命令行 |

---

## 附录 E：术语表

| 术语 | 含义 |
|---|---|
| run | 一次训练执行（对应 MLflow 的 run） |
| project | run 的分组（对应 MLflow 的 experiment） |
| stream | 上报通道：`run`/`train`/`val`/`hw`/`sys`/`asset`/`dataset`/`events` |
| sample | 硬件通道一次全卡采样（一个 `hw.sample` 记录） |
| seq | 会话内每流的单调序号（客户端），与服务端 `record_seq`（全局）不同 |
| batch | 一次 HTTP POST 提交的信封与其记录集合，`batch_id` 是幂等键 |
| asset | 训练产物（checkpoint/日志/配置/脚本）的元数据条目 |
| archive job | 把 asset 从源存储搬迁到归档存储的作业 |
| gap / 丢点 | `seq` 缺口，表示有记录未到达服务端 |
| provision(al) run | 由 `by-client-id` 端点自动创建的临时 run，等待 `run.register` 补全 |
| L0/L1/L2 | 硬件通道的原始/1 分钟/15 分钟三层数据 |

---

*（本文档为设计草案，实施前请以 task-1/task-2 的实机核实结论回填 §10 的 11 项；schema 与 API 形状在回填后不需要变更。）*
