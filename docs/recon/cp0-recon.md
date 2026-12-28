# CP0 训练侧实机核实报告（task-1）

> 核实人：teammate `cp0-recon`｜核实时间：**2026-10-08 00:31–00:45 (+08)**（= 2026-10-07 16:31–16:45 UTC）
> 方式：经 Mac `ssh CP0 / NPU1 / QWEN6` 执行**只读**命令；`npu-smi` 只读查询；未在 CP0 上创建/修改/删除任何文件，未启停任何进程，未输出任何密码。
> ⚠️ **本次核实中途被外部事件打断**：2026-10-07 16:33 UTC 起 `10.26.15.52` 上所有 TCP 端口（含 60722/60122/60622）变为 `Connection refused`（ICMP 仍通），CP0/NPU1/QWEN6 全部失联，**最后一组命令（CANN/驱动 version.info、`/root/.mlflow_cp0_cred` 权限、pip list、CP0→cpu75 ssh 免密）未能执行**。未核实项见第五节，均为"命令未跑成"，不是"结论不确定"。
> ✅ **2026-10-07 16:48 起端口恢复**，上述未核实项已按第六节清单补测完毕，结果见 **第七章**；其中 §7.1（全卡采样通道）与 §7.2（val loss）推翻了首轮的部分建议，已在第七章给出更新的结论。

---

## 一、结论摘要（10 条）

1. **CP0 / NPU1 / QWEN6 是三台不同的物理机**，不是同一台机器的多个容器：三者 `boot_id`、DMI `product_serial`、`uptime` 全不同（…000004 / …000003 / …000001）。但三者 PCIe bus-id 完全一致（`0000:C1/C2/81/82/01/02/41/42:00.0`），这是因为它们是**同型号 KunLun G5680 V2（主板 IT21SK4E）**、槽位布线相同 —— **bus-id 不能当设备唯一标识**。
2. 训练跑在 **Kubernetes Pod** 里（`/proc/1/cgroup` 显示 `kubepods.slice/cri-containerd-*.scope`），Pod 名形如 `mindspeed-cp0-d86b8797c-qkqqc`（含 ReplicaSet 哈希）→ **Pod 名会随重建而变，不能作为节点主键**。`/etc/machine-id` 在 CP0 与 NPU1 上**完全相同**（镜像烘焙值 `1315879fc6504e6a9eae7da4b7bfe7dd`）→ **也不能作为节点主键**。可靠兜底：`cat /sys/class/dmi/id/product_serial`（本次三台互不相同，且不在 Pod 命名空间内）。
3. **卡数不是常数**：CP0 8×910B4、NPU1 8×910B4、**QWEN6 只有 4 张**（`/dev/davinci3..6`）→ 平台 schema 必须支持变长设备列表，UI 不得硬编码 8 卡。
4. **NPU 采集通道只有 `npu-smi`，且必须 root**（`su nobody` 执行报 `dcmi module initialize failed. ret is -8005`）。版本 25.5.1；`npu-smi info` 全 8 卡表 **1.223 s**；`-t usages -i N` 逐卡 8 次 **6.152 s**；`-t common -i N` 逐卡 8 次 **4.895 s**。
5. **采样间隔建议**：要"逐卡全字段"（Aicore/Aivector/HBM%/HBM BW/NPU Util/Ctrlcpu…）成本 ~0.77 s/卡，8 卡一轮 ≈ **6.2 s** → **最小间隔 15 s**（沿用现有 `--npu-interval 15`），10 s 已偏激进；若只要功耗/温度/AICore%/HBM 用量，用一次 `npu-smi info`（1.2 s）即可，可支撑 **5 s** 间隔。
6. **`/home` 是 NFS**：`172.16.8.100:/AI_space/ai-storage/ai-prod/platform/hzl_train/home-train-cp0`（40 TB，已用 32 TB，余 **8.9 TB**）。**CP0 没有挂载 `/share`**（`ls /share` → No such file or directory），与 cpu75 的 `172.16.8.211:/openclaw_share` **不是同一份存储** → **归档必须跨机搬运，不能原地搬迁**。
7. **CP0 容器内没有 `rsync`**（只有 `scp`/`ssh`/`curl`/`wget`），也没有 `ping`、没有 `hostname` 命令；`/dev/shm` 只有 **64 MB** → 客户端必须纯标准库、缓冲队列落磁盘、传输用 curl/scp。
8. **网络到 cpu75 极好**：CP0 内 `curl -sk https://172.16.12.75:15000/health` → **HTTP 200，total 9.7 ms**（connect 0.29 ms / TLS 6.2 ms），第二次 9.1 ms → **可直接走 REST 上报，无需本地中转**。
9. **checkpoint 是硬链接去重的 33 GB 量级目录**：单个 `iter_0000809` = **33 GB / 137 文件 / 单文件最大 274 MB**（128 个 `__{rank}_{shard}.distcp` + `.metadata` 6 MB + `extra_state/`），且 `.distcp` 文件**硬链接数为 2**（跨 iteration 复用同一批 inode）→ **归档若不做硬链接感知，会把 295 GB 膨胀成数 TB**。
10. **时间**：CP0 容器时区为 **UTC**（`date -Is` → `2026-10-07T16:31:03+00:00`），与 Mac/cpu75 的同一时刻（`+08:00`）**差 ≤ ~2 s**；cpu75 侧 chrony 已同步（stratum 3，0.18 ms slow），Mac 与 cpu75 epoch **完全相等**（1791391047）。

---

## 二、多节点拓扑（Lead 追加要求）

### 2.1 已知节点清单（本次实测）

| 别名 | 入口 | 容器内 hostname | 卡数 | DMI product_serial | boot_id（前 8 位） | uptime |
|---|---|---|---|---|---|---|
| `CP0` | 10.26.15.52:**60722** (root) | `mindspeed-cp0-d86b8797c-qkqqc` | 8×910B4 | `210619JSKUX2RB000004` | `811d4e24` | 17764195 s（≈205.6 d） |
| `NPU1` | 10.26.15.52:**60622** (root) | `mindspeed-npu1-66fdb7cf8c-grpws` | 8×910B4 | `210619JSKUX2RB000003` | `36ffae60` | 17933301 s（≈207.5 d） |
| `QWEN6`/`qwen6` | 10.26.15.52:**60122** (root/liangzhu) | `qwen3-transfer-lz-66979f585f-cpj8r` | **4**×910B4 | `210619JSKUX2RB000001` ⚠️首轮误记为 JSK**W**，2026-10-08 三次复测更正（§7.7） | `59bcc861` | 17933300 s |
| （新发现）**npu6** | 10.26.15.52:**60922** | `mindspeed-npu6-7df99d796d-j4rhz` | 未核实 | `210619JSK**W**X2RB000001`（=与 QWEN6 同批次号段，但不同机器） | 未核实 | 未核实 |

命令（每台各跑一遍）：

```bash
ssh <ALIAS> 'cat /proc/sys/kernel/hostname; cat /proc/sys/kernel/random/boot_id; cat /proc/uptime; \
             cat /sys/class/dmi/id/product_serial; cat /sys/class/dmi/id/product_name; cat /etc/machine-id'
```

输出（CP0 / NPU1 / QWEN6）：

```
CP0   : mindspeed-cp0-d86b8797c-qkqqc    boot=811d4e24-…  up=17764195.52   serial=210619JSKUX2RB000004
        product=KunLun G5680 V2  board=IT21SK4E  machine-id=1315879fc6504e6a9eae7da4b7bfe7dd
NPU1  : mindspeed-npu1-66fdb7cf8c-grpws  boot=36ffae60-…  up=17933301.71   serial=210619JSKUX2RB000003
        product=KunLun G5680 V2  board=IT21SK4E  machine-id=1315879fc6504e6a9eae7da4b7bfe7dd
QWEN6 : qwen3-transfer-lz-66979f585f-cpj8r boot=59bcc861-… up=17933300.36  serial=210619JSKWX2RB000001
        product=KunLun G5680 V2  board=IT21SK4E  machine-id=1337c16277ca4a0e91c4cc682ee0a7d0
```

**判定依据与反驳**：
- 若三者是同一台机器的不同容器，则它们**共享内核** → `boot_id` 必须相同、`uptime` 必须相同。实测三者 boot_id 全不同、uptime 差 17 万秒 → **不同内核 = 不同物理机**。
- `product_serial` 也可独立佐证：000004 / 000003 / 000001 互不相同。
- **反直觉点（易误判）**：三者 8 卡 bus-id 逐卡完全一致（如 `npu-smi info -t board -i 0` 都是 `0000:C1:00.0`）。这正是"同型号机器、同槽位布线"的必然结果，**不能据此认为共享同一批卡**。逐卡序列号互不相同（如 NPU0：CP0=`10259C031676` vs NPU1=`10259C031753`），才是设备身份。

### 2.2 是否共享同一批物理 NPU —— **不共享**

- 逐卡 **Serial Number 两两不同**（CP0 8 张 vs NPU1 8 张，16 个序列号无一相同）：
  `CP0: 10259C031676 / 31978 / 31680 / 32020 / 31721 / 31995 / 32060 / 31775`
  `NPU1: 10259C031753 / 31757 / 31716 / 31993 / 31779 / 31986 / 31725 / 32037`
- QWEN6 只暴露 4 张（`/dev/davinci3,4,5,6`），bus-id 为 `82/01/02/41`，恰是 CP0/npu-smi 序列里 idx3–6 的那几块 —— 但**序列号未核实**（该命令在中断前未执行）。
- 结论：**平台必须"每节点各自采集"**；但在"卡身份"层面建议用 **(节点 product_serial, 卡 Serial Number)** 组合键，而不是 (bus-id) 或 (npu index)。

### 2.3 节点标识的可用性（Lead 追加问题 3）

| 候选 | 可读性 | 稳定性 | 结论 |
|---|---|---|---|
| `env` 里的 node/pod 变量 | **未核实**（命令未跑成） | — | 待补 |
| `hostname` 命令 | ❌ 不存在（`bash: hostname: command not found`） | — | 不可用 |
| `/etc/hostname` | ✅ | Pod 名，重建即变 | 仅作日志参考 |
| `/proc/sys/kernel/hostname` | ✅（CP0 可读） | 同上 | 仅作日志参考 |
| `/etc/machine-id` | ✅ | ❌ CP0 与 NPU1 **相同** | **禁止使用**（会导致两节点撞键） |
| `/sys/class/dmi/id/product_serial` | ✅ 可读（Pod 内未被屏蔽） | ✅ 物理机级、不随 Pod 变 | **推荐作为兜底自动探测值** |
| `/proc/sys/kernel/random/boot_id` | ✅ | 每次重启/换机即变 | 作为"运行实例 ID"，不做节点主键 |
| Pod IP（`10.254.x.x/32`） | ✅ | 重建即变 | 仅用于排障 |
| 显式配置 `NODE_ID` | — | ✅ 最稳 | **推荐为主键**，自动探测做兜底并记录冲突告警 |

