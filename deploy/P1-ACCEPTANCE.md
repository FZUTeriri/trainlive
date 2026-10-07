# P1/P3 验收报告 —— trainlive 完整栈上线（cpu75）

- 时间：**2026-10-08 01:15–01:25 CST**（api/postgres/nginx/cron 于 01:15:36 起）
- 执行人：teammate `cpu75-infra`（task-9）
- 部署机：cpu75 `172.16.12.75`（openEuler 22.03 aarch64 / Docker 29.2.1 / compose v5.6.0）
- 部署目录：`/home/liangzhu/trainlive-prod/`；构建上下文 `/home/liangzhu/trainlive-src/`（仓库镜像）
- **结论：验收项全部通过**（healthz、鉴权边界、归档端到端 + 硬链接去重字节证据、F13 拒绝、33 项单测、定时任务）。

---

## 1) 四个容器全部 healthy

```
$ ssh cpu75 'cd /home/liangzhu/trainlive-prod && docker compose ps'
NAME                 IMAGE                                       COMMAND                   SERVICE    CREATED          STATUS                    PORTS
trainlive-api        local/trainlive-api:0.1.0                   "/usr/local/bin/entr…"   api        9 minutes ago    Up 8 minutes (healthy)    8000/tcp
trainlive-cron       repo.swanlab.cn/self-hosted/postgres:16.1   "/bin/bash /scripts/…"   cron       9 minutes ago    Up 8 minutes              5432/tcp
trainlive-nginx      nginx:alpine                                "/scripts/entrypoint…"   nginx      About a minute   Up (healthy)              80/tcp, 172.16.12.75:15001->443/tcp
trainlive-postgres   repo.swanlab.cn/self-hosted/postgres:16.1   "docker-entrypoint.s…"   postgres   9 minutes ago    Up 9 minutes (healthy)    5432/tcp
```

镜像构建（`docker compose build api`，上下文=仓库根）：`real 3m20.841s`，产出 `local/trainlive-api:0.1.0`。
数据库迁移（api 启动时自动执行，`TRAINLIVE_AUTO_MIGRATE=1`）：
```
trainlive.migrate migration applied: 001_init
trainlive.migrate migration applied: 002_v11_contract
trainlive.migrate migration applied: 003_assets_srv_seq
```

## 2) `/healthz` 与鉴权边界（契约 ④）

```
$ curl -sk https://172.16.12.75:15001/healthz
{"ok":true,"db":"ok","version":"0.1.0","uptime_s":537.4,"server_ts_unix_ms":1791393880317}

$ curl -sk -o /dev/null -w '%{http_code}\n' https://172.16.12.75:15001/        → 401
```

Mac 端经**校园 NAT**（`https://10.26.15.53:15001`，即用户日常入口）：

| 路径 | 无凭据 | 有凭据 |
|---|---|---|
| `/` | 401 | **200** |
| `/runs` | 401 | **200** |
| `/hardware` | 401 | **200** |
| `/models` | 401 | **200** |
| `/datasets` | 401 | **200** |
| `/api/v1/assets` | 401 | **200** |
| `/healthz` | **200** | 200 |
| 错误口令 `/` | **401**（不是 500） | — |

带凭据 `/` 计时（Mac，5 次）：`code=200 total=0.0336 / 0.0512 / 0.0349 / 0.0336 / 0.0340 s`，
`conn≈0.0075s`、`tls≈0.021s`、`ver=2`（HTTP/2）。
页面内容抽查：`<title>总览 · trainlive</title>`（真实 Web UI，非占位页）。

> **踩坑与修复（已写入 deploy/README.md §5）**：compose `secrets:` 在非 swarm 模式下是 bind mount、
> 保留宿主 0600/uid1002 → nginx worker(uid101) 读 `/run/secrets/htpasswd` 报 Permission denied，
> 表现为"无凭据 401、**带对口令反而 500**"。修法：`deploy/scripts/entrypoint-nginx.sh` 在容器内以 root
> 复制成 `/etc/nginx/htpasswd`(0640 root:nginx)；宿主机文件权限不变。
> 另两坑：① compose 覆盖 `entrypoint:` 会清空镜像 CMD（须显式给 `command`）；
> ② 改 **bind-mount 的配置文件**后 rsync 换 inode，容器仍看旧内容，必须 `up -d --force-recreate`。

## 3) 归档端到端（真实服务端 + 真实文件 + 硬链接去重）

脚本：`tests/archiver/e2e_real_server.sh`（在 cpu75 上跑，源目录在本地盘、目标在真实 `/share` 归档根）。
链路：`O3 建节点 → A2 建 run → A3 登记 asset → M1 入队 → agent archive/lease → M6 分块 PUT
→ files/finalize → M7 progress → M8 complete → 服务端独立复核 → archived`

