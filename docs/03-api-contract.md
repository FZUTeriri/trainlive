# 03 · 接口契约（**已冻结 v1.0**，2026-10-08）

> **效力**：本文件是实现的**唯一事实源**。任何跨模块改动必须先改本文件并经 Lead 批准。
> **状态**：`FROZEN`。冻结后只允许"追加"（新增可选字段/新增端点），不允许改名、改类型、改语义。
>
> **规范来源**：
> - 记录格式细节 → `docs/02-record-schema.md`（§2 记录类型、§2.9 DDL、附录 A JSON Schema）**normative**
> - 端点细节 → `docs/02-record-schema.md` §6（28 个 REST 端点）**normative**
> - 总体架构与部署 → `docs/01-architecture.md` **normative**
> - **冲突时以本文件的"§2 冻结修正"为准**（修正项来自实机核实，晚于 02 号文档）

---

## 1. 模块与所有权边界（写范围互斥）

| 目录/文件 | 所有者 | 说明 |
|---|---|---|
| `docs/**` | **Lead** | 契约与架构；`docs/05-acceptance.md` 由 verifier 独占 |
| `client/**` | `client-pkg` | 纯标准库客户端包 `trainlive` |
| `server/app/main.py`、`server/app/api/**`、`server/app/db/**`、`server/app/models/**`、`server/app/store.py`、`server/migrations/**` | `server-core` | API + DB + 数据访问 |
| `server/app/pages.py`、`web/**` | `web-ui` | 只读页面路由 + 模板 + 静态资源 |
| `archiver/**`、`tools/**` | `deploy-archiver` | 归档 worker + 节点侧 agent + CLI |
| `deploy/**` | `deploy-archiver`（P0 阶段由 Lead 交接） | compose / nginx / 证书 / cron |
| `tests/e2e/**`、`docs/05-acceptance.md` | `verifier` | 独立验证，**不写产品代码** |

**共享文件规则**：`server/app/main.py` 归 `server-core`；`web-ui` 需要注册路由时，
向 Lead 提"追加路由"请求，由 `server-core` 在 `main.py` 里 `include_router(pages.router)`（**一次性完成**，见 §4）。

---

## 2. 冻结修正（**优先于 docs/02**，全部来自实机核实）

