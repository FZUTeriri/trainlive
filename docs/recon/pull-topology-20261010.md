# cpu75 → 训练节点 直连拓扑核实（2026-10-10）

> 目的：核实用户提议的「**cpu75 侧主动拉取（pull）**」方案是否可行。
> 结论：**可行，且已实测稳定**。但与 `docs/01-architecture.md` §2 的
> "一切 push、不依赖 inbound 访问节点" **相冲突**，需明确取舍。

## 1. 实测网络矩阵（本文件所有数据均为当场实测）

| 源 → 目的 | 结果 | 证据 |
|---|---|---|
| cpu75 → `10.254.83.213:22`（CP0 Pod IP） | ❌ 不通 | ping 丢包 100%，TCP CLOSED |
| cpu75 → `10.254.140.52:60622`（NPU1 Pod IP） | ❌ 不通 | ping 丢包 100%，TCP CLOSED |
| cpu75 → `172.16.9.1` / `.4` / `.8` / `.9` | ✅ ping 通 | 4/4 OK |
| cpu75 → `172.16.9.x:22` | ✅ OPEN | 4/4 OPEN（需密钥） |

**关键结论：Pod IP（10.254.x）不可达，但 `172.16.9.x` 可达。**
`172.16.9.x` 是 k8s NodePort/代理入口，与 ssh config 里的 `10.26.15.52:PORT` 是**同一服务的不同进路**。

## 2. 节点身份映射（实测，**已按用户提供的正确端口映射复核**）

> ⚠️ **修正说明**：本文件初版曾按「4 个不同 IP」测试，得出 `.4/.8/.9` 是同一 Pod 的错误结论。
> **正确形态是：4 个节点共用入口 IP `172.16.9.20`，靠 `-p <port>` 区分。**
> 用户提供的映射经实测**完全正确**。

| 节点 | 入口 | 容器 hostname | DMI serial | 卡数 |
|---|---|---|---|---|
| **cp0** | `172.16.9.20:60722` | `mindspeed-cp0-d86b8797c-qkqqc` | …RB000004 | **8**×910B4 |
| **npu1** | `172.16.9.20:60622` | `mindspeed-npu1-66fdb7cf8c-grpws` | …RB000003 | **8**×910B4 |
| **npu5** | `172.16.9.20:60822` | `train-npu5` | …RB000008 | **8**×910B4 |
| **npu6** | `172.16.9.20:60922` | `mindspeed-npu6-7df99d796d-j4rhz` | — | **8**×910B4 |

**4 台机器 × 8 卡 = 32 卡**，全部可由 cpu75 经 `172.16.9.20` 访问。

**交叉验证（关键）**：在**任一**入口 IP 上用**不同端口**均能命中对应节点，
说明 `172.16.9.x` 这一整段都是同一组 NodePort 服务，**端口才是节点区分键**：

```
172.16.9.1:60722  -> mindspeed-cp0-...
172.16.9.4:60922  -> mindspeed-npu6-...
172.16.9.8:60622  -> mindspeed-npu1-...
（IP 可互换，端口决定节点）
```

**身份结论（与既有架构一致）：**
- 节点主键必须用「**显式 node_id + 入口 IP:Port**」。
- `npu1`/`npu5`/`npu6` 的 DMI serial **互不相同**（RB000003 / RB000008 / …），
  但 `machine-id` 仍可能相同 → **不得**用 machine-id 当主键（沿用 `docs/01` §3 结论）。
- Pod 名含 ReplicaSet 哈希、NodePort 端口历史上出现过 17 个 → 端口会漂移，
  节点表必须存**入口列表**而非单一端口。

## 3. 密钥与访问方式

- 需要密钥 `~/.ssh/id_qwen_transfer06`（**只在 Mac 上**，cpu75 上**没有**）。
- 实测 cpu75 上 `ssh root@172.16.9.20 -p 60622` → `Permission denied (publickey...)`。
- 实测 **Mac 上用该密钥可直接登入全部 4 个端口**，hostname 与卡数均正确。
- `npu-smi` 节点内路径 `/usr/local/bin/npu-smi`，**必须 root**。
- cpu75 侧 `liangzhu` 用户 **可写** `~/.ssh`（drwx------ liangzhu:liangzhu）。

**→ B 方案（纯 pull）的**唯一剩余前置**：把专用私钥装到 cpu75（0600）。
建议使用**受限专用密钥**（只允许在节点内执行 `npu-smi`），而不是直接复用人类登录密钥。

## 4. 稳定性实测

