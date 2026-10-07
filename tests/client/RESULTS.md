# `tests/client` 验收证据（client-pkg，2026-10-08）

> 本文件记录 task-7（客户端包 `trainlive`）的**原始输出**与关键数字，供 verifier/Lead 复核。

## 1. 测试总览

```
$ python3 -m pytest trainlive/tests/client -q -s
........................................................................ [ 38%]
........................................................................ [ 77%]
.........................................                                [100%]
185 passed in 110.87s (0:01:50)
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