| # | 修正 | 依据 |
|---|---|---|
| **F1 节点身份** | `node_id` **必须显式配置**（`--node cp0` / `NODE_ID` 环境变量）。自动探测顺序：`/sys/class/dmi/id/product_serial` → `/proc/sys/kernel/hostname`。**严禁**使用 `/etc/machine-id`（CP0 与 NPU1 上完全相同，会撞键）、Pod 名、Pod IP、bus-id。另上报 `boot_id` 作为"运行实例 ID"、`hostname` 与 `pod_ip` 作排障字段。服务端对"同一 `dmi_serial` 出现两个 `node_id`"或"同一 `node_id` 换了 `dmi_serial`"产生 `warning` 事件 | cp0-recon §2.3 |
| **F2 卡身份与卡数** | 设备数组**变长**（QWEN6 只有 4 张卡，CP0/NPU1 是 8 张）。**UI 与 schema 都不得硬编码 8**。卡的稳定主键是 **`(节点 dmi_serial, 卡 serial)`**；`bus_id` 与 `npu_id` 只作展示字段（三台机器 8 卡 bus-id 逐卡完全相同） | cp0-recon §2.1/§2.2 |
| **F3 硬件采样：三级通道**（**v1.1 修订**，实测推翻了初版假设） | `npu-smi` **必须 root**。实测：`npu-smi info -t usages` **不带 `-i` 直接报错**（`This command must input card id.`），`-i 0-7`/`-i all` 亦非法 → **一次调用拿不到全卡全字段**。但 **`npu-smi info watch -s ptaicmbnu -d 1` 单次可出全 8 卡 9 指标**（Pwr/Temp/AICore/AICpu/CtrlCpu/Memory%/MemBW%/NPUUtil/AICube）。耗时中位数：`npu-smi info` **1.14 s**（8 卡 6 指标）｜`-t usages -i N` **0.73 s**（1 卡 15 字段）｜逐卡 8 次 **6.24 s**｜`watch` 单样本 **2.40 s**（稳态 ~2.08 s）。**三级通道**：**T1** `npu-smi info` 默认 **5 s**（功耗/温度/HBM 用量/健康，主力曲线）；**T2** `watch -s ptaicmbnu -d 1` 默认 **10–15 s**（全卡真实利用率 + HBM 带宽）；**T3** 逐卡 `-t usages` 默认 **5–15 min**（AIVector / HBM BW / CtrlCPU 等长尾字段）；**T0** 静态快照每 run 一次（board + common + topo）。⚠️ **`watch` 是长驻滚动命令，必须"读满 9 行数据即 terminate"，绝不可常驻**（否则会留下僵尸进程）。`npu-smi info` 表格的 AICore 列**恒为 0**，不得直接采用。采集器启动时**自测耗时**并自适应（单次采集 < 间隔 10%）。`hw.sample` 必须带 `interval_s` 与 `partial` | cp0-recon §7.1 |
| **F4 归档默认走"节点侧推送"** | CP0 **未挂 `/share`**（其 `/home` 是另一套 NFS `172.16.8.100`）、容器内**无 rsync**、`/dev/shm` 仅 64 MB。故归档 **模式③（节点侧 agent 分块 HTTPS 上传）为主路径**；②（服务端 rsync 拉取）与①（节点内 NFS 拷贝）仅作可选优化。**禁止 `cp -r`** 搬 checkpoint | cp0-recon §3.5 |
| **F5 归档必须内容寻址 + 硬链接感知** | 单个 checkpoint = **33 GB / 137 文件 / 单文件 274 MB**，`.distcp` **硬链接数为 2**（跨 iter 复用 inode），真实长跑 809 iter 共 **295 GB**。归档存储必须按内容哈希去重，manifest 记录 `relpath → blob_sha256` 与硬链接关系；同一 inode 只传一次。**归档前必须 dry-run 报告"预计字节数 / 去重率"** | cp0-recon §3.4 |
| **F6 归档配额闸门** | 目标根 `/share/users/liangzhu/trainlive-archive/`（**需部署时创建**）。配额 **1.0 TB**；入队前预检 `target_free_bytes - needed_bytes > 20% × target_total`，不足则 `409 insufficient_space` 拒绝。`delete_source` **默认 false**，删除源目录需二次确认且要求输入 run 名 | 用户决策 D2 + cpu75-infra §二项1 |
| **F7 val loss 降级路径** | 当前日志**未发现 val loss 行**。`val/loss` 缺失时 UI 必须显示"未启用验证/无验证数据"，**不得画 0 或空线**。解析器保留已知格式 `validation after iteration <N> ... validation loss: <X>` 分支，另留可热更新的正则模块 | cp0-recon §3.3 |
| **F8 训练结束判定** | 成功训练**没有结束哨兵行**（失败才有 `FAILED`+`ERR99999`）。结束判定 = `达到 total_iters` + `checkpoint 落盘` + `日志静默`三条件组合；`run.finish` 必须由客户端在收尾阶段显式发送 | cp0-recon §3.3 |
| **F9 时钟** | CP0 容器 **TZ=UTC**，与 cpu75 差 ≤2 s。所有时间戳**必须**同时给带时区的 ISO 字符串与 `*_unix_ms`；UI 一律以 `ts_unix_ms` 排序/分桶，显示按浏览器本地时区 | cp0-recon §3.6 |
| **F10 入库落盘位置** | PostgreSQL 数据目录**必须在根盘 docker 命名卷**；**严禁**放在 `/share`（`nfs4` **hard** 挂载，抖动会让写库进程进入不可中断 D 状态）。重资产（归档/blob/备份）才放 `/share` | cpu75-infra §二项8 |
| **F11 解析器基线** | CP0 上运行的 `mlflow_trace.py` 是 **58207 B 新版**，工作区旧副本（21906 B）**已过期**；基线已取回至 `docs/recon/cp0-mlflow_trace.py`。客户端解析器必须以**该文件的正则与容错逻辑**为准 | 本次实测 |
| **F12 UI 访问控制** | nginx `auth_basic` 单只读账号（`deploy/secrets/htpasswd`，0600）。应用侧不再做用户鉴权，仅信任 nginx 注入的 `X-TL-User`。管理员动作（发 token / 归档 / 清理）要求 `X-TL-Admin-Token`。**豁免**：`/health`、`/healthz`、`/api/v1/time`、上报类端点（`POST /api/v1/runs*`，它们用 Bearer token）。**理由**：`10.26.15.53:15001` 经校园 1:1 NAT 全校可达 | 用户决策 D1 |
| **F13 checkpoint 归档完成判据**（**v1.1 新增，正确性关键**） | MindSpeed-MM 的 DCP 落盘顺序：分片写入 → **rank0 覆盖写 `<save_root>/latest_checkpointed_iteration.txt`** → 打印日志 `Saved checkpoint to <dir>`。**没有 `_SUCCESS` 之类标记文件**。因此归档作业**必须**用"**判据**"确认可搬：`latest_checkpointed_iteration.txt` 的值 **≥ N** 且 `iter_N/.metadata` 与 **128 个分片**齐全。**只看"目录存在"是错的**（会搬到写了一半的 checkpoint）。日志行的出现时刻**晚于** tracker 写入，可作即时事件但不可作为唯一判据 | cp0-recon §7.9 |
| **F14 val loss 的真实语义**（**v1.1 新增**） | val loss **存在**，被配置项 **`val_interval: 0`** 关闭（`val_dataset_param` 已配好，改成 >0 即启用，**无需改源码**）。真实格式为**独立一行、仅 Rank0**：`** validation after iteration N ** \| validation steps: S \| validation loss: 1.234567E-01 \|`（`%.6E`，**大写 E**）。触发条件 `val_interval>0 and val_dataloader and iteration % val_interval == 0`。**UI 对 `val_interval=0` 的 run 必须显示"未启用验证"**，而不是"无数据"或空曲线。**`run.register.config.key_params` 白名单必须至少包含**：`val_interval`、`train_iters`、`global_batch_size`、`lr`、`min_lr`、`lr_decay_style`、`weight_decay`、`seq_length`（UI 的"是否启用验证"与超参面板直接依赖这些键） | cp0-recon §7.2 |
| **F15 CP0 归档只能走 HTTPS**（**v1.1 新增**） | 实测 CP0 → cpu75 **ssh 免密不通**（publickey 无，两个账号均 Permission denied）→ 归档确认只能走**模式③ 节点侧 agent HTTPS 分块上传**（F4 的主路径判断被独立证实）。另：CP0 上 **4 个 pip 源全部不可达**（DNS 正常、出站阻断）→ 客户端**绝对零依赖**是硬要求，不是偏好 | cp0-recon §7.5/§7.6 |
| **F17 `asset.register.location` 形状**（**v1.4 新增**，真机 E2E 发现资产登记被整批拒收） | 服务端要求 `location` 是对象且**必须含 `node_id`（str）与 `storage`（str）**；`storage` **不是封闭枚举**（服务端只校验是字符串），但请使用**推荐词表**：`container-local-disk` / `host-disk` / `nfs` / `object-store`（本环境节点 `/home` 是 `172.16.8.100:/AI_space/...`，属 `nfs`）。NFS 细节放**专用字段**而不是塞进 `storage`：`server`（如 `172.16.8.100`）、`export`（如 `/AI_space/ai-storage/...`）、`mount_point`、`fstype`、`real_path`。**服务端必须忽略未知字段**（§2.0 前向兼容规则）——本次 `real_path` 被正确忽略，问题只在缺 `node_id` |
| **F16 iteration 行来源** | 实测 **30/30 条 iteration 行全部来自 Rank0** → 客户端**不需要**做多 rank 去重（`flock` 选主仍保留，用于"多个 sidecar 误启动"的兜底） | cp0-recon §7.3 |

