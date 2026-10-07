# `tests/client` 验收证据（client-pkg，2026-10-08）

> 本文件记录 task-7（客户端包 `trainlive`）的**原始输出**与关键数字，供 verifier/Lead 复核。

## 1. 测试总览

```
$ python3 -m pytest trainlive/tests/client -q -s
........................................................................ [ 38%]
........................................................................ [ 77%]
.........................................                                [100%]
196 passed in 115.17s (0:01:55)
```

覆盖范围：

| 测试文件 | 内容 |
|---|---|
| `test_parser_real_samples.py` | 真实日志样例解析（recon §3.3 原文）、val 新旧格式、rank 过滤、重复 step、parse_miss、tail 轮转 |
| `test_npu_collector.py` | 真实 `npu-smi info` 8/4 卡解析（防"两行一卡塌缩"）、真实 `watch` 原文、T1/T2/T3 降级、**watch 无僵尸进程** |
| `test_checkpoint_assets.py` | F13 完成判据（tracker/.metadata/分片）、清单哈希、F17 结构化 location |
| `test_records_pipeline.py` | 信封/记录字段、批聚合、优先级丢弃、超大组切批 |
| `test_wal.py` | WAL 三态、崩溃回收、配额丢弃、attempts 持久化 |
| `test_transport_runtime.py` | 真实 HTTP 往返（鉴权/gzip/端点选择）、5xx 恢复、4xx→dead、hints、回放 |
| `test_fault_injection.py` | **5 类故障注入 + p99** |
| `test_sidecar_integration.py` | 假训练 → sidecar 子进程 → mock 服务端：上报条数 == 解析行数、F8 自动收尾、WAL 排空 |
| `test_cli.py` | CLI 回归（`--help`/doctor/真起 sidecar/SIGTERM 收尾/argparse↔Config 对拍） |
| `test_import_api.py` | `import trainlive` 用法、rank_gate、幂等 batch_id、atexit ≤2 s 不丢数据、T1 间隔三来源取 max |
| `test_record_contract.py` | 9 种记录**全量对拍**（record_id/seq/ts 三元组/F17 location） |
| `test_server_validator_crosscheck.py` | 用**服务端真实校验器**对拍：9/9 通过 + 3 类毒丸被双方一致拒绝 |
| `test_preflight.py` | 预检镜像（防毒丸带走整批） |
| `test_auth_headers.py` | **鉴权头对拍**：7 个 HTTP 方法全带 Bearer、公开方法清单对拍、doctor FAIL=0 |
| `test_zero_dependency.py` | 零依赖三重证据 + 导入期无 IO/无线程 |
| `test_config.py` / `test_node_identity.py` | 配置优先级/别名/未知键；F1 身份（**证明从不读 machine-id**） |

## 2. 故障注入：`log_metrics` p99（预算 5 ms）

```
[http_500]           log_metrics latency ms: p50=0.0210 p90=0.0220 p99=0.0411 max=2.2487 (n=2000)
[read_timeout]       log_metrics latency ms: p50=0.0210 p90=0.0217 p99=0.0270 max=0.0938 (n=2000)
[tls_cert_error]     log_metrics latency ms: p50=0.0187 p90=0.0217 p99=0.0966 max=1.6866 (n=2000)
[connection_refused] log_metrics latency ms: p50=0.0208 p90=0.0213 p99=0.0247 max=0.0970 (n=2000)
[very_slow_response] log_metrics latency ms: p50=0.0210 p90=0.0218 p99=0.0312 max=2.6058 (n=2000)
[queue_full] dropped=490 p99=0.0334 ms
[seq-http_500] p99=0.0257ms   [seq-read_timeout] p99=0.0238ms  [seq-slow_response] p99=0.0260ms
[seq-connection_refused] p99=0.0342ms  [seq-recovered] p99=0.0257ms
```

**结论**：5 类故障下 p99 ∈ [0.025, 0.10] ms，较 5 ms 预算有 50–200× 余量；
故障期间模拟训练线程持续打点（行数只增不减），数据全部留在 WAL（不静默丢弃）。

## 3. 零依赖证据（F15）