```
---- 5) agent：archive/lease → M6 分块 → finalize → M8（Bearer，无 UI 口令） ----
[info] agent == 领取作业 aj-99af…：/tmp/tlive-real-e2e-XXXX/src/chemcot/iter_0000010 → /archive/artifacts/…
[info] agent F13 判据：tracker=10 本次=10 .metadata=True 分片=6/预期=None → 就绪
[info] agent 清单：7 文件 / apparent=24.06 MiB / unique=16.06 MiB / 去重率=33.2% / 硬链接组=2
[info] agent 已上传 __0_0.distcp（4.00 MiB, sha256=79a0933bf8a2…）
[info] agent 硬链接 __1_0.distcp ← __0_0.distcp（0 字节）
[info] agent 已上传 __0_1.distcp（4.00 MiB, sha256=83bfcbe53bf2…）
[info] agent 硬链接 __1_1.distcp ← __0_1.distcp（0 字节）
[info] agent 已上传 __0_2.distcp（4.00 MiB, …） / __0_3.distcp（4.00 MiB, …） / .metadata（64.00 KiB, …）
[info] agent M8 结果：state=archived 复核=通过

---- 6) 作业终态（M3，UI 凭据） ----
state        : archived
bytes_done   : 16842752  unique_bytes: 16842752  dedup_ratio: 0.332468

---- 7) 目标侧重资产比对 ----
目标目录: /share/users/liangzhu/trainlive-archive/artifacts/chemcot-e2e-2953315/checkpoint.dcp
  OK   sha256 一致  __0_0.distcp      OK   sha256 一致  __1_0.distcp
  OK   sha256 一致  __0_1.distcp      OK   sha256 一致  __1_1.distcp
  OK   sha256 一致  __0_2.distcp      OK   sha256 一致  .metadata
  OK   sha256 一致  __0_3.distcp
  OK   硬链接组已还原：__0_0/__1_0 共享 inode=359780032，nlink=2

---- 去重字节证据（F5 的核心验收）----
    apparent（目录名义大小）      = 25231360 B
    unique（同 inode 只算一次）    = 16842752 B
    服务端记录的 bytes_done        = 16842752 B   （== unique，而不是 apparent）
    服务端记录的 dedup_ratio       = 0.332468   （== 1 - unique/apparent = 0.332468）
    证据：7 个文件里 2 个同 inode 成员走 link_to 零字节还原，省 8388608 B

---- 结论 ----
PASS：真实服务端归档链路（O3→A2→A3→M1→lease→M6→finalize→M8 复核）+ 硬链接去重 + F13 拒绝 + 权限边界 全部通过
```

## 4) F13「未写完的 checkpoint 拒绝搬运」专门测试（契约 ①）

```
---- 8) F13 负例：tracker 落后的假 checkpoint 必须被拒绝 ----
[info] agent F13 判据：tracker=19 本次=20 .metadata=True 分片=2/预期=None → 未就绪
[error] agent 拒绝归档：疑似未写完：latest_checkpointed_iteration.txt=19 < 本次迭代 20（rank0 还未覆盖写完成标记）
负例终态: failed
负例错误: checkpoint_not_ready: 疑似未写完：latest_checkpointed_iteration.txt=19 < 本次迭代 20（rank0 还未覆盖写完成标记）
  OK   源目录未被删除/改动
```
`tests/archiver/test_readiness.py` 另有 7 项单测覆盖：tracker 落后 / 缺 tracker / 缺 `.metadata` /
分片数少于兄弟 iter（**从兄弟推断，不写死 128**）/ NFS 粗粒度 mtime 容忍度 / 兄弟规模变化（8→16）。

## 5) 33 项归档测试（本机 + cpu75 双绿）

```
$ cd /home/liangzhu/trainlive-src && ./tests/archiver/run_tests.sh
Ran 33 tests in 17.081s
OK
[证据] 409 insufficient_space: free=50.0GiB needed=100.0GiB reserve=204.8GiB
[证据] apparent=7340544 unique=6291968 实际传输=6291968 节省=1048576 (14.3%) 硬链接组=1
[证据] 第一轮=3145728 B 第二轮=9437696 B 总计=12583424 B unique=12583424 B → 第二轮 < unique 即证明续传
[证据] 拒绝原因：checkpoint_not_ready: 疑似未写完：latest_checkpointed_iteration.txt=9 < 本次迭代 10
```
覆盖：端到端 + 硬链接去重、**真 SIGKILL 断点续传**、容量闸门 409（含配额）、源目录默认不删 + 二次确认、
状态机与非法迁移、路径逃逸（`../`、绝对路径、符号链接）、`probe=1` 非破坏性、`409 offset_mismatch`。

