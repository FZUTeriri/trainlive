# P0 验收报告 — trainlive-prod（nginx + TLS + 15001 + 校园 NAT 进路）

- 执行时间：**2026-10-08 00:49–00:52 CST**（部署于 00:49:32 CST）
- 执行人：teammate `cpu75-infra`（task-4）
- 部署机：cpu75 `172.16.12.75`（openEuler 22.03 aarch64，Docker 29.2.1，compose v5.6.0）
- 部署目录：`/home/liangzhu/trainlive-prod/`（compose 项目 `trainlive-prod`）
- **结论：验收项 1–6 全部通过。**

---

## 一、验收项与原始输出

### ① cpu75 上 `docker compose ps` → nginx healthy ✅

```
$ ssh cpu75 'cd /home/liangzhu/trainlive-prod && docker compose ps'
NAME              IMAGE          COMMAND                   SERVICE   CREATED          STATUS                    PORTS
trainlive-nginx   nginx:alpine   "/docker-entrypoint.…"   nginx     28 seconds ago   Up 28 seconds (healthy)   80/tcp, 172.16.12.75:15001->443/tcp
```
补充（进程稳定性，`docker inspect`）：`restarts=0 created=2026-10-07T16:49:32Z started=2026-10-07T16:49:32Z status=running`
→ **容器自启动以来零重启、零退出**（`docker events` 中除 healthcheck 的 `exec_create/exec_die exitCode=0` 外无其他事件）。

### ② cpu75 本机 `curl https://172.16.12.75:15001/health` → 200 ✅

```
$ ssh cpu75 'curl -sk -o /dev/null -w "%{http_code}" https://172.16.12.75:15001/health'
200
```
（同一命令带耗时：`code=200 total=0.009541s`）

### ③ **【核心】Mac 侧 `curl https://10.26.15.53:15001/health` → 200 + 耗时** ✅

```
$ curl -sk -o /dev/null -w '%{http_code} %{time_total}' https://10.26.15.53:15001/health
200 0.027427
```
连续 5 次（证明稳定，非偶发）：
```
  run1: 200 0.144907s     # 首次含冷启动 TLS 握手
  run2: 200 0.030499s
  run3: 200 0.052565s
  run4: 200 0.030289s
  run5: 200 0.026814s
```
分项耗时（Mac → 10.26.15.53:15001，5 次）：
```
try1 code=200 dns=0.001936s conn=0.009249s tls=0.050561s ttfb=0.094150s total=0.094293s
try2 code=200 dns=0.001963s conn=0.017061s tls=0.029691s ttfb=0.037187s total=0.037344s
try3 code=200 dns=0.001693s conn=0.008429s tls=0.022799s ttfb=0.030342s total=0.030490s
try4 code=200 dns=0.001969s conn=0.008089s tls=0.021912s ttfb=0.030420s total=0.030560s
try5 code=200 dns=0.001697s conn=0.007991s tls=0.022221s ttfb=0.029505s total=0.029653s
```
同进路对照（mlflow-prod 的 15000，同一台机、同一 NAT）：
```
  mlflow: 200 0.030672s
```
→ **平台入口延迟与 mlflow 同量级（~30 ms），校园 NAT 进路确认打通。**
（旁证：nginx 访问日志记录的客户端 IP 为 `10.26.48.168`，即校园 NAT 后的来源地址。）

### ④ `curl https://10.26.15.53:15001/ | head` → 占位页 ✅

```
$ curl -sk https://10.26.15.53:15001/ | head
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>trainlive · P0 部署占位页</title>
<style>
  :root { color-scheme: light dark; }
  body { margin: 0; padding: 3rem 1.5rem; font: 16px/1.65 -apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; }
  main { max-width: 46rem; margin: 0 auto; }
  h1 { font-size: 1.6rem; margin: 0 0 .4rem; }
  .tag { display: inline-block; padding: .12rem .55rem; border-radius: 999px; font-size: .78rem; font-weight: 600;
```
页面响应元数据：
```
code=200 ver=2 bytes=3184 ttfb=0.032076s total=0.032231s content_type=text/html
```

### ⑤ 证书信息（`openssl s_client`，cpu75 侧按验收命令原样执行）✅