```
$ cd client && python3 -S -c "import sys; sys.path.insert(0,'.'); import trainlive, trainlive.selfcheck as sc; ..."
import OK, version 0.1.0
third_party_imports = []
forbidden_imports   = []
public_api_missing  = []
import_all_failures = []
```

wheel 离线安装（`pip install --no-index --no-deps trainlive-0.1.0-py3-none-any.whl`）后
`pip list` 只有 `pip / trainlive`，`python3 -m trainlive doctor` 可运行。

## 4. 服务端校验器两端对拍

```
$ python3 -m pytest tests/client/test_server_validator_crosscheck.py -q
........                                                                 [100%]
8 passed
```

- 9 种记录（run.register/heartbeat/finish、metrics、event、hw.sample、sys.snapshot、
  asset.register、dataset.register）经**服务端真实 `validate_envelope`** 全部通过；
- 反例（真机三次 400 的根因）双方**一致判拒**：
  `finish 缺 record_id`、`asset 缺 location.node_id`、`sys.snapshot 缺 accelerator.model`、
  `hw.sample 空 cards`；
- `trainlive.preflight`（客户端镜像）与服务端逐类型判断一致 → 不会再"悄悄漂移"。

## 5. CP0 真机离线重放验证（F17 + 预检 + debug 日志）

部署（md5 与本地逐字节一致，无 `__pycache__` 泄漏）：

```
7193559cb493a0de2e669a3f50e4ec0a  /opt/trainlive/client/trainlive/assets.py
a716e5fb0d40c85d4c02eea1345381e3  /opt/trainlive/client/trainlive/runtime.py
```

阶段 A（带 NPU 采集，`--from-start`，先离线落 WAL 再回放真实服务端 `172.16.12.75:15001`）：

```
  0000000001-2 stream=sys     {'sys.snapshot': 1}
  0000000001-6 stream=asset   {'asset.register': 1}
  0000000001-c stream=events  {'event': 1}
  0000000001-d stream=train   {'metrics': 6}
  0000000001-e stream=run     {'run.heartbeat': 1}
  0000000001-f stream=val     {'metrics': 1}
  0000000002-8 stream=sys     {'sys.snapshot': 1}
  0000000002-d stream=run     {'run.register': 1}
  0000000003-4 stream=run     {'run.finish': 1}

sys.snapshot    accelerator.model='Ascend 910B4' count=8
asset.register record_id=bd869c7b-… step=6 file_count=129
  location = {"node_id": "cp0", "storage": "container-local-disk", "server": null,
              "export": null, "mount_point": "/", "fstype": "overlay",
              "real_path": "/tmp/tlverify/save_path/iter_0000006"}
run.finish      record_id=3b4ac2d7-… status=finished

回放后 backlog={'batches': 0, 'bytes': 0} dead=0
counters: records_sent_total=12 http_fail_total=0 http_fail_http4xx_total=None batches_replayed_total=7
A dead=0   pending=0
```

阶段 B（`--no-hw`，等价于 npu-smi 不可用；这条路径过去会产生 `invalid_schema` 死批）：

```
WARN 预检拒绝记录（不入批，避免整批 400）：type=sys.snapshot reason=missing_field: accelerator.model
pending 中的 sys.snapshot 记录数 = 0 （应为 0：被预检拦下）
回放后 backlog={'batches': 0, 'bytes': 0} dead=0 records_sent_total=8
B dead=0
```

真实部署目录：`ls /var/lib/trainlive/buffer/dead/` → **0 个文件**
（此前 3 个历史死批已归档到 `/tmp/trainlive-dead-archive-pre-f17/`）。

间隔自适应日志（服务端 hint=15 s，用户配置 5 s）：

```
INFO T1 采样间隔生效值 15.0s（user=5.0s hint=15.0s selftest=无，由 server_hint 决定；服务端 hints=15.0）
```

debug 日志已补齐：逐点解析（`解析到训练点 step=… loss=…`）、每批（`批落 WAL: stream=… records=…`）、
WAL 状态变更（`WAL enqueue/lease/ack/nack/bury`）、T1/T2/T3 耗时与缓存。

## 6. 真机三次 400 的根因与修复

