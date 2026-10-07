# `trainlive` 训练侧客户端（纯标准库 · 零第三方依赖）

> 训练节点（CP0，昇腾 910B4 × k8s Pod）上的采集客户端：**tail 训练日志 + 分层采集 NPU + 上报**。
> 设计契约见 `docs/03-api-contract.md`（含 F1–F17 实机修正）与 `docs/02-record-schema.md`。

## 0. 三条硬约束（先看这个）

| 约束 | 为什么 | 怎么保证 |
|---|---|---|
| **绝不阻塞训练** | 上报失败不能影响训练（红线） | 调用侧只做 `queue.put_nowait()`；所有 socket/磁盘/子进程都在 daemon 线程；异常全吞并计数；`atexit` ≤2 s |
| **零第三方依赖** | CP0 **4 个 pip 源全部不可达**（F15），且历史上装 mlflow 把 protobuf 降级过 | 只用标准库；`python3 -S -c "import trainlive"` 可直接跑；测试里有 AST 扫描 + 禁用包黑名单 |
| **取不到就给 `null`** | 用 0 冒充"采不到"会画出假曲线 | 所有缺失字段 `None`；服务端与 UI 都按 `null` 渲染 `—` |

## 1. 安装（CP0 无公网 PyPI，两种离线方式）

### 方式 A：目录 + `PYTHONPATH`（推荐，零安装）

```bash
# 在开发机上打包（排除 macOS 字节码）
tar czf trainlive-client.tgz -C client --exclude='__pycache__' --exclude='*.pyc' \
    trainlive pyproject.toml
scp trainlive-client.tgz CP0:/tmp/
# CP0 上
ssh CP0 'mkdir -p /opt/trainlive/client && tar xzf /tmp/trainlive-client.tgz -C /opt/trainlive/client'
```

### 方式 B：纯 Python wheel（离线装）

```bash
python3 -m pip wheel --no-deps --no-build-isolation -w dist client/
python3 -m pip install --no-index --no-deps dist/trainlive-0.1.0-py3-none-any.whl
# 装完自检：pip list 里除了 trainlive 不应出现任何新依赖
```

## 2. 用法一：零侵入 sidecar（**推荐**，不改训练脚本一行）

```bash
cd /home/finetune_qwen3_6_35B/MindSpeed-MM
export PYTHONPATH=/opt/trainlive/client:$PYTHONPATH

python3 -m trainlive sidecar \
  --log logs/train_$(date +%Y%m%d_%H%M%S).log \
  --config examples/qwen3_6/qwen3_6_35B_verify_config.yaml \
  --script finetune_qwen3_6_35B_verify.sh \
  --node cp0                      `# F1：必须显式，禁止 machine-id/Pod 名` \
  --server https://172.16.12.75:15001 \
  --token-file /root/.trainlive_token \
  --ca-bundle /root/trainlive_ca.crt \
  --checkpoint-root ./save_path \
  --hw-interval 15 --hw-watch-interval 15 --hw-usages-interval 300 \
  --log-file logs/trainlive_$(date +%Y%m%d_%H%M%S).log \
  > /dev/null 2>&1 &
```

要点：

- **启动顺序**：先起 sidecar（日志文件可先 `touch` 成空文件），再起 `torchrun`。
  tail 默认只跟**新增行**；要导入历史日志用 `--from-start`。
- sidecar 自己的日志绝不写 stdout（避免污染 `tee` 的训练日志），用 `--log-file` 落盘。
- `TRAINLIVE_DISABLE=1` 一键旁路；`--no-hw` 只关硬件采集。
- 收尾：`达到 total_iters + checkpoint 落盘 + 日志静默`（F8）三条件满足后自动
  `flush → run.finish → 退出`；也可 `SIGTERM` 立刻收尾。

常用参数速查：

```
--log <file>                必填   训练日志（tee 产物）
--config/--script <path>            训练 YAML / 启动脚本（登记摘要 + sha256）
--run-name/--project <s>            展示名 / 分组（--experiment 是兼容别名）
--node <id>                         节点逻辑名（显式优先，强烈建议给）
--server/--token-file/--ca-bundle   上报端点与凭据
--hw-interval 15            T1 npu-smi info（全卡 1.14 s）
--hw-watch-interval 15      T2 watch -s ptaicmbnu（全卡 9 指标，2.4 s）
--hw-usages-interval 300    T3 逐卡 usages（0.73 s/卡，--hw-deep-interval 为别名）
--no-hw / --no-register-assets      关闭硬件采集 / 关闭 checkpoint 资产登记
--from-start                        回放历史日志          --max-seconds <s> 到点强制收尾
--dry-run --dry-run-dir <dir>       不联网，批次落盘便于离线核对
--log-level debug                   逐点解析 / 每批记录数 / WAL 状态变更
```

## 3. 用法二：训练脚本里 `import`

```python
import trainlive