连续 5 轮 `ssh → npu-smi info`（间隔 2 s，目标 `172.16.9.20:60622`）：

```
round 1: 8    round 2: 8    round 3: 8    round 4: 8    round 5: 8
```

→ 5/5 成功，均返回 8 卡。**短时稳定**。四节点各采一次均成功（cp0/npu1/npu5/npu6 → 各 8 卡）。

## 4b. cpu75 侧连通性实测

```
cpu75$ ping 172.16.9.20              -> PING OK
cpu75$ /dev/tcp/172.16.9.20/{60622,60722,60822,60922}  -> OPEN / OPEN / OPEN / OPEN
cpu75$ ssh -p 60622 root@172.16.9.20 -> Permission denied (publickey)   ← 仅缺密钥
```

→ **网络层完全通，只差凭据。**

## 5. 风险（必须写进方案）

| 风险 | 说明 | 缓解 |
|---|---|---|
| 🔴 Pod 重建导致 IP:Port 失效 | Pod 名含 ReplicaSet 哈希，NodePort 历史上出现过 17 个不同端口 | 节点表存「入口列表 + 探测」，失败降级不报假数据 |
| 🔴 密钥扩散 | pull 要求 cpu75 持有节点私钥 | 专用受限密钥 + 只允许 `npu-smi`；或改用节点侧只读 agent |
| 🟠 与既有 push 契约冲突 | `docs/01` §2 明确「pull 是重要鲁棒性决策」的反面 | 建议**并存**：push 保实时，pull 作训练无关时的兜底/补采 |
| 🟠 写路径归因 | pull 来的 hw.sample 由 cpu75 写入，`run_id` 归属需要明确 | 训练中关联 run；无训练时写节点级样本（run_id=NULL 或 sentinel） |
| 🟡 npu-smi 并发 | 与节点内 sidecar 同时跑会抢锁/累积僵尸 | 复用现有 hw 锁语义；pull 侧限频、超时即弃 |
| 🟡 ssh 端口/凭据进库 | token/密钥不得入库入日志 | 沿用红线：密钥只在文件系统 0600，不进 DB/文档/日志 |

## 6. 建议方案（待用户确认）

**A. 并存（推荐）**：保留节点侧 push（训练实时、已验收），新增 cpu75 侧 pull 采集器，
把 cp0/npu1 都纳入，且**训练不跑时也定时采**（满足"不训练时也定时抽取"）。
- 新组件：`trainlive-puller`（cpu75 容器，ssh → npu-smi → 落 hw_samples）
- 节点表新增 `ingress` 字段（IP:Port 列表），支持多入口探测
- 与 push 的去重：`(run_id, node_id, ts_ms)` 附近去重 / 以 pull 源标记 `source='pull'`

**B. 纯 pull**：去掉节点侧 hw 采集，全部由 cpu75 拉。
- 代价：丢弃已验收的 push 路径；训练节点若网络隔离则完全失去硬件数据；
  且与 `docs/01` 的核心鲁棒性决策相悖。**不推荐。**

## 7. 复现命令

```bash
# Pod IP 不可达（cpu75 上）—— 这是初版误判的来源
ssh cpu75 'ping -c1 -W2 10.254.83.213'          # 100% loss

# 172.16.9.20 可达（cpu75 上）
ssh cpu75 'ping -c1 -W2 172.16.9.20'            # OK
ssh cpu75 'for p in 60622 60722 60822 60922; do
  (echo >/dev/tcp/172.16.9.20/$p) 2>/dev/null && echo "$p OPEN"; done'

# 用密钥登入并采卡（Mac 上）—— 端口决定节点
for spec in "60722 cp0" "60622 npu1" "60822 npu5" "60922 npu6"; do set -- $spec
  ssh -p "$1" -i ~/.ssh/id_qwen_transfer06 root@172.16.9.20 \
      "echo -n '$2 '; cat /etc/hostname; npu-smi info | grep -cE '^\| [0-9]+ +910'"
done
# 期望：cp0/npu1/npu5/npu6 各 8 卡
```

## 8. 最终结论（B 方案可行性）

| 判据 | 结果 |
|---|---|
| cpu75 → 4 节点网络可达 | ✅ 全部 OPEN |
| 入口地址稳定可用 | ✅ `172.16.9.20` + 4 个端口 |
| 节点身份可区分 | ✅ 端口区分；serial 各不同 |
| npu-smi 可采 | ✅ 各 8 卡，5/5 轮稳定 |
| **唯一缺口** | ⚠️ cpu75 **缺 SSH 私钥**（需把专用密钥落地 cpu75，0600） |