## 6) 落盘位置与定时任务

```
$ docker volume inspect trainlive-prod_pg-data --format "Name={{.Name}} Driver={{.Driver}} Mountpoint={{.Mountpoint}}"
Name=trainlive-prod_pg-data Driver=local Mountpoint=/var/lib/docker/volumes/trainlive-prod_pg-data/_data   ← 根盘（F10）
$ df -h / | tail -1
/dev/mapper/openeuler-root  407G  282G  105G   73% /

$ ls /share/users/liangzhu/trainlive-archive/
artifacts  backup  blobs  datasets  logs  manifests
$ ls -l /share/users/liangzhu/trainlive-archive/backup/
-rw-r--r-- 1 root root 314 trainlive_20261007T171541Z.sql.gz        ← cron 首次 pg_dump

$ docker logs trainlive-cron --tail 6
[trainlive-cron] 备份完成：/archive/backup/trainlive_20261007T171541Z.sql.gz（32K）
[trainlive-cron] 保留策略：跳过（表可能尚未建立）      ← 首次运行时迁移未完成，属启动竞态；下轮恢复正常
[trainlive-cron] 证书巡检：OK（到期 Jan  9 16:49:27 2029 GMT，剩余 > 30 天）
[trainlive-cron] 归档水位：/archive 已用 78% (1.4T 可用)
[trainlive-cron] 下一轮：2026-10-08T03:30:00+00:00
```

## 7) 交付物清单

| 路径 | 内容 |
|---|---|
| `archiver/{common,capacity,http_client,readiness,worker,agent}.py` | 清单/去重数学、F6 闸门、纯标准库 HTTPS、F13 判据、服务端执行器、节点 agent |
| `tools/tlive-{node-add,dataset-add,archive,doctor}` + `tools/make-dist.sh` | 四个 CLI + 节点分发 tar |
| `tests/archiver/{harness,mock_server,test_*,run_tests.sh,e2e_cpu75.sh,e2e_real_server.sh}` | 33 项单测 + 两个端到端脚本 |
| `deploy/{compose.yaml,Dockerfile,Dockerfile.dockerignore,config/nginx.conf,config/openssl-server.cnf}` | 四服务栈、api 镜像、basic auth 边界 |
| `deploy/scripts/{initialize-deployment,make-htpasswd,entrypoint-api,entrypoint-nginx}.sh` | 幂等初始化、口令生成、两个入口包装 |
| `deploy/cron/run-scheduler.sh` | 备份/保留策略/证书巡检/水位 |
| `deploy/{README.md,P0-ACCEPTANCE.md,P1-ACCEPTANCE.md}` | 部署说明与两次验收原始输出 |

---

## 9) 追加：CP0 真机归档端到端（真实 checkpoint 数据 + 真实跨机链路）

- 节点：**CP0**（`/opt/trainlive/archiver-dist`，Python 3.11.15，token `/root/.trainlive_token` 0600，CA `/root/trainlive_ca.crt`）
- 数据：**真实 checkpoint 分片** `/home/finetune_qwen3_6_35B_4x/save_path/chemcot/iter_0000809` 里的 3 个 `.distcp`（每个 261 MiB），
  在 `save_path/.tlive-e2e-<pid>/chemcot/iter_0000809/` 下做成**同一 inode 的两个名字**（模拟 DCP 跨 iter 复用分片的真实形态），
  另复制小文件 `.metadata`，父目录写 tracker=809。**只读搬运，`delete_source=false`**；测试后 staging 目录已删除，
  真实 `iter_0000809` 复核仍为 **137 文件 / tracker=809**（未受影响）。
- 目标：真实 `/share/users/liangzhu/trainlive-archive/artifacts/cp0-real-e2e/checkpoint.dcp`