run = trainlive.init(
    run_name="qwen36-35b-verify", project="qwen3.6-35b-verify",
    node_id="cp0", server="https://172.16.12.75:15001",
    config_path="examples/qwen3_6/qwen3_6_35B_verify_config.yaml",
    log_path=None,            # 不 tail 文件，由训练循环手动打点
    hw_interval_s=15,
)
trainlive.log_metrics({"train/loss": loss, "train/lr": lr}, step=step)   # 只入队
trainlive.log_metrics(step, {"train/loss": loss})                        # 两种签名都支持
trainlive.log_event("checkpoint.saved", step=step, payload={"path": ckpt})
trainlive.note("换数据集了", step=step)
trainlive.register_asset("checkpoint.dcp", ckpt, step=step, keep=True)
run.finish("finished", exit_code=0)        # 等待上限 2 s，超时数据留盘下次回放
```

- **多 rank**：`rank_gate="auto"`（默认）下只有全局 `RANK=0` 上报指标
  （F16：实测 30/30 条 iteration 行都来自 Rank0）；硬件采集用 `flock` 选主，每节点只有一个采集者。
- `import trainlive` **不做任何 IO、不起线程**（<10 ms）。
- 未 `init()`、或 `TRAINLIVE_DISABLE=1`、或初始化失败 → 所有 API 都是安全的空操作。

## 4. 硬件采集：三级通道（F3）

| 级别 | 命令 | 实测耗时 | 默认间隔 | 内容 |
|---|---|---|---|---|
| **T1** | `npu-smi info` | 1.14 s（全卡一次） | `--hw-interval` 15 s | 健康/功耗/温度/HBM 用量 |
| **T2** | `npu-smi info watch -s ptaicmbnu -d 1` | ~2.4 s（全卡 9 指标） | `--hw-watch-interval` 15 s | AICore/AICpu/CtrlCPU/Memory%/MemBW%/NPUUtil/AICube |
| **T3** | `npu-smi info -t usages -i N`（逐卡） | 0.73 s/卡 | `--hw-usages-interval` 300 s | AIVector / HBM BW / 精确 HBM% |
| **T0** | `-t board` / `-t topo` | run 启动一次 | — | 型号/序列号/固件/驱动/HCCS 拓扑 |

- `watch` 是**长驻滚动命令**：读满全卡样本行立即 `terminate()`，`finally` 里还有 `kill()` 兜底
  （实测 rc=-15、npu-smi 进程数前后一致、无僵尸进程）。
- `npu-smi` **必须 root**；不可用时字段给 `null` 并计数，**不发空 `cards` 的 `hw.sample`**。
- `npu-smi info` 表格的 **AICore 列恒为 0**，绝不采用；真实利用率只来自 T2/T3。
- **卡数不固定**（QWEN6 只有 4 张）：一律自动探测，禁止硬编码 8。
- 生效间隔 = `max(用户配置, 服务端 hint, 启动自测建议)`，日志会写清由哪一项决定。

## 5. 绝不阻塞训练：结构保证

```
训练线程 / 调用方             writer 线程                 sender 线程
  log_metrics()              队列 → 批聚合 → gzip         pending → inflight → POST
  queue.put_nowait()  ───▶   → 预检 → WAL(tmp→pending) ─▶  2xx: ack / 网络: nack 退避
  微秒级返回                                              / 4xx: dead/
```

- 内存队列按优先级：**P0 不可丢**（register/finish/error 事件/资产）、P1 指标、P2 硬件、P3 诊断；
  满队列按优先级丢弃并计数（P0 只淘汰非锚点）。
- 磁盘 WAL 三态 `pending/ inflight/ dead/`，崩溃后启动自动把 `inflight/` 收回重发；
  同批 `batch_id` 不变 → 服务端幂等去重。
- 断网重放：启动时发现 WAL 有积压 → 自动以 `is_replay=true` 回放，并复用上次的
  `client_run_id`（补发数据落回**同一个 run**）。
- **预检**：写 WAL 前逐条对照服务端硬性要求（`trainlive/preflight.py` 是服务端校验器的镜像）。
  不合格记录**不入批**，只告警+计数——避免"一条毒丸带走整批 400"（真机已踩 3 次）。

## 6. 部署前置检查（CP0）——**上线前逐条过**

```bash
PYTHONPATH=/opt/trainlive/client python3 -m trainlive doctor \
  --node cp0 --token-file /root/.trainlive_token --ca-bundle /root/trainlive_ca.crt \
  --buffer-dir /var/lib/trainlive/buffer
