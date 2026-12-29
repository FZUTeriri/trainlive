# trainlive-prod 部署说明（cpu75）

自建训练可视化平台的部署目录。**P0 已上线 nginx（TLS + 静态占位）**；
**P1 起为完整栈**：`nginx → api(uvicorn) → postgres`，外加 `cron`（备份/保留策略/证书巡检）。

部署机：**cpu75**（openEuler 22.03 aarch64 / Docker 29.2.1 + compose v5.6.0 +
buildx v0.17.1），部署目录 **`/home/liangzhu/trainlive-prod/`**（与 `mlflow-prod` 平级，
compose 项目名 `trainlive-prod`，独立网络，**不碰别人任何容器/网络/卷**）。

构建上下文是**仓库镜像目录** `/home/liangzhu/trainlive-src/`（`TRAINLIVE_REPO` 可覆盖），
由开发机 `rsync` 同步：`rsync -az --exclude deploy/certs/ --exclude deploy/secrets/ ./ cpu75:/home/liangzhu/trainlive-src/`

---

## 1. 拓扑与端口

```
浏览器/运维 ──HTTPS 15001──> nginx ──frontend──> api:8000 ──backend(internal)──> postgres
                                │                     │                              ▲
                                └ 唯一对外端口         └ /archive ← /share NFS         └ cron: pg_dump/保留策略/证书巡检
```

| 项 | 值 |
|---|---|
| 容器 | `trainlive-nginx` · `trainlive-api` · `trainlive-postgres` · `trainlive-cron` · **`trainlive-pull`** |
| 端口发布 | **`172.16.12.75:15001:443`**（仅 nginx 对外；api/postgres 只在内部网络） |
| 校园网入口 | **`https://10.26.15.53:15001`**（校园 1:1 NAT，实测直通、~30 ms） |
| 内网 / CP0 入口 | `https://172.16.12.75:15001` |
| 健康检查 | nginx `GET /health`→`200 ok`；应用 `GET /healthz`→`{"ok":true,"db":"ok"}`（均免认证） |
| 归档根（宿主） | `/share/users/liangzhu/trainlive-archive/`（`artifacts/ blobs/ manifests/ datasets/ backup/ logs/`） |
| 归档根（容器内） | `/archive`（api 与 cron 挂载） |
| 数据库 | `trainlive-postgres`，数据目录 = docker 命名卷 **`trainlive-prod_pg-data`**（根盘，**绝不放 /share**，F10） |
| **硬件拉取** | **`trainlive-pull`**（2026-10-10 新增）：cpu75 侧**主动** ssh 到 4 节点跑 `npu-smi`，每 30 s 一轮，**与训练无关**（不训练时也采） |

> ⚠️ **不要 bind `10.26.15.53`**：它不是本机地址，而是校园侧 1:1 NAT 转发到 `172.16.12.75`
> （实测：cpu75 上监听 16000，Mac 经 `10.26.15.53:16000` 可直连）。绑它必然失败。
> cpu75 自身访问 `10.26.15.53` 也不通（无 hairpin），服务端自检一律用 `172.16.12.75`。

## 2. 目录结构

```
deploy/
├── compose.yaml                  # 四个服务 + secrets + 命名卷 pg-data
├── Dockerfile                    # api 镜像（上下文=仓库根；多阶段 + 可选 wheelhouse）
├── Dockerfile.dockerignore       # BuildKit 用 <Dockerfile>.dockerignore 排除大件
├── config/
│   ├── nginx.conf                # TLS/gzip/http2 + basic auth 边界 + 反代
│   └── openssl-server.cnf        # CN=trainlive.cpu75.internal + 3 个 IP SAN
├── cron/run-scheduler.sh         # 容器内定时任务（备份/保留策略/证书巡检/水位）
├── scripts/
│   ├── initialize-deployment.sh  # 幂等：CA 复用签证书 + 生成 secrets + 归档目录 + compose 校验
│   ├── make-htpasswd.sh          # 生成 basic auth 口令文件（0600）
│   └── entrypoint-api.sh         # 把 /run/secrets/* 变成环境变量（口令不进 compose/env）
├── secrets/                      # 【不入库】htpasswd / htpasswd_password / pg_password / admin_token
├── certs/                        # 【不入库】ca.* + server.*（仅存在于 cpu75）
├── wheelhouse/                   # 【可选】离线 wheel（空则在线装 pypi）
├── www/index.html                # P0 静态占位页（现由 api 的 Web UI 取代，保留作回退）
├── P0-ACCEPTANCE.md / P1-ACCEPTANCE.md
└── README.md
```