---

## 3. 冻结的内部接口：`server/app/store.py`

`web-ui` 的页面路由**只允许**通过这组函数取数（由 `server-core` 实现并保证）。签名冻结，只允许追加。

```python
# server/app/store.py —— 页面路由唯一数据入口（同步函数即可，内部自行处理连接池）
def list_projects() -> list[dict]                       # [{project, run_count, last_activity_unix_ms}]
def list_runs(*, project=None, status=None, node_id=None, q=None,
              started_after_ms=None, started_before_ms=None,
              sort="started_at", order="desc", limit=50, cursor=None) -> dict
                                                        # {runs: [...], next_cursor, total_estimate}
def get_run(run_id: str) -> dict | None                 # 见 Q2 响应（含 counters/progress/latest_hw/asset_summary）
def get_run_metrics(run_id, *, streams=("train",), metrics=None,
                    from_step=None, to_step=None, max_points=2000,
                    decimation="minmax") -> dict        # 见 Q3 响应
def get_run_events(run_id, *, kinds=None, limit=200, cursor=None) -> dict
def get_run_hw_latest(run_id) -> dict | None            # 每节点最新逐卡采样 + age_s
def get_run_hw(run_id, *, node_id=None, cards=None, metrics=None,
               from_ts_ms=None, to_ts_ms=None, bucket_s="raw", max_points=2000) -> dict
def get_run_system(run_id, *, node_id=None, history=False) -> dict
def get_run_config_raw(run_id) -> str | None            # YAML 原文（只读查看器用）
def get_run_assets(run_id, *, kind=None, include_archived=True) -> list[dict]
def get_run_incremental(run_id, *, since_seq=0, max_points=2000,
                        include=("metrics","events","hw","counters")) -> dict   # 见 Q9
def list_nodes() -> list[dict]                          # 含 last_seen_ms/online/npu 型号×数量
def list_nodes_hw_latest(*, node_ids=None) -> dict
def list_assets(*, kind=None, project=None, archive_state=None, limit=50, cursor=None) -> dict
def list_datasets(*, role=None, q=None, tag=None, limit=50, cursor=None) -> dict
def get_dataset(dataset_id: str) -> dict | None
def list_archive_jobs(*, state=None, asset_id=None, limit=50, cursor=None) -> dict
def get_archive_job(job_id: str) -> dict | None
def get_stats(*, window="24h") -> dict
def create_archive_job(*, asset_id, target_root=None, method="auto",
                       verify="manifest", delete_source=False, bwlimit_kbps=None,
                       actor="ui") -> dict               # 含 precheck；幂等（同 asset 已有 queued/running ⇒ 返回既有）
```