**建议机制**：`node_id = 显式配置值（如 cp0 / npu1）`；同时上报 `dmi_serial`、`boot_id`、`hostname`、`pod_ip` 作为佐证字段；平台侧对"同一 dmi_serial 出现两个 node_id"或"同一 node_id 换了 dmi_serial"给出告警。

### 2.4 Pod / 网络形态

```
eth0@if1051  UP  10.254.83.213/32 fe80::…/64      # Calico Pod 网段
default via 169.254.1.1 dev eth0                    # 典型 Calico 网关
tunl0@NONE   DOWN                                   # Calico IPIP
/etc/hosts: "# Kubernetes-managed hosts file."  +  10.254.83.213 <pod-name>
/proc/1/cgroup: 12:memory:/kubepods.slice/kubepods-pod<UID>.slice/cri-containerd-<cid>.scope
```

- SSH 入口 `10.26.15.52:<port>` 是**宿主机 NodePort/端口映射**（宿主 SSH 未直接暴露），端口与 Pod 绑定关系**会变**：本次核实中途 60722 先 refused，随后 60122/60622 一并 refused。
- `~/.ssh/known_hosts` 中 `10.26.15.52` 历史出现过：`1978, 2194, 25896, 34445, 36033, 40125, 44879, 47961, 48006, 48312, 49045, 60122, 60138, 60622, 60722, 60922, 61924` + 22 → **说明入口端口历史上反复变化，同 IP 下可能对应多台不同物理机**。
- `/etc/hosts` 内**没有任何其它节点线索**（只有 localhost + 自身 Pod 名）→ 集群拓扑无法从容器内发现，**平台的多节点列表最好由服务端配置/注册制维护，而不是靠节点自发现**。

---

## 三、逐项实测证据

### 3.1 访问方式与硬件

```bash
ssh -o ConnectTimeout=15 CP0 'uname -a; cat /etc/os-release; lscpu; free -h; python3 -V; uptime'
```

关键输出：

```
Linux mindspeed-cp0-d86b8797c-qkqqc 5.10.0-278.0.0.181.u183.fos23.aarch64 #1 SMP Thu Sep 11 12:41:43 UTC 2025 aarch64
NAME="openEuler"  VERSION="24.03 (LTS-SP3)"
CPU(s): 192   Model name: Kunpeng-920   Core(s) per cluster: 48   Cluster(s): 4   1 thread/core   max 2600 MHz
Mem: 1.0Ti total, 76Gi used, 308Gi free, 929Gi available   Swap: 0B
Python 3.11.15   (/opt/conda/bin/python3)
 16:31:09 up 205 days, 14:28,  0 user,  load average: 39.97, 37.16, 35.64
```

- CANN 版本：**未核实**（`/usr/local/Ascend/cann-9.1.0/version.info` 命令未跑成）。仅从 `which` 失败时回显的 `PATH` 可**推断**为 **CANN 9.1.0**（`/usr/local/Ascend/cann-9.1.0/bin`、`/usr/local/Ascend/nnal/atb/latest/atb/cxx_abi_1/bin`）。
- 驱动版本：**未核实**。`npu-smi info -t board` 显示 `Software Version: 25.5.1`、`Firmware Version: 7.8.0.6.201`。
- 工具可用性：**无** `hostname` / `ping` / `rsync`；**有** `ssh`(`/usr/bin/ssh`) / `scp` / `curl` / `wget`；`npu-smi` 在 `/usr/local/bin/npu-smi`（`-r-xr-xr-x root root`，由 `/dev/mapper/fusionos-root` 只读挂入）。
- `/usr/local/Ascend/driver/lib64`、`/usr/local/dcmi`、`/var/queue_schedule` 均为宿主只读 bind mount。

### 3.2 NPU 采集通道

**8 卡总览（`npu-smi info`，整表耗时 1.223 s）**：每张卡占**两行**，第二行首列是 **Chip ID（本机恒为 0）而非 NPU 号**（这正是 2026-10-05 那次"8 卡塌缩到 npu/0"的 bug 根因）：

```
+---------------------------+---------------+----------------------------------------------------+
| NPU   Name                | Health        | Power(W)    Temp(C)           Hugepages-Usage(page)|
| Chip                      | Bus-Id        | AICore(%)   Memory-Usage(MB)  HBM-Usage(MB)        |
+===========================+===============+====================================================+
| 0     910B4               | OK            | 86.5        44                0    / 0             |
| 0                         | 0000:C1:00.0  | 0           0    / 0          2878 / 32768         |
...
| 7     910B4               | OK            | 80.1        47                0    / 0             |
| 0                         | 0000:42:00.0  | 0           0    / 0          2874 / 32768         |
...
| No running processes found in NPU 0 …   （8 段，均无进程）
```

**`-t usages -i 0`（逐卡全字段；NPU0 空闲时）**：

```
DDR Capacity(MB):0   DDR Usage Rate(%):0   DDR Hugepages Total(page):0   DDR Hugepages Usage Rate(%):0
HBM Capacity(MB):32768          HBM Usage Rate(%):8
Aicore Usage Rate(%):0          Aivector Usage Rate(%):0     Aicpu Usage Rate(%):0
Ctrlcpu Usage Rate(%):15        DDR Bandwidth Usage Rate(%):0
HBM Bandwidth Usage Rate(%):0   NPU Utilization(%):0         Aicube Usage Rate(%):0
Chip ID:0
```

即 **15 个字段**（含 DDR 相关 4 项、HBM 2 项、算力 4 项、带宽 2 项、Ctrlcpu、NPU Utilization、Chip ID）。

**`-t common -i 0`**（静态 + 动态混合；NPU0）：

```
Memory Usage Rate(%):0     HBM Usage Rate(%):8    Aicore Usage Rate(%):0
Aicore Freq(MHZ):1650      ← 静态   Aicore curFreq(MHZ):800   ← 动态
Aicore Count:20            ← 静态   Temperature(C):44   NPU Real-time Power(W):86.6
Chip Name:mcu  Temperature(C):25   （MCU 子芯片）
```

**`-t board -i 0` 的静态字段**（适合做"系统配置快照"只采一次）：

```
NPU ID:0  Product Name:IT21HMDC_B2X  Model:NA  Manufacturer:Huawei  Serial Number:10259C031676
Software Version:25.5.1  Firmware Version:7.8.0.6.201  Compatibility:OK
Board ID:0x67  PCB ID:A  BOM ID:1  PCIe Bus Info:0000:C1:00.0  Slot ID:0
Class ID:NA  PCI Vendor ID:0x19E5  PCI Device ID:0xD802
Subsystem Vendor ID:0x19E5  Subsystem Device ID:0x3002  Chip Count:1
```

**其它可用子命令与样例字段**：

| 命令 | 实测字段样例 |
|---|---|
| `-t health -i 0` | `Health: OK`（chip 0）；`Health: OK / Chip Name: MCU` |
| `-t temp -i 0` | `NPU Temperature (C): 44`；MCU `LM75A_TE: 25`、`LM75B_TE: 27` |
| `-t power -i 0` | `NPU Real-time Power(W): 86.5` |
| `-t memory -i 0` | `DDR Capacity:0 / DDR Clock:0 / HBM Capacity(MB):32768 / HBM Clock Speed(MHz):1600 / HBM Temperature(C):44 / HBM Manufacturer ID:0x56` |
| `-t version` | ❌ 不存在（报 `Error parameter of -t`）；版本用 `npu-smi -v` |

`npu-smi info -h` 完整类型清单（**含本场景有用项**）：
`board, flash, memory, usages, sensors, temp, power, volt, mac-addr, common, health, product, ecc, ip, sys-time, i2c_check, work-mode, …, topo, hccs, hccs-bw, cpu-num-cfg, first-power-on-date, proc-mem, phyid-remap, …`
→ 值得后续补采：**`-t topo` 与 `-t hccs`**（HCCS 互联拓扑，多机/多卡训练的可视化素材）、**`-t sys-time`**（NPU 侧时间，可做时钟校验）、`-t first-power-on-date`、`-t proc-mem`。

**耗时（同一台 CP0，实测）**：

```bash
time npu-smi info                       # real 1.223s   （全 8 卡总览，一次调用）
time (for i in 0..7; do npu-smi info -t usages -i $i; done)   # real 6.152s  （≈0.77s/卡）
time (for i in 0..7; do npu-smi info -t common -i $i; done)   # real 4.895s  （≈0.61s/卡）
```

**权限**：`su -s /bin/sh nobody -c "npu-smi info -t usages -i 0"` →

```
DrvMngGetConsoleLogLevel failed. (ret=4)
dcmi module initialize failed. ret is -8005
```

→ **必须 root**（或具备 `/dev/davinci*`/`/dev/davinci_manager` 访问权的用户；容器内 davinci 节点属主为 `1000:1000`，NPU1 上为 `npu:npu`）。

> ⚠️ **待补测量（Lead 追加问题 2）**：`npu-smi info -t usages`（**不带 `-i N`**）能否一次返回全部 8 卡、耗时多少 —— **因端口中断未执行**。从 `-h` 的选项看 `-i %d Card ID` 是可选的，**很可能可以一次返回全部卡**；若成立，8 卡全字段采样可从 6.2 s 降到 ~1 s 级，采样间隔可放宽到 5 s。这是**对采样策略影响最大的一条未核实项，建议优先补测**（命令：`time npu-smi info -t usages` 与 `time npu-smi info -t common`）。

### 3.3 训练日志格式（真实样例）

**位置与命名**：`/home/finetune_qwen3_6_35B/MindSpeed-MM/logs/train_YYYYMMDD_HHMMSS.log`，由启动脚本 `torchrun … 2>&1 | tee logs/train_${logfile}.log` 生成（`logfile=$(date +%Y%m%d)_$(date +%H%M%S)`）。

当前 `logs/` 内容：`train_20260906_173350.log`、`train_20260907_*`（约 20 个，180–290 KB）、`train_20261005_022122.log`（178 KB，**OOM 失败**）、`train_20261005_024506.log`（0 B）、`train_20261005_031426.log`（**成功跑完 30 iter**）、`mlflow_trace_20261005_160650.log`（413 B）。目录合计 5.1 MB。

**① iteration 行（原文，Rank 0）**：

```
[Rank 0 | Local Rank 0] 2026-10-05 03:18:19,759 INFO [mindspeed_mm.fsdp.train.train_engine:48] =>  [2026-10-05 03:18:19] iteration        1/      30 | consumed samples:            8 | elapsed time per iteration (ms): 55721.0 | learning rate: 0.000000E+00 | global batch size:     8 | loss: 1.141715E+00 | grad norm: 71.416 |
[Rank 0 | Local Rank 0] 2026-10-05 03:49:14,894 INFO [mindspeed_mm.fsdp.train.train_engine:48] =>  [2026-10-05 03:49:14] iteration       30/      30 | consumed samples:          240 | elapsed time per iteration (ms): 44020.4 | learning rate: 3.380821E-08 | global batch size:     8 | loss: 1.637468E-02 | grad norm: 3.324 |
```