```
$ ssh cpu75 'openssl s_client -connect 172.16.12.75:15001 -servername trainlive.cpu75.internal </dev/null 2>/dev/null | openssl x509 -noout -subject -ext subjectAltName'
subject=CN = trainlive.cpu75.internal, O = Internal ML Platform
X509v3 Subject Alternative Name: 
    DNS:trainlive.cpu75.internal, DNS:cpu75, IP Address:172.16.12.75, IP Address:10.26.15.53, IP Address:10.13.13.2
```
Mac 侧（经校园 NAT 同一张证书）+ 完整字段：
```
subject=CN=trainlive.cpu75.internal, O=Internal ML Platform
issuer=CN=MLflow Internal CA, O=Internal ML Platform
notBefore=Oct  7 16:49:27 2026 GMT
notAfter=Jan  9 16:49:27 2029 GMT
X509v3 Basic Constraints: critical → CA:FALSE
X509v3 Key Usage: critical → Digital Signature, Key Encipherment
X509v3 Extended Key Usage: TLS Web Server Authentication
Protocol: TLSv1.3   Cipher: TLS_AES_256_GCM_SHA384
```
用内部 CA 做链校验（**与 mlflow 同法对照**）：
```
$ echo | openssl s_client -connect 10.26.15.53:15001 -servername trainlive.cpu75.internal -CAfile ca.crt | grep 'Verify return code'
Verify return code: 0 (ok)          # trainlive

$ echo | openssl s_client -connect 10.26.15.53:15000 -servername mlflow.cpu75.internal  -CAfile ca.crt | grep 'Verify return code'
Verify return code: 0 (ok)          # mlflow（对照，同一张 CA）
```
> 不带 `-CAfile` 时为 `Verify return code: 21 (unable to verify the first certificate)` —— **预期行为**（自签内部 CA 未进客户端信任库），与 mlflow 现状一致；导入 `ca.crt` 后即为 0 (ok)。

### ⑥ mlflow-prod 零影响证明 ✅

```
$ ssh cpu75 'cd /home/liangzhu/mlflow-prod && docker compose ps'
NAME              IMAGE                                       COMMAND                   SERVICE    CREATED       STATUS                 PORTS
mlflow-nginx      nginx:alpine                                "/docker-entrypoint.…"   nginx      3 days ago    Up 3 days (healthy)    80/tcp, 10.13.13.2:15000->443/tcp, 172.16.12.75:15000->443/tcp
mlflow-postgres   repo.swanlab.cn/self-hosted/postgres:16.1   "docker-entrypoint.s…"   postgres   4 days ago    Up 4 days (healthy)    5432/tcp
mlflow-server     local/mlflow-auth:3.16.1-arm64              "/usr/local/bin/mlfl…"   mlflow     9 hours ago   Up 9 hours (healthy)   5000/tcp
```
```
$ ssh cpu75 'curl -sk -o /dev/null -w "mlflow /health code=%{http_code} total=%{time_total}s\n" https://172.16.12.75:15000/health'
mlflow /health code=200 total=0.011681s
```
**源目录未被写入**（`cp -p` 只读复制，mtime 全为部署前的 10-03/10-04）：
```
-rw-r--r-- ca.crt     2026-10-03 15:57:05.960716706 +0800
-rw------- ca.key     2026-10-03 15:57:05.956716435 +0800
-rw------- ca.srl     2026-10-04 10:19:17.410955932 +0800
-rw-r--r-- server.crt 2026-10-04 10:19:17.414956203 +0800
-rw------- server.key 2026-10-04 10:19:17.398955121 +0800
/home/liangzhu/mlflow-prod        mtime=2026-10-04 09:32:42
/home/liangzhu/mlflow-prod/certs  mtime=2026-10-04 10:19:17
/home/liangzhu/mlflow-prod/compose.yaml mtime=2026-10-04 10:25:08
```
全机容器状态（只有 `trainlive-nginx` 是新增，其余 uptime 均保持原值）：
```
bla-api-dev Up 2 months | bld-api-main Up 4 weeks | bld_api_mgnt Up 7 days (healthy)
bldapi-mysql Up 2 months | bldapi-nginx Up 2 months | bldapi-redis Up 2 months
bld-portal Up 7 weeks | liangzhu_blog Up 3 months | liangzhu_easy-dataset Up 3 months
mlflow-nginx Up 3 days | mlflow-postgres Up 4 days | mlflow-server Up 9 hours
swanlab-* Up 4 days (6 个 healthy) | token-stats Up 5 weeks (healthy)
zhangjie_huawei-admin Up 2 months
trainlive-nginx Up 28 seconds (healthy)      ← 本次新增
```