```

**判据：`结论：通过（失败 0 项）`**。逐项含义与不过时的处置：

| 项 | 判据 | 不过怎么办 |
|---|---|---|
| 零依赖 / Python ≥3.9 | `zero_dependency=无`、`python=3.11.x` | 包被污染，重新 `tar` 分发 |
| 节点身份 | `node_id=cp0 source=explicit` | **必须显式 `--node`**（Pod 名 / machine-id 不可用） |
| token / CA | `token_file` 0600、`ca_bundle` 存在 | 找管理员经 `O3 POST /api/v1/nodes` 发一次性 token |
| 缓冲目录 | 在**本地盘**、可写、余量 > `buffer_max_mb` | 换路径（不要 NFS，不要 `/dev/shm`） |
| 连通性 | `healthz=200`、`time_sync` 有值、**`capabilities=200`** | capabilities 401 → token 无效/未带；healthz 失败 → 网络或证书 |
| **节点校时（运维建议）** | 不应出现 `time_sync_skew` | 见下方说明 |
| NPU 三级通道 | `npu_info/npu_watch/npu_usages` 全 OK、卡数符合预期 | 非 root 会 `dcmi module initialize failed`(-8005) |
| `npu_watch … killed=0` | watch 自然退出、无残留进程 | `killed=1` 说明超时兜底生效，可接受但要留意 |

> **节点校时建议（只建议，客户端不会自动改节点时间）**
> CP0 是 k8s Pod，宿主/容器时钟可能落后 cpu75。实测（2026-10-08）CP0 比 cpu75/Mac
> **慢 ~7.3 s**（三次背靠背 7.44 / 7.26 / 7.30 s，含 ~50 ms ssh 往返），`doctor` 会以
> `[WARN] time_sync_skew` 报出。客户端**已如实上报** `clock.offset_ms`（三点采样 EWMA），
> 数据侧可校正；**建议运维把节点 chrony/NTP 与 cpu75 对齐**（判据 = 这条 WARN 消失）。

## 7. 排障

```bash
# 体检：零依赖 / 节点身份 / token / CA / 缓冲目录 / 连通性 / 三层 NPU 耗时
PYTHONPATH=/opt/trainlive/client python3 -m trainlive doctor \
  --node cp0 --token-file /root/.trainlive_token --ca-bundle /root/trainlive_ca.crt \
  --buffer-dir /var/lib/trainlive/buffer --json

ls /var/lib/trainlive/buffer/dead/          # 应为空；有文件说明被服务端 4xx 拒（看 sidecar 日志里的 reason）
grep -E "预检拒绝|批次移入 dead|批次发送失败" logs/trainlive_*.log
python3 -m trainlive sidecar --help
```

常见坑：

- **证书**：必须给 `--ca-bundle`（Python 不读系统信任库，`requests` 的 certifi 坑同理）。
- **时钟**：客户端会向 `/time` 校正 offset 并在心跳里上报；时间戳始终带时区 + `*_unix_ms`。
  偏差 > 5 s 会发 P0 事件 `client.clock_skew`（UI 据此打角标，客户端**不改节点时间**），
  `doctor` 也会报 `time_sync_skew`（见 §6 的运维建议）。
- **缓冲目录**：必须在**本地盘**，不要放 NFS（`/home` 是 NFS）；`/dev/shm` 只有 64 MB 也不能放。
- **hw.lock**：同一节点同时跑两个 sidecar 时，后起的不会采集 NPU（会告警），这是预期行为。

## 8. 测试

```bash
# 只依赖 pytest（开发机）；客户端本身零依赖
python3 -m pytest tests/client -q                    # 196 项
python3 -m pytest tests/client/test_fault_injection.py -q -s   # 5 类故障注入 + p99 数字
python3 -m pytest tests/client/test_server_validator_crosscheck.py -q  # 与服务端校验器两端对拍
```

覆盖：真实日志/真实 npu-smi 输出解析（fixture 全部来自 `docs/recon`）、WAL 三态、
优先级丢弃、幂等重试、节点身份禁用 machine-id、F13 checkpoint 完成判据、
5 类故障注入（500/读超时/TLS 证书错误/连接被拒/极慢响应，`log_metrics` p99 < 5 ms）、
假训练 sidecar 端到端（上报条数 == 解析行数）、CLI 回归。

## 9. 与冻结契约的对应

| 契约 | 实现位置 |
|---|---|
| F1 节点身份 | `node_identity.py`（显式 → `/etc/trainlive/node_id` → `product_serial` → hostname；**禁用 machine-id/Pod 名/Pod IP**） |
| F2 变长卡数 | `collector_npu.py`（一律自动探测） |
| F3 三级采样 + watch 必须终止 | `collector_npu.py` |
| F7/F14 val 降级与真实格式 | `parser.py`（`** validation after iteration N ** \| validation steps: S \| validation loss: X \|`，`.6E` 大写 E） |
| F8 结束判定 | `runtime.py::finish_conditions` |
| F13 checkpoint 完成判据 | `assets.py::checkpoint_ready`（tracker ≥ N + `.metadata` + 分片齐全；**不看 `_SUCCESS`**） |
| F9 时钟 | `transport.sync_clock`（三点 EWMA）+ `runtime._check_clock_skew`（`client.clock_skew` P0 事件） |
| F15 零依赖 | `selfcheck.py` + `tests/client/test_zero_dependency.py` |
| F16 只有 Rank0 上报指标 | `__init__.py::init(rank_gate="auto")` |
| F17 `location` 结构化且含 `node_id` | `assets.py::classify_storage` |