字段：`iteration i/N`、`consumed samples`、`elapsed time per iteration (ms)`、`learning rate`（科学计数）、`global batch size`、`loss`（科学计数）、`grad norm`。**单行可正则一次取全所有指标**。
（`mindspeed_mm.fsdp.train.train_engine:48` 是固定模块，可用于精确匹配；本次未核实是否只有 Rank 0 打印 iteration 行 —— 见第五节。）

**② checkpoint 保存行（原文）**：

```
[Rank 0 | Local Rank 0] 2026-10-05 03:51:35,720 INFO [mindspeed_mm.fsdp.checkpoint.dcp_checkpointer:48] => Saved checkpoint to ./save_path/iter_0000030
```

**③ 训练结束行**：**成功结束没有任何哨兵行**（上例最后一条日志就是 iteration 30 行，随后才是 `Saved checkpoint …`；脚本只在 torchrun 退出后打印 `EXIT_CODE=$?` / `TRAIN_LOG=…`，而这两行是脚本 echo，不进 `tee` 的日志文件）。**失败**才有明确标记：

```
mindspeed_mm/fsdp/train/trainer.py FAILED
------------------------------------------------------------
Failures:
  <NO_OTHER_FAILURES>
------------------------------------------------------------
Root Cause (first observed failure):
[0]:
  time      : 2026-10-05_02:25:55
  host      : mindspeed-cp0-d86b8797c-qkqqc
  rank      : 1 (local_rank: 1)
  exitcode  : 1 (pid: 1141)
============================================================
[ERROR] 2026-10-05-02:26:31 (PID:1059, Device:-1, RankID:-1) ERR99999 UNKNOWN applicaiton exception
```

**④ validation loss 行**：在抽查的这几份日志中**未出现** `validation` / `val loss` 形式的指标行（`mindspeed_mm.fsdp.train.train_engine` 只在 iteration 行输出）；配置里存在 `data.val_dataset_param.*`，因此 **val 是否打印、以什么格式打印，本次未核实**（`--val-interval` 相关行为待补）。**设计上不能假设有 val 行**，必须有"无 val 数据"的降级路径。

**⑤ 噪声**：日志开头会有大量重复告警（每个 rank 一遍），例如 `The \`adamw_swap\` optimizer may result in training performance degradation.` × 8+ 行、`torch/distributed/run.py` 的 `W1005 …` 行、`[INFO] Starting configuration loading...`、以及**整个 YAML 配置被打印进日志**（含 `save_path: ./profiling`、`save: ./save_path`、`save_interval: 10`、`ckpt_manager: dcp`、`no_save_optim: True`、`no_save_rng: True`、`save_format: dcp`、`load: ./ckpt/hf_path/Qwen3.6-35B-A3B` 等）。→ 解析器要跳过这些；YAML 段落同时**是很好的 run 配置快照来源**（可直接抽 `save_interval`/`train_iters`/`global_batch_size`）。

### 3.4 checkpoint / 模型产物

**发现 4 处 `save_path`**：

```bash
find / -maxdepth 5 -type d -name save_path
→ /home/finetune_qwen3_6_35B_4x/save_path          ← 真实长训练产物（chemcot）
  /home/huanghl_sft/save_path                      ← 他人工程
  /home/liangzhu/finetune_qwen3_6_35B_1002/MindSpeed-MM/save_path
  /workspace/MindSpeed-MM/save_path
```

（`/home/finetune_qwen3_6_35B/MindSpeed-MM/save_path` 目前**不存在** —— 验证性短跑后已清理。）

**单次 checkpoint 实际结构**（`/home/finetune_qwen3_6_35B_4x/save_path/chemcot/iter_0000809/`）：

```
du -sh  → 33G            文件数 → 137
-rw-r--r-- 2 …        5,966,077  .metadata
-rw-r--r-- 2 …      274,350,256  __0_0.distcp
-rw-r--r-- 2 …      274,371,859  __0_1.distcp
…                                （__.distcp 共 128 个：__{0..7}_{0..15}）
-rw-r--r-- 2 …      274,437,072  __7_14.distcp   ← 单文件最大 ≈ 274 MB
drwxr-xr-x  …                  extra_state/
```

- **文件大小极均匀**（274.34–274.44 MB）→ 是 DCP（`torch.distributed.checkpoint`）分片，shard 数固定。
- **硬链接数 = 2**：`.distcp` 文件在相邻 iteration 目录间**共享 inode**。`du -sh chemcot/` = **295 G** 而"10 个 checkpoint × 33 G = 330 G"→ 去重生效。
- 单文件用 `-printf` 排序确认最大 274,437,072 B；`.metadata` 5.97 MB（模型分片索引，重建 HF 格式必需）。
- `save_path/` 合计 **360 G**；NFS 余量 8.9 T → 按每 100 iter 一个 ckpt 计，**约可再存 25 个 ckpt**。
- **HF 格式导出确实存在**：`/home/finetune_qwen3_6_35B/work/eval/hf_ft_809`（HF 格式）与 `dcp_merged_809`（DCP 合并态）；基座模型在 `/home/finetune_qwen3_6_35B/MindSpeed-MM/ckpt/hf_path/Qwen3.6-35B-A3B`。

> ⚠️ 与工作区既有文档的**数值差异**：`mlflow-cp0-trace/README.md` 记的是"131 GB / 137 文件"，本次实测是 **33 GB / 137 文件**。文件数一致、体积差 4 倍，可能来自不同工程的 shard 配置（`_4x` 工程）或不同的 `save_optim` 设置，**未核实差异根因**；平台做容量估算时应以"实测 33 GB/ckpt、137 文件"和"chemcot 295 GB/10 个 ckpt"为准，并把体积做成**从目录实测**而不是配置推算。

### 3.5 存储与归档可行性

```bash
df -h
overlay                                492G   49G  418G  11%  /
172.16.8.100:/AI_space/ai-storage/…/home-train-cp0   40T   32T  8.9T  78%  /home
/dev/mapper/fusionos-root               20G  4.3G   15G  23%  /etc/hosts
/dev/mapper/fusionos-var_lib_containerd 492G   49G  418G  11%  /etc/hostname
shm                                      64M     0   64M   0%  /dev/shm
tmpfs                                   256G   12K  256G   1%  /run/secrets/kubernetes.io/serviceaccount
```

```bash
grep nfs /proc/mounts
172.16.8.100:/AI_space/ai-storage/ai-prod/platform/hzl_train/home-train-cp0 /home nfs4 \
  rw,relatime,vers=4.2,rsize=262144,wsize=262144,namlen=255,hard,proto=tcp,timeo=600,retrans=2,sec=sys, \
  clientaddr=172.16.10.1,local_lock=none,addr=172.16.8.100
```

- **`/share` 不存在**（`ls -ld /share` → `No such file or directory`）→ cpu75 的 `/openclaw_share`（`172.16.8.211:/openclaw_share`）**没有**挂到 CP0。→ **归档只能跨机搬运**（HTTP 上传到平台 / scp），**不能原地搬迁/软链接**。
- 训练产物在 **NFS 172.16.8.100**（不是本地盘）→ 归档读取是"经 NFS 读"，带宽受 NFS + 网卡限制；`/` overlay 只有 418 G 可用，**不能把 33 GB checkpoint 先拷到本地再传**（多份就满）。
- NFS inode：总量 171,798,691,840，已用 10,792,272（1%）→ inode 不是瓶颈。
- **无 `rsync`**（`which rsync` 未命中）；`scp`/`ssh`/`curl`/`wget` 可用。→ 归档实现建议 **HTTP PUT/POST 直传到平台**（可断点/可校验 SHA256），或 `tar czf - <dir> | ssh cpu75 'cat > …'`（tar 保留硬链接），**不要指望 rsync 增量**。
- `/dev/shm` 仅 **64 MB** → 客户端离线缓冲队列**必须落磁盘**（`/home` NFS 或 overlay），并限制队列大小。

**CP0 → cpu75 连通性与时延**：

```bash
curl -sk -o /dev/null -w "http=%{http_code} connect=%{time_connect}s tls=%{time_appconnect}s total=%{time_total}s" \
     --max-time 20 https://172.16.12.75:15000/health
→ http=200 connect=0.000293s tls=0.006202s total=0.009726s     （第二次 total=0.009084s）
```

- **HTTP 200，端到端 ~9–10 ms**（含 TLS 握手 6.2 ms）→ 训练侧直连 cpu75 REST 完全可行，**无需本地中转/离线文件搬运**。
- `ping` 不存在，未测 ICMP（也用不上）。
- **CP0 → cpu75 的 ssh 免密/密码：未核实**（`ssh -o BatchMode=yes root@172.16.12.75` 那条命令在中断前未跑成）。
- 另注意：`mlflow-cp0-trace/README.md` 记录 **`cpu75 → CP0` 直连 scp 曾失败（2026-10-05）**，即方向性可达性不对称：**CP0 → cpu75 通（本次实测 200）**，反向未验证。

### 3.6 时间同步

```bash
ssh CP0   'date -Is'   → 2026-10-07T16:31:03+00:00     # 容器 TZ = UTC
ssh cpu75 'date -Is; date +%s; timedatectl' 
                        → 2026-10-08T00:37:27+08:00 / 1791391047 / Time zone: Asia/Shanghai (CST, +0800)
                          System clock synchronized: yes, NTP service: active
                          chronyc tracking → Stratum 3, System time 0.000184863 s slow, Last offset -0.000058 s
Mac       date +%s      → 1791391047                    # 与 cpu75 同一秒
```

- **CP0 容器时区为 UTC**（`date -Is` 输出 `+00:00`，无 `TZ` 本地化）→ 日志里的 `2026-10-05 03:18:19` 是 **UTC**，对应北京 **11:18**。→ **平台必须显式存 timezone/offset，不能把日志时间当本地时间渲染**。
- CP0 报的 `2026-10-07T16:31:03+00:00` 与 Mac 在 00:31:01(+08) 采样点**同一瞬时**（差 ≈2 s，且命令执行还有延迟）→ **CP0 与 cpu75/Mac 的时钟差 ≤ ~2 s**（弱证据：两次采样非严格同时对时）。cpu75 侧 chrony 已同步，**偏差不大可能是 ms 级**，但要精确值需两台同时 `date +%s.%N` 对减 —— 本次未做。
- 设计含义：时间轴用 UTC 存储 + 客户端上报 `clock_offset_ms`（第一次心跳时用服务端时间校正）即可，无需强依赖 NTP。

### 3.7 现有 mlflow 接入物（CP0 侧文件现状）

`ls -la /home/finetune_qwen3_6_35B/MindSpeed-MM/`：