## 3. 首次部署 / 更新 / 回滚

```bash
# 0) 开发机同步（不传私钥：certs/secrets 只在 cpu75 本地生成）
rsync -az --exclude deploy/certs/ --exclude deploy/secrets/ ./ cpu75:/home/liangzhu/trainlive-src/
rsync -az --exclude certs/ --exclude 'secrets/*' deploy/ cpu75:/home/liangzhu/trainlive-prod/

# 1) 初始化（幂等：已存在的一律保留）
ssh cpu75 'cd /home/liangzhu/trainlive-prod && ./scripts/initialize-deployment.sh'

# 2) 构建 + 启动（更新 api 后必须 reload nginx，原因见下方警告框）
ssh cpu75 'cd /home/liangzhu/trainlive-prod && docker compose build api && docker compose up -d && docker exec trainlive-nginx nginx -s reload'
ssh cpu75 'cd /home/liangzhu/trainlive-prod && docker compose ps'

# 3) 验收
curl -sk https://10.26.15.53:15001/healthz                 # {"ok":true,"db":"ok"}
curl -sk -o /dev/null -w '%{http_code}\n' https://10.26.15.53:15001/   # 401（未登录）
```

日常更新：

| 改了什么 | 命令 |
|---|---|
| `server/ web/ archiver/` 代码 | `docker compose build api && docker compose up -d api && docker exec trainlive-nginx nginx -s reload` |
| `config/nginx.conf` | `docker exec trainlive-nginx nginx -t && docker exec trainlive-nginx nginx -s reload` |
| `compose.yaml` | `docker compose up -d`（会按需重建） |
| `cron/run-scheduler.sh` | `docker compose up -d --force-recreate cron` |

回滚：

```bash
# 只回退到"静态占位页"（保留数据库与归档）
ssh cpu75 'cd /home/liangzhu/trainlive-prod && docker compose stop api cron && docker compose up -d nginx'
# 完全停掉（**永不加 -v**，-v 会删 pg-data 卷 = 全部实验元数据）
ssh cpu75 'cd /home/liangzhu/trainlive-prod && docker compose down'
# 恢复数据库（用 cron 每日备份）
zcat /share/users/liangzhu/trainlive-archive/backup/trainlive_<UTC>.sql.gz | \
  docker exec -i -e PGPASSWORD="$(ssh cpu75 cat /home/liangzhu/trainlive-prod/secrets/pg_password)" \
    trainlive-postgres psql -U trainlive -d trainlive
```

### ⚠️ 更新 api 后为什么必须 reload nginx

`config/nginx.conf` 用的是静态 `upstream trainlive_api { server api:8000; }`：域名在 **nginx 启动时解析一次**并缓存，
api 容器重建（`docker compose up -d api`）会换新 IP，nginx 却仍打旧 IP，于是：
容器内 `/healthz` 探针 200、`docker compose ps` 也显示 api healthy，但**经 nginx 的所有页面/片段请求 502**，
nginx 自身变 `unhealthy`。**2026-10-20 实测踩中过。**

立即恢复（一条命令，不用重启容器）：

```bash
ssh cpu75 'cd /home/liangzhu/trainlive-prod && docker exec trainlive-nginx nginx -s reload'
```

彻底修复（可选，本次未实施）：给 nginx 加 `resolver 127.0.0.11 valid=10s ipv6=off;`，
并把 `proxy_pass http://trainlive_api;` 换成变量形式（`set $up http://api:8000;` + `proxy_pass $up;`），
让 nginx 按 TTL 重新解析，从此不必手工 reload。

## 4. UI 访问控制（F12：**哪些路径豁免 basic auth**）

单一共享只读账号（`secrets/htpasswd`，0600，不入库；明文在 `secrets/htpasswd_password`）。
应用侧不做用户鉴权，只信任 nginx 注入的 `X-TL-User`（nginx 会覆盖客户端伪造值）。