---

## 二、附加验证（超出必验项）

| 项 | 命令 | 结果 |
|---|---|---|
| HTTP/2 | `curl -sk -o /dev/null -w '%{http_version}'` | `ver=2` ✅ |
| gzip | `curl -sk --compressed -H 'Accept-Encoding: gzip'` | 3184 B → **1753 B** ✅ |
| `/api/` 的 P0 语义 | `curl -sk https://10.26.15.53:15001/api/ping` | `503 trainlive P0: api service not deployed yet (arrives in P1)`（预期） |
| 初始化脚本幂等 | 二次运行 `./scripts/initialize-deployment.sh` | `keeps existing certs/*`，`certs/server.crt: OK`，`compose config OK`，exit=0 ✅ |
| 已发布端口 | `docker inspect` / `compose ps` | 仅 `172.16.12.75:15001->443`（未绑 10.26.15.53） ✅ |
| 网络隔离 | `docker network ls` | 新增 `trainlive-prod_default`，未加入/改动他人网络 ✅ |

初始化脚本首次运行原始输出（关键片段）：
```
== trainlive-prod initialize (project=/home/liangzhu/trainlive-prod) ==
  permissions normalized (config/ www/ 0644, scripts/ 0755)
  copied ca.crt <- /home/liangzhu/mlflow-prod/certs/ca.crt (source untouched)
  copied ca.key <- /home/liangzhu/mlflow-prod/certs/ca.key (source untouched)
  copied ca.srl <- /home/liangzhu/mlflow-prod/certs/ca.srl (source untouched)
  signing server certificate (CN=trainlive.cpu75.internal, 825 days)
Signature ok
subject=CN = trainlive.cpu75.internal, O = Internal ML Platform
Getting CA Private Key
  -- chain verify --
certs/server.crt: OK
  -- certificate --
subject=CN = trainlive.cpu75.internal, O = Internal ML Platform
issuer=CN = MLflow Internal CA, O = Internal ML Platform
notBefore=Oct  7 16:49:27 2026 GMT
notAfter=Jan  9 16:49:27 2029 GMT
X509v3 Subject Alternative Name: 
    DNS:trainlive.cpu75.internal, DNS:cpu75, IP Address:172.16.12.75, IP Address:10.26.15.53, IP Address:10.13.13.2
  -- key perms (paths only, never contents) --
    -rw-r--r-- ca.crt   -rw------- ca.key   -rw------- ca.srl
    -rw-r--r-- server.crt   -rw------- server.key
  compose config OK
== initialized: /home/liangzhu/trainlive-prod ==
INIT_EXIT=0
```
> 密钥内容从未被打印（只输出 `ls -l` 的权限列）。

---

## 三、未通过 / 未做的项

1. **`10.13.13.2:15001`（WireGuard 侧入口）未发布** —— 任务只要求 `172.16.12.75:15001`；如需 VPN 侧访问，在 compose 追加一行即可（README 已写）。当前 VPN 侧访问 `10.26.15.53:15001` 亦可（同一 NAT 进路）。
2. **`/api/` 反代未启用** —— 按任务要求 P0 只部署 nginx，API 属 P1（现状 503 为预期）。
3. **浏览器 UI 实测未做** —— 无图形浏览器会话；已用 `curl`（HTTP/2 + gzip + 证书链）与 `openssl s_client` 覆盖等价链路验证。真机浏览器打开 `https://10.26.15.53:15001` 属用户侧最终确认项。
4. **CP0 侧访问 `172.16.12.75:15001` 未验证** —— 属 task-1 范围；同机同网段且 15000 已验证可达，风险低。