| 文件 | CP0 实际 | 工作区本地副本 | 结论 |
|---|---|---|---|
| `mlflow_trace.py` | **58,207 B**，Oct 5 17:18 | 21,906 B，Oct 5 14:38 | ❌ **不一致：CP0 版本大 2.7 倍且更新**（本地副本已过期） |
| `mlflow_env.sh` | 1,758 B，Oct 5 05:58 | 1,758 B | 尺寸相同（未做字节 diff，中断前未跑） |
| `finetune_qwen3_6_35B_verify_mlflow.sh` | 3,127 B，Oct 5 06:40 | 3,127 B | 尺寸相同 |
| `smoke_test_cp0.sh` | 4,203 B，Oct 5 05:58 | 4,203 B | 尺寸相同 |
| `logs/mlflow_trace_20261005_160650.log` | 413 B，Oct 5 16:07 | — | CP0 独有（sidecar 运行日志） |
| 原始脚本 `finetune_qwen3_6_35B_verify.sh` | 955 B，**Sep 15 15:25** | — | 未被改动（时间戳保持） |
| `__pycache__/` | Oct 5 17:20 | — | trace.py 被实际 import 过 |

- **`/root/.mlflow_cp0_cred` 的存在与权限：未核实**（命令未跑成）——按 2026-10-05 记录应为 0600 明文密码文件，**本次未读取、未输出任何内容**。
- **`mlflow_trace.py` 的 diff 摘要：未核实**（中断前未执行）。**这条对平台影响较大**：CP0 上跑的是 58 KB 的新版（API 可能与工作区 22 KB 版本不同，工作区 `smoke_test_cp0.sh` 第 6 项调用旧 API `collect_npu_metrics()` 已失败即为佐证），**平台客户端设计前应先取回 CP0 版本**（命令：`scp CP0:/home/finetune_qwen3_6_35B/MindSpeed-MM/mlflow_trace.py ./`）。

**训练脚本里的 sidecar 参数（原文，可直接作为平台 CLI 的参照）**：

```bash
python3 "${SCRIPT_DIR}/mlflow_trace.py" \
    --log "logs/train_${logfile}.log" --config "${config_path}" \
    --script "${SCRIPT_DIR}/$(basename "${BASH_SOURCE[0]}")" \
    --experiment "${MLFLOW_EXPERIMENT_NAME:-cp0-qwen3.6-35b-verify}" \
    --run-name "qwen36-35b-${logfile}" \
    --npu-interval 15 --checkpoint-root ./save_path \
    --finish-grace 1200 --finish-idle-gap 300 \
    > logs/mlflow_trace_${logfile}.log 2>&1 &
```

**训练启动参数**：`torchrun --nproc_per_node 8 --nnodes 1 --node_rank 0 --master_addr localhost --master_port 6000 mindspeed_mm/fsdp/train/trainer.py examples/qwen3_6/qwen3_6_35B_verify_config.yaml`；`MASTER_ADDR=localhost / NNODES=1` → **当前是单机 8 卡，无多机训练线索**。

### 3.8 pip 环境

**未核实**（`python3 -m pip list` 等命令在中断前未执行）。工作区 `AGENTS.md` / `mlflow-cp0-trace/README.md` 记录（2026-10-05，**本次未复核**）：`mlflow 3.16.1` 已装；安装时 `protobuf` 由 7.36.1 降级为 **6.33.6**；`torch 2.7.1+cpu`、`torch_npu 2.7.1.post8`；Python 3.11.15；**无公网 PyPI**（`repo.huaweicloud.com` 超时，pypi/清华/阿里全不可达），只能经 cpu75 中转 wheel 离线安装。→ **强烈支持"纯标准库客户端"设计**（零第三方依赖即零安装风险）。

---

## 四、对平台设计的直接含义

| # | 实测事实 | 设计决策 |
|---|---|---|
| 1 | 三台是**不同物理机**，PCIe bus-id 相同、卡序列号不同（§2.1/2.2） | 多节点各自采集；设备键用 `(节点 dmi_serial, 卡 serial)`，**不要用 bus-id / npu index 当全局唯一键**；`node_id` 显式配置，自动探测 `product_serial` 兜底 |
| 2 | Pod 名含 ReplicaSet 哈希、`/etc/machine-id` 跨节点重复、Pod IP 会变（§2.3） | 节点身份 = **显式配置 + DMI serial 校验**；`boot_id` 作为"运行实例 ID"（区分同节点重跑）；平台对身份冲突告警 |
| 3 | QWEN6 只有 4 卡（§2.1） | schema 用**变长设备数组**（`devices: [{index, serial, …}]`），UI 按实际卡数渲染；聚合指标按 `count` 归一而非固定 8 |
| 4 | `npu-smi info` 1.22 s / 逐卡 usages 8 卡 6.15 s（§3.2） | **两级采样**：快通道（全表 1.2 s，5 s 间隔）采 util/HBM/温度/功耗；慢通道（逐卡 usages，**15 s 间隔**）采 Aicore/Aivector/HBM BW/Ctrlcpu。硬件通道与训练指标**各自独立间隔**（沿用 `--npu-interval 15` 作为默认） |
| 4b | `-t usages`（不带 `-i`）是否一次出全卡 **未核实**（§5） | **补测后可能把 8 卡全字段采样从 6.2 s 降到 ~1 s**，届时采样间隔可降到 5 s；客户端把"采集实现"抽象成一个函数，便于切换 |
| 5 | npu-smi 必须 root（§3.2） | 客户端以 root 运行；**鉴权靠平台 token，不能靠 OS 用户**；多租户隔离在服务端做 |
| 6 | 全 8 卡表**每卡两行**、第 2 行首列是 Chip ID 恒 0（§3.2） | 解析器必须"按顺序配对行 A/行 B"，禁止用第 2 行首列做卡号（这是踩过的真 bug） |
| 7 | 日志：iteration 行单行含全部指标；checkpoint 行独立；**成功结束无哨兵**；失败是 `FAILED`+`ERR99999`（§3.3） | 解析器两条正则（`train_engine` iteration / `dcp_checkpointer` Saved）；**结束判定用"iteration==train_iters 且 ckpt 落盘"或"进程退出/静默超时"**，必须支持 `--finish-grace/--idle-timeout`；无 val 行时 UI 降级 |
| 8 | checkpoint 33 GB / 137 文件 / 单文件 274 MB / **硬链接跨 iter 去重**（§3.4） | **归档策略 = 元数据入库 + 产物原地保留**（写 manifest：iter/路径/总大小/文件数/单文件最大/SHA256 可选）；如必须搬运用 `tar`（保留硬链接）而非 `cp -r`；容量按 `du` 实测而非推算 |
| 9 | `/home` 是 NFS 172.16.8.100，**未挂 `/share`**，**无 rsync**（§3.5） | 归档**走跨机**：HTTP 直传平台（首选）或 `tar | ssh`；**不要设计 rsync 增量同步**；上传前先做"是否值得归档"判定（33 GB/次） |
| 10 | `/dev/shm` 64 MB（§3.5） | 客户端离线缓冲队列落**磁盘**（`/home` NFS 或 overlay），带容量上限与丢弃策略 |
| 11 | CP0→cpu75 200 / 9.7 ms（§3.5） | 直接 REST 上报，批量 POST + gzip；无需本地中转服务；心跳 10–30 s 足够 |
| 12 | 容器 TZ=UTC、日志时间是 UTC、与 cpu75 差 ≤2 s（§3.6） | 存储统一 UTC；上报带 `tz`/`utc_offset`；首包做时钟偏移校正（客户端 `clock_offset_ms`） |
| 13 | 无公网 PyPI + mlflow 安装曾降级 protobuf（§3.8，前次记录） | **客户端纯标准库**（urllib/json/gzip/socket），零安装、零依赖冲突；这是最稳的路线 |
| 14 | 训练产物是**真实长跑**（chemcot 809 iter / 295 GB，§3.4） | 平台第一版可直接拿这批数据做真实渲染验证，不必只靠短跑冒烟 |

### 归档路径可行性（针对"CP0 是否挂 /share"）

- **不可原地搬迁**：CP0 未挂 `/share`，与 cpu75 的 `/openclaw_share` 是两台不同 NFS 服务器（172.16.8.100 vs 172.16.8.211）。
- **推荐**：平台提供 `POST /artifacts`（分片上传 + 断点续传 + 落 `mlflow-data/artifacts` 同级的归档根），训练侧从 NFS 读取并推送到 `https://172.16.12.75:<port>`；对 33 GB 单 ckpt 按文件粒度（137 个文件、单个 ≤274 MB）并发上传，失败可逐文件重试 —— **正好契合 DCP 的天然分片结构**。
- **次选**：在 cp0 侧生成 manifest（`find -printf` 清单 + `sha256sum`），只把 manifest 传平台，产物留在 NFS 并登记"物理位置"，平台 UI 展示"可归档/已登记"状态。
- **不推荐**：`scp -r` 整目录（无增量、断点、校验，且会丢失硬链接语义导致体积放大）。

---

## 五、未能核实项与原因

**中断事件**：2026-10-07 16:33 UTC 起，`10.26.15.52` 全部 TCP 端口 `Connection refused`（ICMP 仍通，6 ms / 0% 丢包）；CP0 先失联，约 2 分钟后 NPU1/QWEN6 一并失联。`cpu75` 的 22/15000 全程正常。推测为 k8s NodePort/端口转发侧的重调度或对端限流（该 IP 是宿主入口，Pod 已证明分布在不同物理机）。已按 Lead 指示停止端口扫描、改为低频 ssh 重试（共 6 次，跨约 15 分钟，均 refused），并转入收尾。