| 路径 | basic auth | 谁在用 / 应用层鉴权 |
|---|---|---|
| `/health` | **免** | nginx 本地 200（负载均衡/探测） |
| `/healthz` | **免** | 应用健康（`{"ok":true,"db":"ok"}`） |
| `POST /api/v1/time` | **免** | 节点时钟校准（契约规定完全免鉴权） |
| `POST/PUT /api/v1/runs*`（GET 仍要） | **免** | 节点上报 A1–A8，`require_node`（Bearer） |
| `POST /api/v1/runs/{id}/blobs` | **免** | 节点上传配置/脚本 blob，Bearer |
| `POST /api/v1/archive/lease` | **免** | **v1.3** 节点原子领取作业，Bearer |
| `PUT /api/v1/archive/jobs/{id}/files` | **免** | M6 分块上传，Bearer |
| `POST /api/v1/archive/jobs/{id}/files/finalize` | **免** | 显式定稿，Bearer |
| `POST /api/v1/archive/jobs/{id}/progress` \| `/complete` | **免** | M7/M8，Bearer |
| `POST /api/v1/nodes/{id}/progress` | **免** | 节点进度，Bearer |
| **`GET /api/v1/archive/jobs`**（M2） | **要** | 服务端对 M2 **无 Bearer 校验** → 豁免即公开；仅 UI/运维用 |
| **`GET /api/v1/archive/jobs/{id}`**（M3） | **要** | 同上 |
| `/api/v1/**` 其余（Q1–Q15、M1/M4/M5/M9–M16、O2/O5/O6） | **要** | UI/运维 |
| `/`（Web UI + `/static`） | **要** | UI |

> **节点不得持有 UI 口令**（契约 v1.3 安全边界）：归档 agent 只用 Bearer token，
> **完全不调用 M2/M3**（作业信息由 `archive/lease` 响应给全）。
> 若将来服务端给 M2/M3 也加上 Bearer 校验，可把这两个 `location` 的 `auth_basic` 改为 `off`。

## 5. secrets 与证书

| 文件 | 用途 | 权限 |
|---|---|---|
| `secrets/htpasswd` | nginx basic auth（apr1） | 0600（**宿主机保持 0600**；容器内由 `entrypoint-nginx.sh` 复制成 `/etc/nginx/htpasswd` 0640 root:nginx 供 worker 读） |
| `secrets/htpasswd_password` | 上述账号的明文（转交使用者后建议删除） | 0600 |
| `secrets/pg_password` | PostgreSQL 口令（api 的 DSN 与 postgres 的 `_FILE`） | 0600 |
| `secrets/admin_token` | `X-TL-Admin-Token`（O3/O4/O6、M1 归档等管理动作） | 0600 |
| `certs/ca.{crt,key,srl}` | 内部 CA（**从 mlflow-prod 只读复制**） | key/srl 0600 |
| `certs/server.{crt,key}` | 服务端证书 `CN=trainlive.cpu75.internal` | key 0600 |

证书：SAN `DNS:trainlive.cpu75.internal, DNS:cpu75, IP:172.16.12.75, IP:10.26.15.53, IP:10.13.13.2`，
含 `extendedKeyUsage=serverAuth`（Apple 平台要求），有效期 **825 天**
（本次签发：2026-10-07 → 2029-01-09 UTC）。内部 CA 到 2036-09-30。

```bash
# 续签
ssh cpu75 'cd /home/liangzhu/trainlive-prod && rm -f certs/server.crt certs/server.key \
           && ./scripts/initialize-deployment.sh && docker compose up -d --force-recreate nginx'
# 换口令
ssh cpu75 'cd /home/liangzhu/trainlive-prod && FORCE=1 ./scripts/make-htpasswd.sh trainlive && docker compose up -d nginx'
```

> ⚠️ **实机踩坑（2026-10-08 已修）**：compose 的 `secrets:` 在**非 swarm** 模式下是 bind mount，
> **保留宿主机权限**（`mode:` 被忽略）。htpasswd 宿主 0600/uid 1002 → 容器内 nginx worker(uid 101)
> 读 `/run/secrets/htpasswd` 报 `Permission denied`，表现为**不带口令 401、带对口令反而 500**（UI 完全登不进）。
> 修法：`deploy/scripts/entrypoint-nginx.sh` 在容器启动时以 root 复制成 `/etc/nginx/htpasswd`
> （0640 root:nginx），`auth_basic_user_file` 指向它；宿主机文件权限**不变**。

客户端信任：导入 `/home/liangzhu/mlflow-prod/certs/ca.crt`（与 MLflow 同一张 CA）。
Python `requests` 不读系统信任库，需显式 `REQUESTS_CA_BUNDLE` / `SSL_CERT_FILE`。

## 6. 定时任务（`trainlive-cron` 容器）

容器内 sleep-loop 调度器（不依赖发行版 cron 包/外网），每日 `03:30` 执行：

1. `pg_dump | gzip` → `/archive/backup/trainlive_<UTC>.sql.gz`，保留 **7 天**；
2. 保留策略：删 `hw_samples` > **90 天**（`metric_points` 永久、`hw_rollup_1m` 永久，见契约 §6）；
3. 证书巡检：到期前 **30 天**告警；
4. 归档水位打印。