**约定**：所有返回 `dict` 的键名与 §5 端点响应一致；时间字段同时含 ISO 与 `*_unix_ms`；
分页一律 `(limit, cursor)`，游标不透明（建议 base64 的 `(started_at_unix_ms, run_id)`）。

---

## 4. 页面路由 → 模板 → 上下文（`web-ui` 所有）

`server-core` 在 `main.py` 中一次性注册：
```python
from app import pages
app.include_router(pages.router)
```
`pages.py`（`web-ui` 所有）自行定义下列路由，模板目录固定为仓库根 `web/templates/`。

| 路由 | 模板 | 上下文（顶层键） |
|---|---|---|
| `GET /` | `pages/overview.html` | `projects`, `active_runs`, `recent_runs`, `nodes`, `archive_usage`, `stats` |
| `GET /runs` | `pages/runs.html` | `runs`, `next_cursor`, `filters`, `projects` |
| `GET /runs/{run_id}` | `pages/run_detail.html` | `run`, `metrics`, `events`, `hw_latest`, `system`, `config_raw`, `assets` |
| `GET /models` | `pages/models.html` | `assets`, `archive_jobs`, `archive_usage`, `filters` |
| `GET /datasets` | `pages/datasets.html` | `datasets`, `next_cursor`, `filters` |
| `GET /datasets/{dataset_id}` | `pages/dataset_detail.html` | `dataset`, `files`, `files_available`, `meta_preview` |

