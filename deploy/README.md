# trainlive-prod 部署说明（P0）

自建训练可视化平台的部署目录。**P0 阶段只部署 nginx**（TLS 终止 + 静态占位页 + `/health`）；
业务 API 与数据库在 P1 加入（见文末「P1 预留」）。

部署机：**cpu75**（openEuler 22.03 aarch64 / Docker 29.2.1 + compose v5.6.0），
部署目录 **`/home/liangzhu/trainlive-prod/`**（与 `mlflow-prod` 平级，compose 项目名 `trainlive-prod`，独立网络）。

---

## 1. 入口与端口

| 项 | 值 |
|---|---|
| 容器 | `trainlive-nginx`（`nginx:alpine`，`restart: unless-stopped`） |
| 端口发布 | **`172.16.12.75:15001:443`** |
| 校园网入口（日常） | **`https://10.26.15.53:15001`** |
| 内网 / CP0 入口 | `https://172.16.12.75:15001` |
| VPN 侧（未发布，需要时加） | `https://10.13.13.2:15001`（compose 里追加 `"10.13.13.2:15001:443"` 即可） |
| 健康检查 | `GET /health` → `200 ok`（容器 healthcheck 亦用此路径） |
| P0 期间 `/api/` | 返回 **503**，这是预期行为（API 属 P1） |

> ⚠️ **不要 bind `10.26.15.53`**：它**不是 cpu75 的网卡地址**，而是校园侧 1:1 NAT 转发到
> `172.16.12.75`（实测：在 cpu75 上监听 16000，Mac 经 `10.26.15.53:16000` 可直连成功）。
> 绑它必然失败（`cannot assign requested address`）。同时 cpu75 **自身访问 `10.26.15.53` 不通**
> （无 hairpin NAT），所以服务端自检脚本一律用 `172.16.12.75`。

## 2. 目录结构

```
deploy/
├── compose.yaml                     # 项目 trainlive-prod（P0：仅 nginx）
├── config/
│   ├── nginx.conf                   # TLS/gzip/http2/超时/timed 日志；P1 的 /api/ 反代已写好（注释态）
│   └── openssl-server.cnf           # CN=trainlive.cpu75.internal + 3 个 IP SAN
├── scripts/
│   └── initialize-deployment.sh     # 幂等：拷 CA → 签证书 → 校验链 → 校验 compose
├── www/index.html                   # P0 占位页
├── certs/                           # 【生成物，不入 git】ca.crt/ca.key/ca.srl/server.crt/server.key
├── P0-ACCEPTANCE.md                 # P0 验收原始输出
└── README.md
```

## 3. 首次部署（在 Mac 上执行）

```bash
cd /Users/zliang/training-live/trainlive/deploy
# 1) 同步到 cpu75（certs/ 不同步：私钥只在 cpu75 本地生成，绝不经过本机）
rsync -az -e ssh ./ cpu75:/home/liangzhu/trainlive-prod/
# 2) 在 cpu75 上初始化（拷 CA 副本 + 签证书 + 校验）并启动
ssh cpu75 'cd /home/liangzhu/trainlive-prod && ./scripts/initialize-deployment.sh && docker compose up -d'
# 3) 验收
ssh cpu75 'cd /home/liangzhu/trainlive-prod && docker compose ps'
curl -sk -o /dev/null -w '%{http_code} %{time_total}\n' https://10.26.15.53:15001/health   # → 200
```

## 4. 日常更新与回滚

```bash
# 改配置后（nginx.conf）：同步 → 校验 → reload（不断连接）
rsync -az -e ssh ./ cpu75:/home/liangzhu/trainlive-prod/
ssh cpu75 'docker exec trainlive-nginx nginx -t && docker exec trainlive-nginx nginx -s reload'
# 改 compose.yaml 后：
ssh cpu75 'cd /home/liangzhu/trainlive-prod && docker compose up -d'   # 会重建容器
# 回滚（P0 无持久化数据，直接停/删即可；**永不加 -v**）
ssh cpu75 'cd /home/liangzhu/trainlive-prod && docker compose down'
```

常用命令：