```bash
docker logs trainlive-cron --tail 50          # 看历次任务
docker compose exec cron bash /scripts/run-scheduler.sh   # 立即手工跑一轮（会进入循环，Ctrl-C 退出）
```

## 6. 硬件主动拉取（`trainlive-pull` 容器，2026-10-10 新增）

### 6.1 为什么有它

原架构是**纯 push**（节点 sidecar → cpu75）。两机训练时 launch 脚本按 F16
**只在 `NODE_RANK=0` 起 sidecar**，导致**第二台机器 8 张卡完全无记录**
（用户报告的问题 1）。用户决策改为**由 cpu75 侧发起 pull**，且要求
"和训练无关，不训练的时候也定时抽取"。

### 6.2 拓扑（4 节点共用入口 IP，靠端口区分）

| 节点 | SSH 入口 | 卡数 |
|---|---|---|
| cp0 | `172.16.9.20:60722` | 8 |
| npu1 | `172.16.9.20:60622` | 8 |
| npu5 | `172.16.9.20:60822` | 8 |
| npu6 | `172.16.9.20:60922` | 8 |

> ⚠️ 节点身份：`npu1/npu5/npu6` 的 `machine-id` 是镜像烘焙的**相同值**，
> **禁止**用它当节点主键；一律用**显式 `node_id`**。

### 6.3 专用受限密钥（**不复用人类登录密钥**）

- 专用 ed25519 密钥 `trainlive-pull@cpu75`；
- 节点 `authorized_keys` 条目**强制命令 + restrict**：
  `restrict,command="/usr/local/bin/npu-smi info" ssh-ed25519 AAAA… trainlive-pull@cpu75`
  → 该密钥**只能**跑 `npu-smi info`（禁止 pty/转发/agent，且请求的命令会被替换）；
- 私钥：宿主 `/home/liangzhu/trainlive-prod/pull/pull_key`（**0600**），
  容器内**只读**挂载到 `/run/trainlive/pull_key`；
- **密钥不得写入文档/日志/环境变量明文**。

### 6.4 运维命令

```bash
cd /home/liangzhu/trainlive-prod

docker compose logs --tail=30 pull          # 看采集轮次（每节点一行 "pull ok ... cards=8"）
docker compose restart pull                 # 重启采集器（不影响 api/训练）

# 手工采一轮（干跑，不写库）
docker compose run --rm --entrypoint python pull -m app.collector_pull --once --dry-run

# 看节点级样本累积
docker compose exec -T postgres psql -U trainlive -d trainlive -tAc \
  "SELECT node_id, count(*) FROM hw_samples WHERE run_id='__node_monitor__' GROUP BY node_id;"
```

### 6.5 设计要点（易踩坑）

- **节点级样本需要"宿主 run"**：`hw_samples.run_id` 有**外键 → `runs`**，
  所以"不训练时也采"不能写裸哨兵值。用一个固定伪 run
  `run_id='__node_monitor__'`（`project` 同名，列表页可按 project 过滤排除）。
  好在节点级硬件的取数 `list_nodes_hw_latest()`（`GET /api/v1/nodes/hw/latest`）**不按 run 过滤**，所以照样可见。
- **健康检查必须自己写**：本服务复用 `local/trainlive-api:0.1.0` 镜像，
  会**继承**镜像里的 `/healthz` HTTP 检查，但它**不监听任何端口** → 恒为 `unhealthy`。
  compose 里已覆盖为"查 `/proc` 里有没有 `collector_pull` 进程"
  （`python:3.12-slim` **没有** `pgrep`/`ps`，只能用纯 Python 读 `/proc/*/cmdline`）。
- **需要 `frontend` 网络**：`backend` 是 `internal`（无出网），
  要到 `172.16.9.20` 必须同时挂 `frontend`。
- **采集语义**：只采 **T1**（`npu-smi info`：功耗/温度/HBM/健康）。
  `util_pct` 为 `null`（T1 拿不到真实利用率）—— 遵守红线 **不用 0 冒充**。
  一轮约 22 s（4 节点**顺序** ssh，单节点 4.5–12.6 s），间隔 30 s。

## 7. 容量与落盘（F10）