| # | 未核实项 | 原因 | 补测命令（端口恢复后） |
|---|---|---|---|
| 1 | CANN / 驱动精确版本 | 命令发出时端口已 refused | `cat /usr/local/Ascend/cann-9.1.0/version.info; cat /usr/local/Ascend/driver/version.info` |
| 2 | **`npu-smi info -t usages`（不带 `-i`）能否一次返回 8 卡、耗时**（影响采样策略最大） | 同上 | `time npu-smi info -t usages; time npu-smi info -t common` |
| 3 | pip 包清单（requests/urllib3/protobuf/torch/torch_npu）与 pip 源可达性 | 同上 | `python3 -m pip list 2>/dev/null \| grep -iE "requests\|urllib3\|protobuf\|torch"` |
| 4 | `/root/.mlflow_cp0_cred` 存在与权限 | 同上 | `ls -l /root/.mlflow_cp0_cred`（**只看权限，不读内容**） |
| 5 | CP0 上 `mlflow_trace.py`(58 KB) 与工作区(22 KB) 的 diff | 同上 | `scp CP0:/home/finetune_qwen3_6_35B/MindSpeed-MM/mlflow_trace.py /tmp/ && diff /tmp/mlflow_trace.py /Users/zliang/training-live/mlflow-cp0-trace/mlflow_trace.py` |
| 6 | CP0 → cpu75 的 ssh 是否免密 | 同上 | `ssh -o BatchMode=yes -o ConnectTimeout=10 root@172.16.12.75 'echo OK'` |
| 7 | 环境变量里的 node/pod/rank 标识 | 同上 | `env \| grep -iE 'node\|pod\|host\|rank\|npu'` |
| 8 | validation loss 行的真实格式（是否存在/regex） | 抽查日志中未出现；需查带 val 的配置或跑一次带 val 的短跑 | `grep -rniE "val.*loss\|validation" logs/*.log \| head` |
| 9 | iteration 行是否仅 Rank 0 打印（影响"8 rank 去重"实现） | 只抽查了 head/tail 几行 | `grep -cE "^\|.*Local Rank [1-7]\|.*iteration" logs/train_20261005_031426.log` |
| 10 | CP0 与 cpu75 的**精确**时钟差（本次仅弱证据 ≤2 s） | 需两台同时取时 | `ssh CP0 'date +%s.%N'` 与 `ssh cpu75 'date +%s.%N'` 同时执行 |
| 11 | npu6（60922）节点的卡数/序列号/uptime | 只做了 hostname + DMI 一次探测，随后端口失联 | 同 §2.1 命令 |
| 12 | QWEN6 4 卡与 CP0 卡 3–6 是否同一批物理设备 | bus-id 相同但**未取 QWEN6 卡序列号**；已判定"同机不同 pod"不成立（boot_id 不同），但 QWEN6 的 4 卡身份待逐卡序列号确认 | `for i in 3 4 5 6; do npu-smi info -t board -i $i \| grep -E "Serial\|PCIe"; done` |
| 13 | `-t topo` / `-t hccs` / `-t sys-time` 的输出（多卡互联拓扑，可视化素材） | 未执行 | `npu-smi info -t topo; npu-smi info -t hccs -i 0` |
| 14 | 50 系/其它 NPU 节点是否还有更多（除已发现 4 个） | 按 Lead 指示停止扫描，未再枚举端口 | 由 Lead/管理员从集群侧给出节点清单更可靠 |

---

## 六、节点恢复后的补测清单（可逐条执行）

> 前置：`ssh -o ConnectTimeout=10 CP0 'echo OK'` 能通（恢复判据由 Lead 统一安排重试，本报告不再探测）。
> 每条独立可跑，输出直接回填本报告第五节对应编号。**全部只读**。

**A. 版本与静态配置（对应未核实 #1）**

```bash
ssh -o ConnectTimeout=15 CP0 'cat /usr/local/Ascend/cann-9.1.0/version.info 2>/dev/null; \
  ls /usr/local/Ascend/; cat /usr/local/Ascend/driver/version.info 2>/dev/null; \
  ls /usr/local/Ascend/nnal/'
```

**B. 采集通道关键测量（对应未核实 #2，优先级最高）**

```bash
# B1 不带 -i 能否一次出 8 卡？分别计时
ssh -o ConnectTimeout=15 CP0 'time npu-smi info -t usages; echo "=== 行数/卡数 ==="; npu-smi info -t usages | grep -cE "NPU ID"'
ssh -o ConnectTimeout=15 CP0 'time npu-smi info -t common'
# B2 单卡对照
ssh -o ConnectTimeout=15 CP0 'time npu-smi info -t usages -i 0'
# B3 静态字段只采一次的组合（系统配置快照用）
ssh -o ConnectTimeout=15 CP0 'npu-smi -v; npu-smi info -t product -i 0; npu-smi info -t board -i 0'
# B4 额外可用通道（可视化素材）
ssh -o ConnectTimeout=15 CP0 'npu-smi info -t topo; npu-smi info -t hccs -i 0; npu-smi info -t sys-time'
```

**C. 训练日志格式补测（对应未核实 #8/#9）**

```bash
ssh -o ConnectTimeout=15 CP0 'cd /home/finetune_qwen3_6_35B/MindSpeed-MM && \
  echo "--- 是否只有 Rank 0 打 iteration ---"; \
  grep -cE "Local Rank [1-7]\].*iteration +[0-9]+" logs/train_20261005_031426.log; \
  echo "--- val/validation 行 ---"; \
  grep -rniE "val.*loss|validation" logs/*.log | grep -viE "val_dataset|config|param" | head -10; \
  echo "--- 所有 iteration 行样式去重（前 2 行） ---"; \
  grep -hoE "iteration +[0-9]+/ +[0-9]+" logs/*.log | head -2'
```

**D. pip 环境（对应未核实 #3）**

```bash
ssh -o ConnectTimeout=15 CP0 'python3 -V; python3 -m pip --version; \
  python3 -m pip list 2>/dev/null | grep -iE "^(mlflow|requests|urllib3|protobuf|torch|torch-npu|torch_npu|numpy|pyarrow|opentelemetry) "; \
  echo "--- pip 源连通性（只测，不装） ---"; \
  python3 -m pip config list 2>/dev/null; \
  curl -s -o /dev/null -w "huaweicloud=%{http_code}\n" --max-time 8 https://repo.huaweicloud.com/repository/pypi/simple/'
```

**E. 凭据文件（对应未核实 #4 —— 只看权限，禁读内容）**

```bash
ssh -o ConnectTimeout=15 CP0 'ls -l /root/.mlflow_cp0_cred 2>&1; \
  ls -l /root/mlflow_ca.crt 2>&1; \
  ls -l /etc/pki/ca-trust/source/anchors/ 2>&1 | head'
```

**F. mlflow 接入物版本对齐（对应未核实 #5）**

```bash
scp -o ConnectTimeout=15 CP0:/home/finetune_qwen3_6_35B/MindSpeed-MM/mlflow_trace.py /tmp/cp0_mlflow_trace.py
wc -c /tmp/cp0_mlflow_trace.py
diff /tmp/cp0_mlflow_trace.py /Users/zliang/training-live/mlflow-cp0-trace/mlflow_trace.py | head -60
ssh -o ConnectTimeout=15 CP0 'cd /home/finetune_qwen3_6_35B/MindSpeed-MM && \
  for f in mlflow_env.sh finetune_qwen3_6_35B_verify_mlflow.sh smoke_test_cp0.sh; do md5sum $f; done'
md5 -q /Users/zliang/training-live/mlflow-cp0-trace/mlflow_env.sh \
      /Users/zliang/training-live/mlflow-cp0-trace/finetune_qwen3_6_35B_verify_mlflow.sh \
      /Users/zliang/training-live/mlflow-cp0-trace/smoke_test_cp0.sh
```

**G. 网络与时间（对应未核实 #6/#10）**

```bash
ssh -o ConnectTimeout=15 CP0 'curl -sk -o /dev/null -w "health=%{http_code} total=%{time_total}s\n" --max-time 20 https://172.16.12.75:15000/health; \
  ssh -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=no root@172.16.12.75 "echo CPU75_SSH_OK; date -Is" 2>&1 | head -3'
# 精确时钟差（两条在同一行里背靠背执行，误差 <1s）
ssh -o ConnectTimeout=15 CP0 'date +%s.%N' ; ssh -o ConnectTimeout=15 cpu75 'date +%s.%N'
```

**H. 节点身份与多节点拓扑补全（对应未核实 #7/#11/#12）**

```bash
# H1 环境变量里有什么稳定标识
ssh -o ConnectTimeout=15 CP0 'env | grep -iE "node|pod|host|rank|npu|job|task" | sort'
# H2 QWEN6 的 4 张卡逐卡序列号（判断是否与 CP0 卡 3-6 同批）
ssh -o ConnectTimeout=15 QWEN6 'for i in 3 4 5 6; do printf "NPU%s " $i; npu-smi info -t board -i $i | grep -E "Serial Number|PCIe Bus" | tr -s " " | tr "\n" " "; echo; done; \
  cat /proc/sys/kernel/random/boot_id; cat /sys/class/dmi/id/product_serial'
# H3 第 4 台 npu6 节点（60922，若仍可连）
ssh -o ConnectTimeout=15 -p 60922 -i ~/.ssh/id_qwen_transfer06 root@10.26.15.52 \
  'cat /proc/sys/kernel/hostname; npu-smi info | grep -cE "^\| [0-9]+ +910"; \
   cat /proc/sys/kernel/random/boot_id; cat /sys/class/dmi/id/product_serial; cat /proc/uptime'
# H4 集群侧节点清单（最可靠，建议由管理员提供而非端口扫描）
#    需向管理员索取：<k8s node IP 列表> / <各 Pod 的 SSH NodePort 映射表> / <每 Pod 分配的 NPU 卡 serial 清单>
```

---

## 附：本次核实用到的命令清单（可复现）

```bash
# 身份 / 硬件
ssh -o ConnectTimeout=15 CP0 'uname -a; cat /etc/hostname; cat /proc/sys/kernel/hostname; cat /etc/os-release; lscpu; free -h; python3 -V; uptime'
ssh CP0 'cat /proc/sys/kernel/random/boot_id; cat /proc/uptime; cat /sys/class/dmi/id/product_serial; cat /sys/class/dmi/id/product_name; cat /etc/machine-id'
ssh CP0 'cat /etc/hosts; cat /proc/1/cgroup | head -3; ip -br addr; ip route'

# NPU
ssh CP0 'npu-smi -v; npu-smi info; npu-smi info -t board -i 0; npu-smi info -t usages -i 0; npu-smi info -t common -i 0; npu-smi info -t health -i 0; npu-smi info -t temp -i 0; npu-smi info -t power -i 0; npu-smi info -t memory -i 0; npu-smi info -h'
ssh CP0 'time npu-smi info; time (for i in 0 1 2 3 4 5 6 7; do npu-smi info -t usages -i $i >/dev/null; done)'
ssh CP0 'su -s /bin/sh nobody -c "npu-smi info -t usages -i 0"'   # → 权限失败，证明必须 root
ssh CP0 'for i in 0 1 2 3 4 5 6 7; do npu-smi info -t board -i $i | grep -E "Serial|PCIe Bus"; done'

# 日志 / 产物 / 存储
ssh CP0 'cd /home/finetune_qwen3_6_35B/MindSpeed-MM && ls -la logs/ | head -30; grep -nE "iteration +[0-9]+" logs/train_20261005_031426.log | head -3; grep -nE "Saved checkpoint" logs/train_20261005_031426.log'
ssh CP0 'find / -maxdepth 5 -type d -name save_path; du -sh /home/finetune_qwen3_6_35B_4x/save_path/chemcot; ls -la .../iter_0000809 | head; find .../iter_0000809 -type f | wc -l'
ssh CP0 'df -h; df -i; ls -ld /share; grep nfs /proc/mounts'

# 网络 / 时间
ssh CP0 'curl -sk -o /dev/null -w "%{http_code} %{time_total}\n" --max-time 20 https://172.16.12.75:15000/health; which rsync scp ssh curl wget; date -Is'
ssh cpu75 'date -Is; date +%s; timedatectl; chronyc tracking'
```