> ⚠️ **变更（2026-10-16）**：`GET /hardware`、`GET /hardware/{node_id}` 与 `pages/hardware.html`
> **已从本应用删除**。trainlive 顶栏「硬件」页改由 nginx `location /hardware/` **反向代理**到
> 宿主机原生的 NPU 监控看板（`http://172.16.12.75:8095`，见 `deploy/config/nginx.conf`），
> URL 与 Basic Auth 均不变（`/hardware` 301 → `/hardware/`）。卡矩阵模板
> `fragments/hw_matrix.html` 与片段路由 `GET /fragments/hw-matrix` **保留**
> （`run_detail` 内嵌使用），节点级硬件数据仍走 `GET /api/v1/nodes/hw/latest`。

**HTMX 片段**（供轮询局部刷新，全部 `web/templates/fragments/`）：
`run_cards.html`、`run_metrics.html`（返回 JSON 由前端 ECharts 渲染）、`hw_matrix.html`、
`event_list.html`、`asset_table.html`、`archive_job_row.html`。

**实时刷新**：`run_detail` 页面用 HTMX 每 **2 s** 轮询
`GET /api/v1/runs/{run_id}/incremental?since_seq=N`（契约见 §5-Q9），只更新变化部分。
**不用 SSE**（4 worker 下每连接占一个 worker）。

---

## 5. 端点（冻结清单，细节见 docs/02 §6）

**上报类（节点 → 服务端，`Authorization: Bearer <node_token>`）**
`POST /api/v1/time`（免鉴权）· `POST /api/v1/runs` · `POST /api/v1/runs/{run_id}/batches` ·
`POST /api/v1/runs/by-client-id/{client_run_id}/batches` · `POST /api/v1/runs/{run_id}/heartbeat` ·
`POST /api/v1/runs/{run_id}/finish` · `POST /api/v1/runs/{run_id}/blobs` · `POST /api/v1/nodes/{node_id}/progress`

**查询类（UI → 服务端；经 nginx auth_basic）**
`Q1 GET /api/v1/runs` · `Q2 GET /api/v1/runs/{run_id}` · `Q3 GET /api/v1/runs/{run_id}/metrics` ·
`Q4 GET /api/v1/runs/{run_id}/events` · `Q5 GET /api/v1/runs/{run_id}/hw` ·
`Q6 GET /api/v1/runs/{run_id}/hw/latest` · `Q7 GET /api/v1/runs/{run_id}/system` ·
`Q8 GET /api/v1/runs/{run_id}/config` · `Q9 GET /api/v1/runs/{run_id}/incremental` ·
`Q10 GET /api/v1/runs/{run_id}/assets` · `Q11 GET /api/v1/projects` · `Q12 GET /api/v1/nodes` ·
`Q13 GET /api/v1/nodes/hw/latest` · `Q14 GET /api/v1/nodes/{node_id}/hw` · `Q15 GET /api/v1/stats`