```bash
ssh cpu75 'cd /home/liangzhu/trainlive-prod && docker compose ps'          # 状态
ssh cpu75 'cd /home/liangzhu/trainlive-prod && docker compose logs -f'     # 日志
ssh cpu75 'docker logs trainlive-nginx --since 10m 2>&1 | grep rt='       # 看每个请求真实耗时
ssh cpu75 'curl -sk -o /dev/null -w "%{http_code}\n" https://172.16.12.75:15001/health'
```

## 5. 证书

| 项 | 值 |
|---|---|
| 证书 / 私钥 | `certs/server.crt`（0644） / `certs/server.key`（0600）—— 仅存在于 cpu75，已 gitignore |
| 主题 | `CN=trainlive.cpu75.internal, O=Internal ML Platform` |
| 签发者 | **`CN=MLflow Internal CA`**（与 mlflow-prod 同一张 CA，客户端已信任则无需再装） |
| SAN | `DNS:trainlive.cpu75.internal, DNS:cpu75, IP:172.16.12.75, IP:10.26.15.53, IP:10.13.13.2` |
| 扩展 | `basicConstraints=critical,CA:FALSE`、`keyUsage=critical,digitalSignature,keyEncipherment`、`extendedKeyUsage=serverAuth` |
| 有效期 | **2026-10-07 16:49:27 UTC → 2029-01-09 16:49:27 UTC**（= CST 2029-01-10 00:49:27，825 天） |
| CA 到期 | 2036-09-30 |
| CA 来源（只读） | `/home/liangzhu/mlflow-prod/certs/{ca.crt,ca.key,ca.srl}` |

**续签**（证书到期前或 SAN 变更时）：

```bash
ssh cpu75 'cd /home/liangzhu/trainlive-prod && rm -f certs/server.crt certs/server.key \
           && ./scripts/initialize-deployment.sh \
           && docker compose up -d --force-recreate nginx'
```

**客户端信任**：导入内部 CA（cpu75 `/home/liangzhu/mlflow-prod/certs/ca.crt`，或 `scp cpu75:.../ca.crt .`）。
只装系统信任库对 Python `requests` 无效，需显式设 `REQUESTS_CA_BUNDLE` / `SSL_CERT_FILE` 指向该 `ca.crt`。

> ⚠️ **CA 序列号协调**：`certs/ca.srl` 是从 mlflow-prod **复制**来的副本，本次签发自增了它。
> 若将来**重新签发 mlflow-prod 的证书**（那边仍持有旧的 `ca.srl`），理论上存在序列号重复的可能。
> 处理方式：重签 mlflow 证书前先递增其 `ca.srl`（或删除后 `-CAcreateserial`），或统一由一处签发。
> 另：**严禁改动 `/home/liangzhu/mlflow-prod/` 下任何文件**，本平台的 CA 只用 `cp` 只读复制。

## 6. 红线（本目录所有操作必须遵守）

1. 不修改 `mlflow-prod` 任何文件；不碰 `swanlab-*` / `bld-*` / `token-stats` / `liangzhu_blog` 的任何容器、网络、卷。
2. 不执行 `docker system prune`；不执行 `docker compose down -v`。
3. `certs/` 下私钥内容不得出现在任何输出、文档、日志或汇报中（只引用路径）；`certs/` 已在 `.gitignore`。
4. 端口只选已核实空闲的（`15001` 已核实；`20000/20081` 已被占用，勿用）。
5. 根盘仅剩约 106 GB、`/share` 为 `hard` 挂载的 NFS —— 大文件与归档走 `/share/users/liangzhu/trainlive-archive/`，数据库永远放本地卷。

## 7. P1 预留（由 Lead 接手，勿在 P0 提前启用）

- `compose.yaml` 增加 `api`（上游名 **`trainlive-api:8000`**）与 `postgres` 服务；建议拆 `frontend` / `backend(internal: true)` 双网。
- `config/nginx.conf` 中已备好 `/api/` 与 `/` 的反代段（注释态）：删除 P0 临时的 `503` 段，取消注释即可。
  `/api/` 反代特意设 `proxy_buffering off`，便于后续 SSE 实时推送。
- 训练侧（CP0）无公网 PyPI，客户端须为零依赖/纯标准库。
- **P0 验收证据**见 [P0-ACCEPTANCE.md](P0-ACCEPTANCE.md)。