---

## 七、节点恢复后补测结果（2026-10-08 00:48–00:56 +08 / 16:48–16:56 UTC）

> 节点已恢复（`ssh CP0` 通，`cat /proc/sys/kernel/hostname` → `mindspeed-cp0-d86b8797c-qkqqc`）。本章按 task-5 的 P0→P1 顺序执行，**全部只读**，未写任何节点文件、未装包、未启停进程、未读取任何密码内容。
> ⚠️ **本章 §7.1 与 §7.2 修正了首轮（第一~五章）的部分结论**，实现时以本章为准。

### 7.1 P0-1｜NPU 全卡采样通道（**最重要，改变采样策略**）

**结论 A：`npu-smi info -t usages` 不带 `-i` 不可用 —— 一次调用出不了全卡全字段。**

```bash
ssh CP0 'npu-smi info -t usages'
```

```
This command must input card id.
Usage: npu-smi info <watch|proc|-h|-m|-l|-t type> [Options...]
```

补充验证的三种"批量"写法**全部失败**：

```bash
ssh CP0 'npu-smi info -t usages -i 0-7'    # → Invalid card id. / Error parameter of -i
ssh CP0 'npu-smi info -t usages -i all'    # → Invalid card id. / Error parameter of -i
ssh CP0 'npu-smi info -t common'           # → This command must input card id.
```

**结论 B：但发现了 `npu-smi info watch` —— 单次调用即可覆盖全 8 卡，9 项指标/卡。**

```bash
ssh CP0 'timeout 4 npu-smi info watch -s ptaicmbnu -d 1 | head -n 10'
```

```
NpuID(Idx)  ChipId(Idx) Pwr(W)      Temp(C)     AI Core(%)  AI Cpu(%)   Ctrl Cpu(%) Memory(%)   Memory BW(%) NPU Util(%)  AI Cube(%)
0           0           86.5        44          0           0           4           8           0            0            0
1           0           85.0        46          0           0           2           8           0            0            0
2           0           86.9        44          0           0           1           8           0            0            0
3           0           83.6        44          0           0           6           8           0            0            0
4           0           87.8        45          0           0           1           8            0            0            0
5           0           86.6        48          0           0           3           8           0            0            0
6           0           83.9        46          0           0           3           8            0            0            0
7           0           80.2        47          0           0           6           8            0            0            0
0           0           86.5        44          0           0           3           8           0            0            0     ← 第 2 个样本开始
```

- **`-s` 字母表**（来自 `npu-smi info watch -h`）：`p`=Power、`t`=Temperature、`a`=AI Core、`i`=AI Cpu、`c`=Control Cpu、`m`=Memory、`b`=Memory Bandwidth、`n`=NPU Utilization、`u`=AI Cube。默认只出 6 列；给全 `ptaicmbnu` 出 **11 列（9 项指标 + NpuID + ChipId）**。
- **表头只打印一次**（`timeout 8 … | head -n 60 | grep -c "NpuID"` → `1`），随后每 `-d` 秒滚动一个 8 行样本（每卡一行，**不存在 `npu-smi info` 那种"每卡两行"的坑**）。

**结论 C：四条通道的耗时对照（每条通道测 3 次，取中位数）。**

```bash
ssh CP0 'export TIMEFORMAT="%R"; for k in 1 2 3; do time npu-smi info >/dev/null; done; \
         for k in 1 2 3; do time npu-smi info -t usages -i 0 >/dev/null; done; \
         for k in 1 2 3; do time (for i in 0..7; do npu-smi info -t usages -i $i >/dev/null; done); done'
```

| 通道 | 覆盖 | 指标数/卡 | 3 次实测（s） | **中位数** |
|---|---|---|---|---|
| `npu-smi info`（全表） | **8 卡一次** | 6（Power / Temp / AICore% / Memory-Usage(MB) / HBM-Usage(MB) / Hugepages） | 1.136 / 1.191 / 1.130 | **1.136 s** |
| `npu-smi info -t usages -i N` | 1 卡 | **15**（含 Aivector、HBM BW、DDR、绝对 HBM MB/%） | 0.716 / 0.742 / 0.730 | **0.730 s** |
| 逐卡 `-t usages` × 8 | 8 卡 | 15 | 5.989 / 6.237 / 6.337 | **6.237 s** |
| **`watch -s ptaicmbnu` 单样本** | **8 卡一次** | **9**（Pwr/Temp/AICore/AICpu/CtrlCpu/Memory%/MemBW%/NPUUtil/AICube） | 1.900 / 1.956 / 1.879 | **1.900 s** |

**结论 D：`watch` 的稳态节奏 ≈ 2.1 s/样本**（用毫秒级墙钟测同一命令读 N 行所需时间）：

```bash
ssh CP0 'for n in 9 17 25 49; do s=$(date +%s%3N); timeout 30 npu-smi info watch -s ptaicmbnu -d 1 2>/dev/null | head -n $n >/dev/null; e=$(date +%s%3N); echo "lines=$n elapsed_ms=$((e-s))"; done'
```

```
lines=9   elapsed_ms=2398     (1 样本 = 表头 + 8 行)
lines=17  elapsed_ms=4552     (2 样本)
lines=25  elapsed_ms=6617     (3 样本)
lines=49  elapsed_ms=12811    (6 样本)
```

→ 首样本 2.40 s，之后**每样本 ≈ 2.08 s**（`-d 1` 只是"延迟下限"，实际单轮 8 卡扫描本身要 ~1.1 s）。`-d` 可设 1~100。

**✅ 据此更新的采样策略（取代首轮 §一.5 的建议）——三级通道：**

| 级别 | 命令 | 成本 | 频率建议 | 用途 |
|---|---|---|---|---|
| **T1 快通道** | `npu-smi info` | **1.14 s**（8 卡一次） | **5 s** | 功耗/温度/AICore%/HBM 绝对用量（MB）——曲线主力 |
| **T2 富通道** | `npu-smi info watch -s ptaicmbnu -d 1` + 读 9 行后终止 | **2.40 s**（8 卡一次，9 指标） | **10–15 s** | AICpu/CtrlCpu/Memory BW/NPU Util/AI Cube（利用率与带宽曲线） |
| **T3 深通道** | 逐卡 `-t usages -i 0..7` | **6.24 s** | 5–15 min 或按需 | Aivector、HBM BW Rate、DDR、精确 HBM% —— 补 T1/T2 缺的字段 |
| **T0 静态快照** | `npu-smi -v` + `-t board -i N` + `-t common -i N` + `-t topo` | 仅 run 启动时一次 | 每 run 一次 | 型号/固件/序列号/PCIe/核数/HCCS 拓扑/CPU 亲和 |

> ⚠️ **实现注意**：`watch` 是**长驻滚动命令**（默认永不退出）。客户端必须"读满 9 行即终止子进程"（Python: `Popen` + `readline()` 到第 9 行后 `terminate()`；或 shell 管道到 `head -n 9` 依赖 SIGPIPE）。**绝不能让它常驻**，否则会累积 npu-smi 进程并持续读驱动。同时 8 个 rank 只允许**一个** sidecar 采样（见 §7.3）。

### 7.2 P0-2｜val loss：**存在，但当前配置把它关了（`val_interval: 0`）**

**结论：不是"格式不同"，而是"未启用验证"。** 两条独立证据：

**(1) 配置层：全部 qwen3_6 配置都是 `val_interval: 0`**

```bash
ssh CP0 'cd /home/finetune_qwen3_6_35B/MindSpeed-MM && grep -rn "val_interval" examples/ --include="*.yaml"'
```

```
examples/qwen3_6/qwen3_6_35B_config.yaml:154:  val_interval: 0
examples/qwen3_6/qwen3_6_35B_verify_config.yaml:155:  val_interval: 0
examples/qwen3_5/qwen3_5_35B_config.yaml:154:  val_interval: 0
examples/qwen3_8/qwen3_8_27B_config.yaml:138:  val_interval: 0
examples/qwen3vl/*.yaml:39-40:  eval_interval: 10000      ← 旧字段名（mcore 路径）
```

**(2) 源码层：val 有明确的日志格式，且是独立一行**（`mindspeed_mm/fsdp/train/train_engine.py:360-371`）

```python
def _run_validation(self, iteration):
    print_rank(logger.info, f"Running validation at iteration {iteration}...")
    val_loss, val_steps = self.evaluate()
    if val_loss is not None:
        log_string  = f" [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}]"
        log_string += f" ** validation after iteration {iteration} **"
        log_string += f" | validation steps: {val_steps} |"
        log_string += f" validation loss: {val_loss.item():.6E} |"
        print_rank(logger.info, log_string)
```

触发条件（`train_engine.py:343-347`）：

```python
if (args.training.val_interval > 0
    and self.val_dataloader is not None
    and self.iteration % args.training.val_interval == 0):
    self._run_validation(self.iteration)
```

**启用后的真实日志形态**（按 logging 前缀规则推导，源码逐字拼接）：

```
[Rank 0 | Local Rank 0] 2026-10-05 12:00:00,123 INFO [mindspeed_mm.fsdp.train.train_engine:48] =>  Running validation at iteration 100...
[Rank 0 | Local Rank 0] 2026-10-05 12:03:41,456 INFO [mindspeed_mm.fsdp.train.train_engine:48] =>   [2026-10-05 12:03:41] ** validation after iteration 100 ** | validation steps: 20 | validation loss: 1.234567E-01 |
```

> 注：`validation loss` **不**拼进 iteration 行（首轮曾猜测可能拼接，已证伪）—— 它是**紧随该 iteration 之后的独立行**，并且是 `print_rank`（**仅 Rank 0**）。
> 首轮 §3.3④ 的"未核实"到此关闭：**日志中确实没有 val 行，因为 `val_interval: 0`。**

**验证数据集是配好的**：`val_dataset_param` 指向 `./data/mllm_format_llava_instruct_data_val.json`（`qwen3_6_35B_verify_config.yaml:69-76`，通过 YAML anchor 继承训练集参数）。→ **打开 val loss 曲线只需把 `val_interval` 改为 > 0**（例如 100），无需改源码。

**平台设计含义**：
1. 解析器需要**第三条正则**：`\*\* validation after iteration (\d+) \*\* \| validation steps: (\d+) \| validation loss: ([0-9.E+-]+) \|`（注意 `%.6E` 大写 E）；
2. val 点按 `iteration` 对齐到 step 轴（与 train loss 同轴，稀疏采样）；
3. **`val_interval: 0` 时必须显式展示"未启用验证（val_interval=0）"**，而不是画空图或报错 —— 当前 CP0 上所有既有 Run 都属于这种情况；
4. 平台可以给"如何开启验证"的一行提示（改配置 + 提供 val 数据集）。

### 7.3 P0-3｜iteration 行只有 Rank 0 打印 ✅