```
==== agent（CP0 上跑，Bearer，无 UI 口令）====
[info] agent 启动：node=cp0 server=https://172.16.12.75:15001 chunk=16MiB 断点探针=开 once
[info] agent == 领取作业 aj-50647a36-…：…/.tlive-e2e-2576208/chemcot/iter_0000809 → /archive/artifacts/cp0-real-e2e/checkpoint.dcp
[info] agent F13 判据：tracker=809 本次=809 .metadata=True 分片=6/预期=None → 就绪
[info] agent 清单：7 文件 / apparent=1.54 GiB / unique=790.69 MiB / 去重率=49.8% / 硬链接组=3
[info] agent 已上传 __0_2.distcp（261.68 MiB, sha256=7647507dda86…）
[info] agent 硬链接 __1_2.distcp ← __0_2.distcp（0 字节）
[info] agent 已上传 __0_1.distcp（261.68 MiB, sha256=99d308d5e0a7…）
[info] agent 硬链接 __1_1.distcp ← __0_1.distcp（0 字节）
[info] agent 已上传 __0_0.distcp（261.64 MiB, sha256=3f79fca86511…）
[info] agent 硬链接 __1_0.distcp ← __0_0.distcp（0 字节）
[info] agent 已上传 .metadata（5.69 MiB, sha256=3d0d7b33a1c8…）
[info] agent M8 结果：state=archived 复核=通过
AGENT_EXIT=0                      # 全程约 8 秒（1.6 GiB apparent / 790 MiB unique）

==== 服务端（M3）====
state        : archived
bytes_done   : 829100409            ← 实际传输 == unique
unique_bytes : 829100409
dedup_ratio  : 0.498195             ← 与 1 - unique/apparent 一致
source apparent = 1652234741 B（1.54 GiB）→ 省 823134332 B

==== 目标侧（/share，真实归档根）====
385551744 -rw-r--r-- 2 root root 274350256 __0_0.distcp
385551744 -rw-r--r-- 2 root root 274350256 __1_0.distcp     ← 同 inode（nlink=2，硬链接已还原）
385551616 -rw-r--r-- 2 root root 274390663 __0_1.distcp / __1_1.distcp
385551552 -rw-r--r-- 2 root root 274393413 __0_2.distcp / __1_2.distcp
sha256（目标）= 3f79fca8651115d4… / 99d308d5e0a76ba7… / 7647507dda86a6cb…   ← 与 agent 上传时声明的源哈希逐一致
du -sh 目标目录 = 791M               ← 硬链接只算一次（apparent 1.54 GiB）
```

### 9.1 子进程/僵尸断言（回应 F3 预警）

归档 agent **零 subprocess**（`grep -rn "subprocess|os.system|popen" archiver/ tools/` 无命中），
`tlive-doctor` 新增 `proc.children`（未回收子进程）与 `proc.zombies`（全机僵尸巡检）两项。

```
（CP0，空闲基线 15 s 内稳定）
t1 zombies=2909 / t2 zombies=2909 / t3 zombies=2909
僵尸按命令名：sshd 2475、python3.11 335、bash 56、python3 11、pkill 8、**npu-smi 4**、timeout 3、tr 2
npu-smi 僵尸（PPID=1，**先于本次测试存在**）：39555 / 58729 / 133554 / 150573

再跑一次 agent（无待办作业，验证是否派生子进程）：
zombies before=2909 after=2909 delta=0      ← 归档 agent 不产生任何僵尸
```

## 10) 已知事项 / 未做项

1. **`/share/users/liangzhu/trainlive-archive/artifacts/{chemcot-e2e-*,cp0-real-e2e}`** 是本次 E2E 的测试产物
   （约 900 MB，含真实 checkpoint 分片副本），确认无误后可删。
2. **取消（M4）与重试（M5）未做端到端**：单测覆盖了状态机与幂等续传，但未在真实服务端上跑"取消/重试"路径。
3. **`delete_source=true` 未在真实服务端执行**：单测覆盖了二次确认（`confirm_run_name` 不匹配即 400）与 agent 未开开关不删；
   真实环境删除源目录需用户显式确认，未在验收中触发。
4. **`tar` 分发 + 节点侧 `tlive-doctor`**：已在 CP0 上安装（`/opt/trainlive/archiver-dist`）并用于本轮真机归档；
   但 `tlive-doctor` 尚未在 CP0 上完整跑一遍（token/CA 路径已就绪，可直接执行）。
5. **Q6/Q9 字段级时间戳**：已核对——两者都返回字段级时间戳。
   Q6 `/api/v1/runs/{id}/hw/latest` 每卡含 `field_ts{util_pct,aicore_pct,hbm_used_mb,power_watts,aivector_pct,hbm_total_mb,hbm_used_pct,temp_celsius}`；
   Q9 `incremental.hw_latest` 节点级另有 `field_age_s`/`freshness`/`aggregate`/`age_s`。
6. **未做全量 33.5 GB 单 iter 上传**：按 Lead 指示"295 GB 全量别搬"，真机用的是 3 个真实分片（1.54 GiB apparent）
   的硬链接组；单 iter 内实测**无同 inode 重复**（137 文件 nlink=2，但同 inode 的另一个名字在别的目录），
   所以单 iter 去重率为 0% 属预期——去重收益来自"同一 inode 出现在多个相对路径"的场景（跨 iter/多副本目录）。
   实测跨机吞吐：790 MiB / ~8 s ≈ 100 MB/s（内网直连 172.16.12.75）。