| 数据 | 位置 | 说明 |
|---|---|---|
| PostgreSQL 数据 | docker 命名卷 `trainlive-prod_pg-data`（**根盘**） | `/share` 是 `nfs4 hard` 挂载，抖动会让写库进程 D 状态；根盘实测余 ~106 GB |
| 归档 blob（checkpoint 等） | `/share/users/liangzhu/trainlive-archive/artifacts`（1.4 TB 可用） | 重资产才放 NFS；配额 1.0 TB，入队前 `free - needed > 20% × total` 闸门 |
| 数据库备份 | `/share/.../backup/` | 每日 pg_dump，保留 7 天 |
| nginx 临时文件 | 容器内 + `proxy_max_temp_file_size 128m` 上限 | 大文件走流式，不落根盘 |

## 8. 排障

```bash
docker compose ps                                   # 四个容器都应 healthy
docker compose logs --tail=100 api                  # 应用日志
docker logs trainlive-nginx --since 10m | grep rt=  # 每请求耗时（rt= 总耗时 / urt= 上游耗时）
docker compose exec nginx nginx -t                  # 配置语法
docker compose exec api python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8000/healthz').read())"
curl -sk -u trainlive:<口令> https://172.16.12.75:15001/api/v1/capabilities | head -c 300
```
常见症结：
- **401 到处是** → 该路径需要 basic auth（见 §4 表）；节点通道用 Bearer，别混用。
- **`/healthz` 报 db 不通** → postgres 未 healthy 或口令不一致；`docker compose logs postgres`。
- **归档一直 queued** → 节点 agent 未领（lease），或 nginx 未豁免 `archive/lease`。
- **归档 `failed` + `checkpoint_not_ready`** → F13 判据没过（tracker 未更新/`.metadata` 缺失/分片数不足），等训练写完再重试。

## 9. 红线

1. 不修改 `mlflow-prod` 任何文件；不碰 `swanlab-*` / `bld-*` / `token-stats` / `liangzhu_blog` 的容器/网络/卷。
2. 不执行 `docker system prune`；不执行 `docker compose down -v`（会删 `pg-data`）。
3. `secrets/` 与私钥内容不得出现在输出、文档、日志或汇报里（只引用路径）；目录已 gitignore。
4. 归档源目录**默认不删**；`delete_source=true` 需 M1 传 `confirm_run_name` == run 名，且节点 agent 显式开 `--allow-delete-source`，删除方式只做 `rename` 为 `*.deleted.<ts>` 保留 24h。
5. 根盘余量有限（106 GB）：不要把 NFS 内容拷到根盘再传，不要给 api 挂大缓存目录。


## 发布 TensorBoard 训练机安装包

在仓库根目录用 Python 3.12 构建安装包。下面为 ARM64 和 x86_64 分别下载可用于 Linux 的依赖 wheel。如已有离线 wheelhouse，将对应 wheel 放到同名目录即可。

```bash
python3.12 -m pip wheel --no-deps --wheel-dir client/tensorboard/dist client/tensorboard
for arch in aarch64 x86_64; do
  python3.12 -m pip download --only-binary=:all: --python-version 3.12 \
    --platform "manylinux2014_$arch" --platform "manylinux_2_28_$arch" \
    --dest "client/tensorboard/dist/wheelhouse-linux-$arch-cp312" 'tensorboard>=2.18,<3'
done
python3.12 client/tensorboard/install/build_bundle.py --ca-file /path/to/public/ca.crt
(cd web/static/agent-install && sha256sum -c SHA256SUMS)
```

使用公开受信任证书的部署可以省略 `--ca-file`。输出放在 `web/static/agent-install/`，随 `COPY web/` 进入 API 镜像。生成的归档和校验文件由发布构建提供，源码仓库仅跟踪安装页面和脚本。构建服务器从 Git 拉取代码时，应在构建镜像前生成包，或将已校验的发布包同步到同一目录。

升级已有部署时，用 `server/migrations` 自动应用 `007` 至 `009`。这些迁移复用早期生产扩展的表及字段。保持现有数据库卷、归档路径及网页账号文件，检查现有 Compose override 指向的新 API 镜像。需要全局实例管理权限时，通过 Compose 的 `TRAINLIVE_INSTANCE_ADMINS` 配置逗号分隔的网页用户名。Nginx 使用本仓库对应的代理规则，为训练机注册、心跳和下载放行，同时由 API 校验上传凭据。既有固定节点的用户继续使用原配置；旧机器身份服务的运维脚本位于 `deploy/tensorboard-machine/`。

在切换后的服务上检查 `/healthz`、账户页、安装页、ARM64/x86_64 下载与校验。用一个测试 API Key 完成注册、写入 TensorBoard 标量、核对曲线与终态，再验证固定节点的主令牌及已经登记的备用令牌。用户操作见 [TrainLive 用户手册](../docs/tensorboard-user-guide.md)。