```bash
ssh CP0 'cd /home/finetune_qwen3_6_35B/MindSpeed-MM; L=logs/train_20261005_031426.log; \
  echo "总 iteration 行数: $(grep -cE "iteration +[0-9]+/" $L)"; \
  grep -oE "\[Rank +[0-9]+ \| Local Rank +[0-9]+\]" $L | sort | uniq -c; \
  echo "非 Rank0 的 iteration 行数: $(grep -E "iteration +[0-9]+/" $L | grep -vcE "\[Rank 0 \| Local Rank 0\]")"'
```

```
总 iteration 行数: 30
    599 [Rank 0 | Local Rank 0]
     12 [Rank 1 | Local Rank 1]
     12 [Rank 2 | Local Rank 2]
     12 [Rank 3 | Local Rank 3]
     12 [Rank 4 | Local Rank 4]
     12 [Rank 5 | Local Rank 5]
     12 [Rank 6 | Local Rank 6]
     12 [Rank 7 | Local Rank 7]
非 Rank0 的 iteration 行数: 0
```

→ 30 条 iteration 行**全部**来自 Rank 0；rank 1–7 各 12 行都是启动期噪声。**单日志文件里训练指标只有一份，sidecar 不需要任何去重逻辑**；同理 NPU 采集也只能由一个 sidecar 做一次。

### 7.4 P0-4｜CANN / 驱动 / 机器版本 ✅

```bash
ssh CP0 'ls -la /usr/local/Ascend/; \
  cat /usr/local/Ascend/ascend-toolkit/latest/aarch64-linux/ascend_toolkit_install.info; \
  cat /usr/local/Ascend/driver/version.info; cat /sys/class/dmi/id/product_name'
```

```
/usr/local/Ascend/cann -> /usr/local/Ascend/cann-9.1.0
package_name=Ascend-cann-toolkit
version=9.1.0
innerversion=V100R001C11SPC001B243
arch=aarch64   os=linux   path=/usr/local/Ascend/cann-9.1.0
（driver/version.info 不存在——driver 目录下只有 include/ 与 lib64/）
KunLun G5680 V2 / IT21SK4E
```

- **CANN：Ascend-cann-toolkit 9.1.0**（内版本 `V100R001C11SPC001B243`）—— 首轮的"由 PATH 推断"现已坐实。
- **Driver：无 `version.info`**（driver 目录是宿主只读 bind mount，仅 `include/` + `lib64/`）。平台记录驱动版本时用 `npu-smi info -t board` 的 `Software Version: 25.5.1` + `Firmware Version: 7.8.0.6.201` 作为代理值。
- `PYTHONPATH` 含 `/usr/local/Ascend/cann-9.1.0/python/site-packages`（客户端若需 import acl，靠它）。

### 7.5 P0-5｜pip 环境：**235 个包，四个 pip 源全部不可达** ✅

```bash
ssh CP0 'python3 -m pip list | grep -iE "^(mlflow|requests|urllib3|protobuf|torch|torch_npu|numpy) "; python3 -m pip list | wc -l; \
         python3 -m pip config list; ls -ld /opt/conda/lib/python3.11/site-packages'
```

| 包 | 版本 | 备注 |
|---|---|---|
| `requests` | **2.32.5** | 可用 |
| `urllib3` | **2.6.3** | 可用 |
| `protobuf` | **6.33.6** | ⚠️ 由 7.36.1 降级（mlflow 安装副作用，已验证无碍训练） |
| `torch` | **2.7.1** | |
| `torch_npu` | **2.7.1.post8** | |
| `mlflow` | **3.16.1** | 离线 wheel 安装 |
| `numpy` / `pyarrow` / `pydantic` | 1.26.4 / 25.0.1 / 2.12.4 | |
| `Flask`/`Werkzeug`/`SQLAlchemy`/`alembic`/`opentelemetry-*` | 3.1.3 / 3.1.9 / 2.0.52 / 1.20.0 / 1.45.0 | mlflow 依赖链 |
| `mindspeed` | 0.12.1（**editable**，源在 `/home/finetune_qwen3_6_35B/MindSpeed-MM/MindSpeed`） | |

- 包总数 **235**；`site-packages = /opt/conda/lib/python3.11/site-packages`（`drwxr-xr-x root root`，mtime `Oct 5 05:20` = 装 mlflow 那一刻）→ root 可写，但**装不了**（无源，见下）。
- `pip config list` → `global.index-url='https://repo.huaweicloud.com/repository/pypi/simple'`，`global.trusted-host='repo.huaweicloud.com'`（`/etc/pip.conf`）。

**pip 源连通性（改用 curl 零写入探测 —— task 原文要求 `pip download` 到 `/tmp/x` 再删，我用 curl 达成同样判定且不产生任何文件，更贴合"只读"红线）：**

```bash
ssh CP0 'for u in https://repo.huaweicloud.com/repository/pypi/simple/six/ https://pypi.org/simple/six/ \
                   https://pypi.tuna.tsinghua.edu.cn/simple/six/ https://mirrors.aliyun.com/pypi/simple/six/; do
    printf "%-58s " "$u"; curl -s -o /dev/null -w "http=%{http_code} t=%{time_total}s\n" --max-time 8 "$u"; done'
```

```
https://repo.huaweicloud.com/repository/pypi/simple/six/   http=000 t=8.002219s
https://pypi.org/simple/six/                               http=000 t=8.002259s
https://pypi.tuna.tsinghua.edu.cn/simple/six/              http=000 t=8.001613s
https://mirrors.aliyun.com/pypi/simple/six/                http=000 t=8.001325s
```

**四个源全部 8 s 超时不可达**（`http=000`）。**不是 DNS 问题**：

```bash
ssh CP0 'getent hosts pypi.org; getent ahostsv4 pypi.org'
→ 2a04:4e42:600::223 / 2a04:4e42:400::223     （AAAA）
→ 151.101.192.223                              （A，解析正常）
```

DNS（k8s CoreDNS `10.96.0.10`，`search trainspace-0.svc.cluster.local …`）解析正常，**是出站被阻断**。
→ 与 `swanlab-cpu75-部署调研.md` 里"Pod 可出公网（egress 117.28.251.164，pypi 可达）"的旧结论**不符**，以本次实测为准：**CP0 只能访问 cpu75，装包必须经 cpu75 中转过 wheel**。

**平台含义**：**纯标准库客户端是唯一零风险路线**（`urllib`/`json`/`gzip`/`socket`/`subprocess`/`sqlite3` 全在标准库内）。若将来确需第三方库，必须走"cpu75 下载 wheel → scp 上传 → 离线装"的老路，并且每次都要评估对 235 个包的依赖冲击（`protobuf` 已被降级过一次）。

### 7.6 P0-6｜CP0 → cpu75 的 ssh **不通免密** ✅（决定归档方式）

```bash
ssh CP0 'ssh -n -o BatchMode=yes -o ConnectTimeout=8 -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null liangzhu@172.16.12.75 "echo SSH_OK; hostname"'
```

```
liangzhu@172.16.12.75: Permission denied (publickey,gssapi-keyex,gssapi-with-mic,password).
root@172.16.12.75:     Permission denied (publickey,gssapi-keyex,gssapi-with-mic,password).
```

- **两个账号都没有公钥**，`password` 虽在允许列表里，但交互式密码无法自动化（且红线禁止落盘密码）。
- 同一时刻的 HTTPS 通道**完全正常**（复测）：

```bash
ssh CP0 'for k in 1 2; do curl -sk -o /dev/null -w "http=%{http_code} connect=%{time_connect}s tls=%{time_appconnect}s total=%{time_total}s\n" --max-time 15 https://172.16.12.75:15000/health; done'
→ http=200 connect=0.000286s tls=0.006371s total=0.009677s
→ http=200 connect=0.000490s tls=0.006248s total=0.009700s
```

**→ 归档/上报只能走 HTTP(S)（`curl` 或 Python `urllib`），不能用 scp/rsync/ssh。** 这与首轮 §四.9 的推荐一致，现在有了直接证据。

### 7.7 P1-7｜env 无线索；节点身份锚点复测（含首轮笔误更正）

```bash
ssh CP0 'env | grep -iE "node|pod|host|rank|job|npu|task|k8s|kube"; echo "--- 全部键名 ---"; env | cut -d= -f1 | sort'
```

**匹配结果为空** —— env 里**没有任何** node/pod/rank/k8s 类变量。全部键为：
`ASCEND_AICPU_PATH, ASCEND_HOME_PATH, ASCEND_OPP_PATH, ASCEND_TOOLKIT_HOME, ATB_*, CMAKE_PREFIX_PATH, CONDA_*, HOME, LANG=C.UTF-8, LCCL_*, LD_LIBRARY_PATH, LOGNAME, MOTD_SHOWN, PATH, PWD, PYTHONPATH, SHELL, SHLVL, SSH_CLIENT, SSH_CONNECTION, TOOLCHAIN_HOME, USER, _CE_CONDA, _CE_M, _CONDA_*`
（`SSH_CLIENT`/`SSH_CONNECTION` 只含我的客户端 IP，**不是节点身份**。）

**稳定身份锚点复测（每台连读 3 次）：**

```bash
ssh <HOST> 'for k in 1 2 3; do printf "read%s serial=%s uuid=%s boot=%s\n" $k \
   "$(cat /sys/class/dmi/id/product_serial)" "$(cat /sys/class/dmi/id/product_uuid)" "$(cat /proc/sys/kernel/random/boot_id)"; done; \
   echo -n "board_serial="; cat /sys/class/dmi/id/board_serial'
```

| 节点 | `product_serial`（3 次一致） | `board_serial` | `product_uuid` | `boot_id` |
|---|---|---|---|---|
| CP0 | `210619JSKUX2RB000004` | `10259A879292` | `9e766523-2ca7-91fa-f011-b1c61c178ba4` | `811d4e24-814a-469f-921b-156c4ec29438` |
| QWEN6 | `210619JSKUX2RB000001` | `10259A879295` | `9e7664e1-2ca7-baec-f011-5dc69c88ce8c` | `59bcc861-0359-41e9-9640-260101358e62` |

- ✅ **`product_serial` / `board_serial` / `product_uuid` 三次读取完全一致 → 稳定可作身份锚点**（且 `product_uuid` 与首轮 00:33 的值逐字节相同，说明没换机）。
- 🔧 **更正首轮笔误**：首轮 §2.1 把 QWEN6 记为 `210619JSK**W**X2RB000001`，**实为 `210619JSKUX2RB000001`**（U 而非 W）。已在该表加注更正。`210619JSK**W**X2RB000001` 是第 4 台 `mindspeed-npu6-…`（:60922）的值 —— 即 CP0/NPU1/QWEN6 属 `…JSKUX2RB…` 批次，npu6 属另一批次 `…JSKWX2RB…`。
- **节点身份推荐优先级**（与首轮 §2.3 一致，现已有实测支撑）：
  `显式配置 NODE_ID` > `product_serial`（跨机唯一、Pod 内可读、不随重建变）> `board_serial`（做交叉校验）> `boot_id`（仅作"运行实例 ID"，重启即变）＞ 禁用 `Pod 名`、`machine-id`、`bus-id`、`Pod IP`。