**归档/资产/数据集**
`M1 POST /api/v1/archive/jobs` · `M2 GET /api/v1/archive/jobs`（`lease=true` 原子领取）·
`M3 GET /api/v1/archive/jobs/{job_id}` · `M4 POST /api/v1/archive/jobs/{job_id}/cancel` ·
`M5 POST /api/v1/archive/jobs/{job_id}/retry` · `M6 PUT /api/v1/archive/jobs/{job_id}/files?relpath=&offset=` ·
`M7 POST /api/v1/archive/jobs/{job_id}/progress` · `M8 POST /api/v1/archive/jobs/{job_id}/complete` ·
`M9 GET /api/v1/assets` · `M10 GET /api/v1/models` · `M11 POST /api/v1/datasets` ·
`M12 GET /api/v1/datasets` · `M13 GET /api/v1/datasets/{dataset_id}` ·
`M14 GET /api/v1/datasets/{dataset_id}/files` · `M15 GET /api/v1/files/preview` · `M16 GET /api/v1/files/list`

**运维**
`O1 GET /healthz`（免鉴权，nginx 健康检查）· `O2 GET /api/v1/capabilities` ·
`O3 POST /api/v1/nodes`（管理员，返回一次性明文 token）· `O4 POST /api/v1/nodes/{node_id}/rotate-token` ·
`O5 GET /api/v1/retention/policy` · `O6 POST /api/v1/admin/retention/run`

**节点侧归档通道（v1.3 冻结，**安全边界**）**
节点 agent **不得持有 UI 的 basic-auth 口令**（共享人类凭据落到训练节点、且无法按节点吊销）。因此节点侧归档全部走 **Bearer（`require_node`）且豁免 basic auth**：
`POST /api/v1/archive/lease`（**v1.3 新增**，节点原子领取一个 queued 作业；响应含作业全量 + `resume.files[{relpath,bytes_done,done}]` + `lease_token`；无作业时 `{"job":null}`）·
`PUT /api/v1/archive/jobs/{job_id}/files`（Bearer）· `POST .../files/finalize`（Bearer）·
`POST .../progress`（Bearer）· `POST .../complete`（Bearer）· `POST /api/v1/runs/{run_id}/blobs`（Bearer）
**M2 `GET /archive/jobs` 与 M3 `GET /archive/jobs/{job_id}` 保持 basic auth（仅 UI/运维使用）** —— 因为服务端当前对这两个端点**没有** Bearer 校验，豁免即等于公开。节点 agent 改为完全不调用 M2/M3。

**`PUT /archive/jobs/{job_id}/files` 的三个必需语义（v1.3）**
1. **`link_to=<relpath>`**：同 inode 组的非首个成员用空体 PUT + `link_to`，服务端校验源文件已在本 job 内定稿且路径合法后 `os.link` 还原硬链接，返回 `{"linked":true,"done":true}`。**没有它，F5 的"实际传输 < apparent size"验收不成立。**
2. **`probe=1`**：空体 PUT 只做**非破坏性探针**，返回 `{"next_offset":<已收字节>,"done":<bool>}`，**绝不 `wb` 截断 `.part`**（现状空体 PUT 会截断，属破坏性写）。
3. **偏移不匹配必须 `409 offset_mismatch`** 并返回 `expected_offset`；**禁止静默截断重写**（会导致"文件只剩尾巴"的坏数据）。

**实现期追加端点（v1.2 追认，全部要求 `X-TL-Admin-Token`，且**不得返回任何凭据/DSN/口令**）**
`GET /api/v1/time`（与 A1 对偶，只回时间）· `GET /api/v1/schema`（契约元信息）·
`POST /api/v1/admin/migrate`（执行迁移，部署/测试便利）· `GET /api/v1/admin/db`（仅返回 DB 大小、PG 版本串、各表行数——**已 review 确认不含凭据**）·
`GET /api/v1/archive/usage`（归档容量水位，供 UI 顶栏）· `GET /api/v1/archive/jobs/{job_id}/verify` ·
`POST /api/v1/archive/jobs/{job_id}/files/finalize`（分块上传收尾定稿）· `GET /api/v1/runs/{run_id}/hw/rollup`（分钟聚合序列）