| # | 现象 | 根因 | 修复 | 回归测试 |
|---|---|---|---|---|
| 1 | `run.finish` 批 400 `missing_field: record_id` | `run_finish()` 手工拼时间戳后直接返回，漏 `record_id` | 补 `record_id`（且不重取时间戳，保留 `finished_at_ms` 精度） | `test_record_contract.py` 9 类型全量对拍 |
| 2 | `asset.register` 批 400 `missing_field: location` | `location` 只有 `{storage,fstype,mount_point}`，缺 `node_id` | F17 结构化 location（node_id/storage/server/export/mount_point/fstype/real_path） | `test_checkpoint_assets.py` + 两端对拍 |
| 3 | `sys.snapshot` 批 400 `missing_field: accelerator.model`（`--no-hw`/npu-smi 不可用） | 服务端要求 model/count；客户端给 null | 新增**客户端预检**：不合格记录不入批；卡数可从 `/dev/davinci*` 真实推断 | `test_preflight.py` + 两端对拍 |

顺带修复（CP0 验证发现）：根挂载点 `/` 的前缀匹配写成 `"//"` → 容器本地盘误判为 `unknown`；
断网重放未复用 `client_run_id` → 补发数据会落到另一个 run。

## 7. 收口项：`capabilities` 恒 401（cp0-recon 复验发现，已修）

**现象**：同一 token 同一时刻，`curl -H "Authorization: Bearer …" …/api/v1/capabilities` → **200**；
客户端 `doctor` 的 `capabilities` 项 → **401**（doctor 因此永远有一项 FAIL，不能当放行门禁）。

**根因**：`transport.request()` 只在调用方显式传 header 时才带鉴权，而 `capabilities()` 没传；
`healthz()`/`get_time()` 恰好是 nginx 豁免端点所以没暴露。上报四件套（register/batch/heartbeat/finish）
一直显式传 header，**上报链路不受影响**（与 E2E 成功一致）。

**修复**：① `request()` 未显式给 headers 时**默认合并 `self.headers()`**（显式值覆盖在最后）；
② `capabilities()`/`get_time()` 同时显式传 header（不依赖兜底）。

**修复前后对比（CP0，真实服务端）**：

```
# 修复前
[FAIL] capabilities             status=401 {'error': {'code': 'unauthorized', …}}
结论：存在失败项（失败 1 项）

# 修复后
[OK ] capabilities             status=200
结论：通过（失败 0 项）
```

**CP0 `doctor` 完整原始输出（修复后，2026-10-08 18:18 +08）**：

```
[OK ] zero_dependency          非标准库 import: 无
[OK ] python                   3.11.15
[OK ] node_id                  node_id=cp0 source=explicit dmi_serial=210619JSKUX2RB000004 boot_id=811d4e24
[OK ] token_file               /root/.trainlive_token mode=0o600（内容不打印）
[OK ] ca_bundle                /root/trainlive_ca.crt
[OK ] buffer_dir               /var/lib/trainlive/buffer free=427267MB
[OK ] healthz                  status=200 {'ok': True, 'db': 'ok', 'version': '0.1.0', 'uptime_s': 2050.9, …}
[OK ] time_sync                offset≈7261ms rtt≈43ms（±半个 RTT）
[WARN] time_sync_skew          本地与服务器差 7.3 s（>5s）：数据用 offset 校正，但证书校验用系统时钟，建议校时
[OK ] capabilities             status=200
[OK ] npu_info                 T1=1165.6ms 卡数=8
[OK ] npu_watch                T2=1314.8ms watch_runs=1 killed=0
[OK ] npu_usages               T3=917.5ms
[WARN] npu_warning             npu-smi info 耗时 1166 ms 超过 T1 间隔 5s 的 10%，建议间隔 ≥ 11.7s
结论：通过（失败 0 项）
```

（`npu_warning` 是提示项：sidecar 实际生效间隔 = `max(5, 服务端 hint 15, 自测建议 11.7) = 15 s`。）

**新增回归测试 `tests/client/test_auth_headers.py`（5 项）**：mock 服务端加 `require_auth=True`
（镜像 nginx：`/api/v1/*` 需 Bearer、`/api/v1/time` 豁免）；断言 7 个会发 HTTP 的公开方法全部带
`Bearer`；`Transport` 公开方法清单对拍（新增方法漏测会红）；无 token 时不伪造头；
CLI 级 doctor 对"要求 Bearer"的服务端 `capabilities` OK 且 FAIL=0。
`pytest tests/client` → **196 passed**（185 + 5 鉴权 + 6 时钟事件）。