### 7.8 P1-8｜checkpoint 完成判据（**归档作业正确性关键**）✅

**权威判据来自源码**（`mindspeed_mm/fsdp/checkpoint/dcp_checkpointer.py` 的 `save()`，第 155–204 行）：

```python
checkpoint_dir = get_checkpoint_name(path, iteration, release=False)   # <save_root>/iter_{:07d}
cls._create_checkpoint_dir(checkpoint_dir)
# saving extra_state first to gurantee that every saved model/optimizer ckpts have their extra_state saved before them
cls._save_extra_state(checkpoint_dir=checkpoint_dir, state=state)      # ① extra_state/ 先写
cls.execute_save(save_state=..., storage_writer=..., save_async=...)   # ② .metadata + __{rank}_{shard}.distcp
if not torch.distributed.is_initialized() or torch.distributed.get_rank() == 0:
    tracker_filename = get_checkpoint_tracker_filename(path)           # <save_root>/latest_checkpointed_iteration.txt
    with open(tracker_filename, 'w', encoding='utf-8') as f:
        f.write(str(iteration))                                        # ③ rank0 最后写 tracker（覆盖写）
print_rank(logger.info, f"Saved checkpoint to {checkpoint_dir}")        # ④ 之后才打印日志行
```

**写入顺序：建目录 → extra_state → DCP 分片+`.metadata` → `latest_checkpointed_iteration.txt` → 日志行。**
`get_checkpoint_tracker_filename()` 定义在 `mindspeed_mm/fsdp/checkpoint/utils.py:23`：`os.path.join(checkpoints_path, 'latest_checkpointed_iteration.txt')`。

**实测验证**（真实长跑产物 `/home/finetune_qwen3_6_35B_4x/save_path/chemcot/`）：

```bash
ssh CP0 'cat /home/finetune_qwen3_6_35B_4x/save_path/chemcot/latest_checkpointed_iteration.txt'
→ 809        （3 字节，无换行）

ssh CP0 'for d in .../chemcot/iter_*; do echo "$(basename $d) meta=$([ -f $d/.metadata ] && echo YES) _SUCCESS=$([ -f $d/_SUCCESS ] && echo YES || echo NO) distcp=$(ls $d/__*.distcp | wc -l) extra=$(ls $d/extra_state | wc -l)"; done'
```

| iter 目录 | `.metadata` | `_SUCCESS` | `__*.distcp` | `extra_state/` 文件 | 目录 mtime |
|---|---|---|---|---|---|
| iter_0000100 … iter_0000800（8 个，步长 100） | YES | **NO** | 128 | 8 | 01:55 … 12:43 |
| iter_0000809（最后一次） | YES | **NO** | 128 | 8 | 12:53 |

- ✅ **没有 `_SUCCESS` / `.done` 之类的标记文件**（9 个 iter 全部为 NO）。
- ✅ **权威完成标记 = `<save_root>/latest_checkpointed_iteration.txt` 的值**。归档作业的正确判据：
  **`int(latest_checkpointed_iteration.txt) >= N` 且 `iter_000000N/.metadata` 存在且该 iter 的 128 个 `.distcp` 齐全**。
- ⚠️ **绝不能只判断"目录存在"**：源码里 `_create_checkpoint_dir()` 先建目录、最后才更新 tracker，进程中途挂掉会留下**不完整目录**且 tracker 仍指向上一个 iter。（源码 `load()` 第 231–260 行也专门处理了"tracker 缺失/中断"的情形，注释明确提到 "an interrupted tracker write"。）
- ✅ 对 sidecar 最方便的等价信号：日志行 **`Saved checkpoint to <dir>`** —— 它在 tracker 写完之后才打印，可作为即时事件触发（但仍应以文件系统判据做最终校验）。
- 其它实测：`save_async: False`（配置）；`chemcot/` 共 9 个 iter、每 iter 33 G、合计 295 G；`find … -mmin -180` 仅命中 `chemcot` **目录本身**（无任何文件被修改），`ps` 无 `torchrun/trainer.py`、`npu-smi` 显示 8 卡均 "No running processes found" → **当前无活跃训练，产物处于静置可归档状态**。

### 7.9 P1-9｜凭据文件权限 ✅（**未读取内容**）

```bash
ssh CP0 'ls -l /root/.mlflow_cp0_cred; ls -l /root/mlflow_ca.crt; ls -ld /root/mlflowwheel'
```

```
-rw------- 1 root root   13 Oct  5 05:57 /root/.mlflow_cp0_cred      ← 0600，存在（内容未读取）
-rw-r--r-- 1 root root 1915 Oct  5 05:25 /root/mlflow_ca.crt
drwxr-xr-x 2 root root 12288 Oct  5 05:17 /root/mlflowwheel          ← 离线 wheel 目录仍在
```

### 7.10 P1-10｜QWEN6 的 4 张卡序列号（确认不共享物理卡）✅

```bash
ssh QWEN6 'for i in 3 4 5 6; do printf "NPU%s: " $i; npu-smi info -t board -i $i | grep -E "Serial Number|PCIe Bus Info" | tr -s " " | tr "\n" " "; echo; done'
```

| NPU idx | PCIe Bus Info | QWEN6 卡序列号 | CP0 同 bus-id 卡序列号 | 相同? |
|---|---|---|---|---|
| 3 | `0000:82:00.0` | `10259C031832` | `10259C032020` | ❌ |
| 4 | `0000:01:00.0` | `10259C032023` | `10259C031721` | ❌ |
| 5 | `0000:02:00.0` | `10259C031798` | `10259C031995` | ❌ |
| 6 | `0000:41:00.0` | `10259C031739` | `10259C032060` | ❌ |

→ 即使 bus-id 逐一对上，**卡序列号完全不同** ⇒ 首轮 §2.2 的判定（多节点各自采集、不共享卡）**再次被独立证实**。（QWEN6 仍是 `boot_id 59bcc861…`、4 卡、npu-smi 25.5.1，与首轮一致。）

### 7.11 附加发现（顺手采集，对硬件快照/可视化有用）

**(a) `npu-smi info -t topo` 可用 —— 8×8 全 HCCS 互联 + 每卡 CPU 亲和：**

```
	   NPU0   NPU1   NPU2   NPU3   NPU4   NPU5   NPU6   NPU7   CPU Affinity
NPU0       X   HCCS   HCCS   HCCS   HCCS   HCCS   HCCS   HCCS   144-167
NPU1    HCCS      X   HCCS   HCCS   HCCS   HCCS   HCCS   HCCS   144-167
NPU2    HCCS   HCCS      X   HCCS   HCCS   HCCS   HCCS   HCCS    96-119
NPU3    HCCS   HCCS   HCCS      X   HCCS   HCCS   HCCS   HCCS    96-119
NPU4    HCCS   HCCS   HCCS   HCCS      X   HCCS   HCCS   HCCS      0-23
NPU5    HCCS   HCCS   HCCS   HCCS   HCCS      X   HCCS   HCCS      0-23
NPU6    HCCS   HCCS   HCCS   HCCS   HCCS   HCCS      X   HCCS     48-71
NPU7    HCCS   HCCS   HCCS   HCCS   HCCS   HCCS   HCCS      X     48-71
```

→ 拓扑图/硬件详情页的好素材；`CPU Affinity` 也解释了为什么 8 卡训练时 CPU 只吃 192 核中的一部分。

**(b) `-t product` 该设备不支持**：`This device does not support querying product.`（`-t board` 已覆盖型号/序列号/固件）。
**(c) `-t hccs` 需带 `-c`**：`npu-smi info -t hccs -i 0 -c 0`（本次未展开）。
**(d) CP0 时间复测**：`date -Is` → `2026-10-07T16:53:30+00:00`，容器时区仍是 **UTC**（与首轮一致）。

### 7.12 第五章"未核实项"关闭情况

| 首轮未核实项 | 现状 |
|---|---|
| CANN / driver 精确版本 | ✅ 已核实（CANN 9.1.0；driver 无 version.info，用 npu-smi 25.5.1 代理） |
| `-t usages` 不带 `-i` 能否一次出全卡 | ✅ **已核实：不能**（报错）；但找到 `watch` 通道可一次出全卡 9 指标（2.40 s） |
| pip 清单与 pip 源可达性 | ✅ 已核实（235 包；4 个源全不可达） |
| `/root/.mlflow_cp0_cred` 权限 | ✅ 已核实（0600 / 13 B / 存在，内容未读） |
| `mlflow_trace.py` diff | ⏭️ Lead 已取回至 `trainlive/docs/recon/cp0-mlflow_trace.py`，task-5 明确不做 |
| CP0 → cpu75 ssh 免密 | ✅ 已核实（**不通**，Permission denied） |
| env 中的 node/pod/rank 标识 | ✅ 已核实（**完全没有**）；改用 DMI 锚点 |
| val loss 行格式 | ✅ 已核实（独立行；当前 `val_interval: 0` 关闭） |
| iteration 是否仅 Rank 0 | ✅ 已核实（**是**，30/30 行均为 Rank 0） |
| CP0 与 cpu75 精确时钟差 | 🟡 仍未做严格同时对时（弱证据 ≤2 s；两机各自 NTP/chrony 正常，实际影响可忽略） |
| npu6（:60922）卡数/序列号 | 🟡 仍未补（该端口本次未复核是否可连；非关键路径） |
| QWEN6 卡身份 | ✅ 已核实（4 卡序列号互异于 CP0，见 §7.10） |
| `-t topo` / `-t hccs` | ✅ `topo` 已采（§7.11a）；`hccs` 需 `-c`，未展开 |

---

## 八、2026-10-22 补记：trainlive 节点清单定案（Lead）

> 本节是 2026-10-22 的部署事实，与上文（2026-10-08 只读核实）时间线不同；上文一律不改动。

- **trainlive 平台接入的训练节点定为 4 台**：`cp0`(:60722)、`npu1`(:60622)、`npu5`(:60822)、`npu6`(:60922)，均经 `10.26.15.52` 映射、root 登录、**每台 8 卡**（doctor `npu_info` 实测 卡数=8，补上了 §7 表中 npu6「卡数未核实」的空）。
- **QWEN6（:60122）不在 trainlive 节点清单内**（用途不同，未接入本平台）。
- 四台已完成 client 0.1.1 部署（`/opt/trainlive/client`）、doctor 全过（失败 0 项）与真实上报冒烟（`sidecar-smoke-*`，run 状态 finished）。
- **npu6 无 scp/sftp**，文件分发用 ssh 管道：`cat 文件 | ssh -p 60922 -i ~/.ssh/id_qwen_transfer06 root@10.26.15.52 'cat > 目标'`；它也没有 ssh 别名。