**蓝图**：`/api/v1` 前缀；`/healthz` 在根（对应 nginx `location = /healthz`）。
**M15 路径白名单**：`files.preview_roots`，默认 `["/home/finetune_qwen3_6_35B/MindSpeed-MM", "/share/users/liangzhu"]`，
白名单外一律 `403 path_not_allowed`；服务端只做路径校验与读取，**不做高亮**（高亮在前端，避免 XSS 面）。

---

## 6. 保留策略（冻结，用户决策 D5）

| 数据 | 保留 | 实现 |
|---|---|---|
| `metric_points`（step 级） | **永久** | 不清理 |
| `hw_samples`（原始，15 s 级） | **90 天** | cron 每日清理 |
| `hw_rollup_1m`（分钟聚合） | **永久** | 写入时同步生成 |

> ⚠️ **文档冲突澄清（v1.2）**：`docs/02` §8.4 的阶梯表里写"L0 原始 30 天"，**以本表 90 天为准**（用户决策 D5）。
> 本文件对 `docs/02` 的优先关系见文首"规范来源"。

---

## 7. 变更流程

1. 任何实现方需要改契约 → 在共享任务板建"契约变更请求"任务并 `send_message` 给 Lead；
2. Lead 更新本文件并 bump 修订号（追加 `## 修订记录`）；
3. 只有 Lead 能改本文件。**禁止**实现方"先改代码再补文档"。

## 修订记录
- `v1.4` 2026-10-08 Lead：新增 **F17** —— `asset.register.location` 必须含 `node_id`；`storage` 为**开放字符串**（推荐词表 `container-local-disk`/`host-disk`/`nfs`/`object-store`），NFS 的 server/export 放专用字段。
  背景：真机 E2E 中客户端 `location` 缺 `node_id` → 资产登记被 `invalid_schema` 整批拒收（一键存档链路断），而 `real_path` 被正确忽略（证明前向兼容规则生效）。
- `v1.3` 2026-10-08 Lead：冻结**节点侧归档通道与安全边界** —— 新增 `POST /api/v1/archive/lease`（Bearer、豁免 basic auth、响应含逐文件续传状态）；
  节点 agent **禁止持有 UI 口令**（拒绝 `--basic-auth-file` 方案）；M2/M3 保持 basic auth（服务端对它们没有 Bearer 校验，豁免即等于公开）；
  `PUT .../files` 必须支持 `link_to`（硬链接还原，F5 验收前提）、`probe=1`（非破坏性探针）、偏移不匹配返回 `409 offset_mismatch`（禁止静默截断）。
- `v1.2` 2026-10-08 Lead：追认实现期追加的 8 个端点（含 `/admin/*`，全部要求 admin token；已 review `GET /admin/db` 仅返回大小/版本/行数、不含凭据）；澄清 `docs/02` §8.4 的"原始 30 天"**以 §6 的 90 天为准**；契约一致性比对结果：端点/store 签名**缺失 0**（verifier 独立出具）。
 2026-10-08 Lead：CP0 补测后修订。**F3 由"两层"改为"三级通道"**（`-t usages` 无法一次出全卡，改用 `npu-smi info watch -s ptaicmbnu` 取全卡利用率，且 watch 必须读满即杀）；新增 **F13**（checkpoint 归档完成判据：`latest_checkpointed_iteration.txt` ≥ N 且 `.metadata` + 128 分片齐全，**只看目录存在是错的**）、**F14**（val loss 由 `val_interval: 0` 关闭，格式为 `%.6E` 大写 E，UI 须显示"未启用验证"）、**F15**（CP0→cpu75 ssh 不通、4 个 pip 源全不可达 → 只能 HTTPS + 严格零依赖）、**F16**（iteration 行 30/30 全来自 Rank0）。
- `v1.0` 2026-10-08 Lead：首次冻结（含 F1–F12 实机修正、store.py 接口、页面路由映射、保留策略）。