## 8. 时钟偏移 7.3 s：实测数据与处理决定（**不是缺陷，是有意取舍**）

**实测（CP0 ↔ cpu75/Mac，三次背靠背，含 ~50 ms ssh 往返）**：

```
CP0=1791397105.132  local=1791397112.571   local - CP0 = +7.439 s
CP0=1791397109.077  local=1791397116.332   local - CP0 = +7.256 s
CP0=1791397112.646  local=1791397119.942   local - CP0 = +7.296 s
```

（recon §3.6 当时"差 ≤2 s"是两次非同时对时的弱证据，以本次为准。）

**Lead 裁决（2026-10-08）**：

1. **`ts` = 客户端时钟 + `clock.offset_ms` 校正 —— schema 语义保持不变，客户端不给记录打"服务端对齐时间"**。
   理由：`ts` 是"事件在节点上发生的时刻"的**原始证据**，改成对齐时间等于篡改原始时间戳
   （将来排障"训练到底有没有卡住 7 秒"会失去依据）。
2. **UI v1 不应用 offset，属有意取舍**：本次真实 iteration 间隔是 50 s 量级，7.3 s 偏差在曲线上不可见；
   run 内排序用 `seq`/`mono_ns`（不受墙钟影响）；v1 也不做跨节点对齐。**后来者请勿当成漏做**。
3. **节点侧校时是正解但属运维范畴**：客户端只通过 `doctor` 的 `time_sync_skew` 报事实 + 建议
   （见 `client/README.md` §6），**不自动改节点时间**（Pod 内、且不改他人环境）。
4. `time_sync_skew` 这个 WARN 项按"事实与建议分开"保留。

### 8.1 契约要求的 `client.clock_skew` 事件（cp0-recon 证据发现的缺口，已补）

**缺口**：`docs/02` §2.4 / §2.11 / §3.5 要求 `|offset| > 5000 ms` 时发 **P0 事件 `client.clock_skew`**
（payload `offset_ms` / `action`），用于让"时间轴怪"变成**可解释状态**（UI 黄色角标）。
但此前客户端只在 `clock.skew_warn` 字段里标记，**从未发出该事件**——CP0 的 7.3 s 偏差正是它要覆盖的场景。

**推论修正（已由平台侧证据闭环，2026-10-08）**：cp0-recon 在 762 s 真实 run 的 `session.json`
里看到 `events: 2`，怀疑第二条是 `client.clock_skew`。**该猜测已证伪**——Lead 用 UI 凭据查 run
`bb0c3e50…` 得 **3 条事件：`checkpoint.saved`(info) + 2× `client.buffer_dropped`(warn,
`error=invalid_schema`, `reason=http_4xx`)**，**没有** `client.clock_skew`（当时客户端尚未实现该事件）。

因果也对得上：两个被拒批次正是该 run 自己的 `asset.register`（F17 缺 `node_id`）与 `run.finish`
（旧版缺 `record_id`）——即本文件 §6 修掉的两个真机 bug；平台侧 3 条 vs 客户端本地 `events: 2`
的差额，与"客户端 `buffer_dropped` 有 **30 s 限速**（同一窗口内多条合并为 1 条、`count` 累计）"
完全一致（另一条很可能由服务端在拒收时合成，归属服务端侧）。这也反过来验证了限速设计：
**丢弃不静默、但也不会自我放大成事件风暴**。

**修复**（`runtime.py::_check_clock_skew`，每次 `sync_clock` 后调用）：
- `|offset| > 5 s` → `severity=warn`；`> 5 min` → `severity=error`（docs/03 §3.8）；
- **去重**：偏移变化 ≤2 s 且距上次上报 <6 h 时不重复刷事件；
- payload：`offset_ms` / `action="reported_only"` / `rtt_ms` / `threshold_ms` / `node_clock`(behind|ahead) / `note`；
- 走 **P0 队列**（不可丢），客户端**不修改节点时间**（容器无 `CAP_SYS_TIME`）。

**新增测试 6 项**（`test_import_api.py`）：超阈值发 warn / 低于阈值不发 / >5 min 发 error /
去重直到偏移变化 / offset 未知时不发 / **端到端落到服务端**。`pytest tests/client` → **196 passed**。

**CP0 真机验证（真实服务端 `https://172.16.12.75:15001`，2026-10-08 18:24 +08）**：

```
$ PYTHONPATH=/opt/trainlive/client python3 -m trainlive sidecar --log /tmp/tlskew/train.log \
    --node cp0 --server https://172.16.12.75:15001 --no-hw --max-seconds 6 --log-level info
[INFO] run 注册成功：run_id=390dc103-3d66-4219-bea8-90b6635ae7de created=True
[WARN] 时钟偏移 7.3 s 超阈值，已上报 client.clock_skew（warn）
[INFO] trainlive 收尾完成（status=finished，WAL 剩余 0 批）
dead=0  pending=0
```

## 9. 一轮完整客户端缺陷清单（收口）

| # | 缺陷 | 发现方式 | 状态 |
|---|---|---|---|
| 1 | `run.finish` 缺 `record_id` → 整批 400 | 真机 E2E（Lead） | 已修 + 全类型对拍 |
| 2 | `asset.register.location` 缺 `node_id`（F17） → 整批 400 | 真机 E2E（cp0-recon 死批 dump） | 已修 + 两端对拍 |
| 3 | `--no-hw` 时 `sys.snapshot.accelerator.model=null` → 整批 400 | 离线重放（本文件 §5） | 已修（预检拦截） |
| 4 | `hw.sample.cards=[]`（npu-smi 不可用）→ 整批 400 | 读服务端校验器 | 已修（预检拦截 + 源头不提交） |
| 5 | CLI 两个子命令 100% 崩溃（argparse dest ↔ Config 字段） | Lead 复现 | 已修 + argparse 全集对拍 |
| 6 | `__all__` 声明了 `finish/flush/heartbeat` 却未绑定 | verifier 第 1 项 | 已修 + 自检函数 |
| 7 | `capabilities()` 不带 Bearer → doctor 恒 401 | cp0-recon 复验 | 已修 + 7 方法鉴权对拍 |
| 8 | **契约要求 P0 的 `client.clock_skew` 事件从未发出** | cp0-recon（session.json 反查事件） | 已修 + 6 项测试 + 真机触发 |
| 9 | 根挂载 `/` 前缀匹配写成 `"//"` → 本地盘误判 `unknown` | CP0 离线重放 | 已修 |
| 10 | 断网重放未复用 `client_run_id` → 补发数据分叉成两个 run | CP0 离线重放 | 已修 + 重启复用测试 |
| 11 | `npu-smi watch` 若常驻会留僵尸进程 | 设计期（契约 F3） | 读满即杀 + `finally` kill；测试断言无残留 |
| 12 | 4xx 丢弃事件无节流 → 事件风暴自我放大 | CP0 死批复盘 | 30 s 限速 + 真机反向验证（§8.1） |

### 排查手法沉淀（值得复用）

1. **"文档写了、代码没实现"的缺口** → 用真实 run 的状态文件反查期望事件集合：
   `/var/lib/trainlive/buffer/state/session.json` 的 `events/hw/...` 计数 → 对照 `docs/02` §2.4 的
   kind 清单逐条对账（本轮的 `client.clock_skew`、上轮的 `buffer_dropped` 都源于此）。
2. **"整批 400"类问题** → 先看服务端校验器（`server/app/models/records.py`）要什么，
   再把它**镜像成客户端预检**（`trainlive/preflight.py`）；只修单个字段是治标，
   预检能让**整类**毒丸记录进不了批。
3. **两端对拍必须常驻**：`tests/client/test_server_validator_crosscheck.py` 直接用**服务端真实
   校验器**跑客户端 builder（9/9 通过 + 毒丸一致判拒）。任何一侧改字段都会立刻红。
4. **离线重放是最划算的真机验证**：先在不可达地址跑出 WAL，再回放真实服务端——
   覆盖全记录类型、全状态机，几分钟出结论，且不占训练资源。
5. **"本地计数 ≠ 平台条数"要能解释**：客户端有聚合/限速（`buffer_dropped` 30 s、
   `parse_miss` 每类 ≤5 条样本），服务端也会合成事件；对不上时先查这两处，再怀疑丢数据。
