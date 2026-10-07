# cpu75 部署侧实机核实报告（task-2）

- 侦察员：`cpu75-infra`（Team Lead: `lead`）
- 核实时间：**2026-10-08 00:31–00:40 CST**（所有命令均在本机 `ssh` 到 cpu75 实机执行，非纸面推断）
- 目标机：cpu75 = `10.26.15.53`(ssh/校园网) = `172.16.12.75`(bond0) / `172.16.13.75`(bond1) / `10.13.13.2`(wg0)
- 红线遵守情况：**未改动任何现有容器/网络/卷/端口/配置**；未执行 `docker system prune`；写操作仅 ① `/share/users/liangzhu/` 下临时文件+候选归档目录 touch/mkdir/write 并**当场全部删除**（已复核无残留），② `docker pull python:3.12-slim`，③ 一个 30 秒生命周期的临时 TCP 监听端口 16000（已关闭，`ss` 复核端口已释放）。**未输出任何 secrets 内容。**

---

## 一、结论摘要（10 条）

1. **资源极其充裕，不是瓶颈**：128 核（load 8.0）、502 GiB 内存（可用 459 GiB）、根盘 `/` 407G 中已用 281G / **剩 106G**；`/share` NFS 6.0T 中 **剩 1.4T**（inode 仅用 1%）。→ 平台可放心按 2–4 CPU / 4–8 GiB 量级申请配额。
2. **端口首选 `15001`（HTTPS）**：`15001/15002/16000/17000/18000/19000/8080` 全部 `BIND_OK`；`20000/20081` 已占用。15001 与 mlflow 的 15000 相邻好记，建议定为平台入口，`15002` 留作后续服务。
3. **`10.26.15.53` 不是 cpu75 的网卡地址，而是校园侧 1:1 NAT**（`ip -br addr` 中不存在该地址）。实测：在 cpu75 上临时监听 `172.16.12.75:16000`，从 Mac 访问 `10.26.15.53:16000` **连接成功**（cpu75 侧看到来源 `10.26.48.168`）。→ **新端口无需任何 NAT/防火墙报备即可从校园网访问；但容器/证书里绝不能 `bind 10.26.15.53`（会 `cannot assign requested address`），只能绑 `172.16.12.75` / `0.0.0.0`。**
4. **证书直接复用 mlflow 的内部 CA**：`/home/liangzhu/mlflow-prod/certs/{ca.crt,ca.key,ca.srl}` 齐备、`ca.key` 为 liangzhu 0600 可读；CA 有效期至 **2036-09-30**。新证书 SAN 照抄现有写法（`IP:172.16.12.75`、`IP:10.26.15.53`、`IP:10.13.13.2`、`DNS:cpu75`）即可被**已经导入过该 CA 的浏览器/客户端直接信任**，零额外信任安装成本。
5. **`mlflow.cpu75.internal` 等内部域名不解析**（`getent hosts` 无结果）→ 证书 SAN 必须**以 IP 为主**，UI 里也不要出现域名链接，否则必然踩证书不匹配。
6. **镜像可构建**：`docker pull python:3.12-slim` 经 registry-mirrors **33.5 秒成功**（45.7MB 压缩 / 205MB，`linux/arm64`）；`docker.io` 直连 **不可达**（curl exit 28），但 6 个 mirror 中实测 3 个 `/v2/` 返回 401（可达）。本地已有可复用基础镜像：`python:3.12-slim`、`nginx:alpine`、`nginx:1.28-alpine`、`node:22-alpine`/`node:22-bookworm-slim`/`node:24-bookworm-slim`、`alpine:3.20`、`redis:7-alpine`、`repo.swanlab.cn/self-hosted/postgres:16.1`(625MB)。
7. **容器内 pip 联网可用**：`python:3.12-slim` 内 `pip download six` 走 pypi.org 默认源成功（~3s），走清华镜像也成功（~3s）；阿里云镜像主机侧 10s 超时。主机侧 `pypi.org/simple/` HTTP 200 / 1.68s。→ **能在线构建；但建议仍做 wheelhouse 离线可复现构建**（见第三节）。
8. **DB 必须落在根盘本地 docker 卷，绝不能放 `/share` NFS**：`/share` 是 `nfs4 / 172.16.8.211:/openclaw_share`，挂载参数 **`hard`**、`sec=sys`、rsize/wsize=256K、经 **bond1(172.16.13.75)** 出去。hard 挂载下一次 NFS 抖动就会让写库进程进入不可中断 D 状态并拖垮整个 UI；且 NFS 上 SQLite WAL 锁不可靠。根盘 106G 余量足够（参照：mlflow 的 PG 卷 1 年才 104.8MB）。
9. **归档根目录定 `/share/users/liangzhu/trainlive-archive`，已验证可写**：`touch` 3ms、`mkdir` 2ms、写 8 MiB 20ms（父目录 liangzhu 可写，NFS 上容器 root 可写——mlflow 的工件全是 `0:0` 属主）。**该目录当前不存在，需部署时创建**（本次探测已建后即删，无残留）。
10. **定时/备份没有 root cron 可用，但有既有先例可抄**：`crontab -l` 对 liangzhu 明确拒绝（`You (liangzhu) are not allowed to use this program`），`/etc/systemd/system` root 属主且 `sudo` 需密码。cpu75 上 **`swanlab-logrotate` 容器就是用容器内 `cron` 做定时任务**——平台备份/降采样应照此用**sidecar cron 容器**，而不是依赖宿主机定时器。

---

## 二、逐项实测证据

### 项 1｜资源与容量

```bash
ssh cpu75 'hostname; uname -a; head -5 /etc/os-release; nproc; free -g; uptime; df -h / /share; df -i / /share'
```
```
cpu75
Linux cpu75 5.10.0-216.0.0.115.oe2203sp4.aarch64 #1 SMP ... aarch64
NAME="openEuler" VERSION="22.03 (LTS-SP4)"
128
              total  used  free shared buff/cache available
Mem:            502    42   273      4        193       459
 00:31:08 up 210 days,  8:44,  load average: 8.01, 7.93, 7.75
/dev/mapper/openeuler-root    407G  281G  106G  73% /
172.16.8.211:/openclaw_share  6.0T  4.7T  1.4T  78% /share
/dev/mapper/openeuler-root      27140096 4254460    22885636      16% /
172.16.8.211:/openclaw_share 25769803776 6599987 25763203789       1% /
```

块设备只有一块盘，**没有可用的第二块本地盘**：
```
sda 446.1G
├─sda1 1G vfat /boot/efi   ├─sda2 1G ext4 /boot   └─sda3 444.1G LVM2_member
  ├─openeuler-root 414.1G ext4 /        └─openeuler-var_log 30G ext4 /var/log
```

`/share` 挂载细节（**`hard` 是最大风险点**）：
```
172.16.8.211:/openclaw_share on /share type nfs4 (rw,relatime,vers=4.2,rsize=262144,wsize=262144,
  namlen=255,hard,proto=tcp,timeo=600,retrans=2,sec=sys,clientaddr=172.16.13.75,local_lock=none,addr=172.16.8.211)
```
`/share/users/liangzhu/` 现有内容：`codex(5.9M) huawei-admin huawei-db huawei-reports huawei-reports-web mlflow-backup(40K) mlflow-data(64K) self-hosted(2.2M) .ssh .cache` 等，**无 `trainlive-archive`**（可安全新建）。
`/share/users/liangzhu/mlflow-data/artifacts` 实测仅 32K，`mlflow-backup` 40K。

**写入与延迟实测（含创建+删除，已复核无残留）**：
```bash
PROBE=.trainlive-write-probe.$$; touch "$PROBE"; rm -f "$PROBE"
mkdir -p trainlive-archive; dd of=trainlive-archive/.write-probe.$$ bs=1M count=8; rm -f ...; rmdir trainlive-archive
```
```
parent writable=yes
touch ok, elapsed_ms=3
mkdir ok, elapsed_ms=2   →  drwxrwxr-x liangzhu liangzhu trainlive-archive
write 8MiB elapsed_ms=20
archive dir removed ok / (clean, no residue)
```
**含义**：归档根目录可写、小文件延迟低；但 NFS 的**可用性**与**原子性**仍不能等同于本地盘 → 大文件归档放这里，DB 与队列状态不放这里。

### 项 2｜端口与网络

**监听端口全量（`ss -tln`，已剔除纯 loopback 临时口）**：

| 端口 | 谁在用 | 端口 | 谁在用 |
|---|---|---|---|
| 22 | sshd | 9000/9001 | swanlab-minio（仅容器内，见下注） |
| 1717 | 未识别服务（`*:1717`） | 9090 | 仅 127.0.0.1 |
| 3000 | bld-api-main 容器 | 9100 | 宿主机进程（未见 exporter 进程名） |
| 3300 | 容器 | 9190 | 容器 |
| 5432 | 容器（swanlab/mlflow PG 仅容器内）| 13000 | bla-api-dev 容器 |
| 5672 | 容器（rabbitmq）| 15000 | **mlflow-nginx**（172.16.12.75 与 10.13.13.2 两个 IP） |
| 6379 | 容器（redis）| 15672 | 容器（rabbitmq mgmt） |
| 7890/7891 | 仅 127.0.0.1（本机代理）| 18080 | bldapi-nginx 容器 |
| 8000 | 容器 | 18788 | 宿主机进程 |
| 8082 | 容器 | 18800 | liangzhu_blog 容器 |
| 8088 | token-stats 容器 | 20000 / 20081 | 已占用（BIND 失败） |
| 8090 / 8091 | 容器 | 27018 | 容器（mongo） |
| 8300 | swanlab-traefik 容器 | 28080 | bld_api_mgnt 容器 |
| 8888 | bld-portal 容器 | 57685 | 172.16.12.75 上某进程 |
| 8899 | python3（pid 1777931）| UDP 51820/323 | wg-easy / chronyd |

**候选端口绑定实测（瞬时 bind，无文件写入）**：
```
0.0.0.0:8080   BIND_OK (free)      0.0.0.0:18000  BIND_OK (free)
0.0.0.0:15001  BIND_OK (free)      0.0.0.0:19000  BIND_OK (free)
0.0.0.0:15002  BIND_OK (free)      0.0.0.0:20000  BUSY: [Errno 98]
0.0.0.0:16000  BIND_OK (free)      0.0.0.0:20081  BUSY: [Errno 98]
0.0.0.0:17000  BIND_OK (free)
```
→ **15001 复核为空闲**（原任务给出的初步判断成立）。

**网卡 / IP / 路由**：
```
ip -br addr: bond0 172.16.12.75/24 | bond1 172.16.13.75/24 | wg0 10.13.13.2/24
             docker0 172.17.0.1(DOWN) | br-* 172.18–172.28（11 个项目网桥，其中 4 个 DOWN）
ip route:    default via 172.16.12.254 dev bond0        # 主
             default via 172.16.13.254 dev bond1 metric 300
             172.16.8.0/24 dev bond1 scope link metric 300   # ← /share(NFS) 走这条
bond0: IEEE 802.3ad, 两 slave 各 25000 Mbps, MII up
/etc/hosts: 172.16.12.75 cpu75
```
**含义**：`/share` 读写经 bond1 → 172.16.8.211；bond1/NFS 侧故障会影响所有 bind-mount 了 `/share` 的容器（包括平台归档服务）。

**10.26.15.53 的性质（关键）**：
```bash
# cpu75 上临时监听 30s（已自动退出，ss 复核 16000 已释放）
python3 -c "socket.bind(('172.16.12.75',16000)); listen; accept..."
# Mac 侧
nc 10.26.15.53 16000   →  TRAINLIVE_PROBE_OK        (成功)
```
```
cpu75 侧输出：ACCEPTED from ('10.26.48.168', 65299)    # 来源被校园 NAT 改写
ss -tln | grep :16000 → (16000 free again, no residue)
```
其他旁证：`nc -z` 对 `10.26.15.53` 的 22/15000/8088/6379/8300/3300/20000 **全部 OPEN**，对 15001/15555/15999/43210/55555 全部立即 **refused(exit=1)**（RST 穿透 → 说明是 1:1 转发而非按端口白名单，未监听的口自然是 RST）。
反向：**cpu75 自己访问 `10.26.15.53` 任何端口都不通**（无 hairpin NAT）→ 服务端/容器/CP0 一律用 `172.16.12.75`。

**含义**：新服务只要 `ports: - "172.16.12.75:15001:443"`，校园网用户即可用 `https://10.26.15.53:15001` 访问，**不需要报备端口**；但如果要做 IP 白名单，看到的客户端 IP 是 NAT 后的校园地址（Mac 实测为 `10.26.48.168`），不是终端真实 IP → 鉴权应基于账号/token，而不是 IP。

### 项 3｜镜像与构建 / 联网

```bash
docker version  → client=29.2.1 server=29.2.1 api=1.53
docker compose version → v5.6.0
docker buildx version  → v0.17.1
docker info    → Storage Driver: overlayfs (io.containerd.snapshotter.v1), Docker Root Dir: /var/lib/docker,
                 log-driver json-file (max-size 100m, max-file 3), ipv6 false, dns 114.114.114.114/8.8.8.8
docker system df → Images 113(26 active) 162.7GB, reclaimable 109.8GB | Containers 29/24 1.033GB
                   Local Volumes 8/6 4.29GB | Build Cache 1148 条 89.09GB（仅 3.968GB 可回收）
```

**拉取实测（唯一允许的写操作之一）**：
```bash
time docker pull python:3.12-slim
→ Status: Downloaded newer image for python:3.12-slim   (real 0m33.509s)
  Digest: sha256:05cda9777409a9c3ffddd94a4c476b79f0769a0b4857f0c7ed9226b6800b0d6f
  linux/arm64, 45.7MB 压缩 → 205MB
```
registry-mirrors（已在 `/etc/docker/daemon.json`）：`docker.1ms.run / docker.xuanyuan.me / xuanyuan.cloud / docker.m.daocloud.io / mirror.ccs.tencentyun.com / atomhub.openatom.cn`；实测前 3 个 `/v2/` 返回 **401（可达，0.14–0.80s）**。

**直连与外网可达性（主机侧 curl，带 exit code）**：
```
https://pypi.org/simple/                  code=200 t=1.68s  curl_exit=0
https://files.pythonhosted.org/           code=404 t=0.24s  curl_exit=0   (根路径 404 = 网络通)
https://mirrors.aliyun.com/pypi/simple/   code=200 t=9.99s  curl_exit=28  (超时，不可用)
https://docker.io                         code=000 t=7.55s  curl_exit=28  (直连不可达)
```

**容器内 pip（实跑，`--rm` 无残留，已用 `docker ps -a` 复核）**：
```
docker run --rm python:3.12-slim pip download --no-deps -d /tmp/dl six
  → Saved /tmp/dl/six-1.17.0-py2.py3-none-any.whl ; pip_exit=0     (real 2.985s)
docker run --rm python:3.12-slim pip download -i https://pypi.tuna.tsinghua.edu.cn/simple ... six
  → Successfully downloaded six ; pip_exit=0                        (real 3.774s)
```

**含义（构建方式）**：
- 能在线构建；`docker.io` 直连不通但 mirror 可用，所以**任何新基础镜像都要走 mirror 拉取并立即记录 digest**，不能依赖 `docker.io` 直连。
- 由于镜像/构建缓存已占 89GB build cache + 162.7GB images（根盘仅剩 106G），**平台镜像要保持小**（多阶段构建、`--no-cache-dir`、合并 RUN），不要引入 CUDA/NPU 级大镜像。
- 建议"离线可复现构建"三步：① `requirements.txt` 全量钉版本；② 用 `python:3.12-slim` 容器 `pip download -r requirements.txt -d wheelhouse --only-binary=:all:` 把 wheel 落进 `trainlive-prod/wheelhouse/`；③ Dockerfile `COPY wheelhouse /wheelhouse` + `pip install --no-index --find-links=/wheelhouse -r requirements.txt`。这样即使哪天 mirror 全挂，项目仍可重建（也便于日后搬到无网机器）。

### 项 4｜证书复用

```bash
ls -la /home/liangzhu/mlflow-prod/certs/
-rw-r--r-- ca.crt(1915)  -rw------- ca.key(3272)  -rw------- ca.srl(41)
-rw-r--r-- server.crt    -rw------- server.key   # 目录 drwx------ liangzhu
openssl x509 -in ca.crt  -noout -subject -dates
  → subject=CN = MLflow Internal CA, O = Internal ML Platform
    notBefore=Oct 3 07:57:05 2026 GMT / notAfter=Sep 30 07:57:05 2036 GMT
openssl x509 -in server.crt -noout -subject -dates -ext subjectAltName
  → CN = mlflow.cpu75.internal ; notAfter=Jan 6 02:19:17 2029 GMT
    SAN: DNS:mlflow.cpu75.internal, DNS:cpu75, IP:172.16.12.75, IP:10.26.15.53, IP:10.13.13.2
openssl version → OpenSSL 1.1.1wa 16 Nov 2023 (linux-aarch64)
```
`config/openssl-server.cnf` 写法（可直接照抄改 CN/SAN）：
```ini
[req] distinguished_name = dn / prompt = no / req_extensions = req_ext
[dn]  CN = mlflow.cpu75.internal / O = Internal ML Platform
[req_ext] subjectAltName = @alt_names
[alt_names] DNS.1=mlflow.cpu75.internal DNS.2=cpu75 IP.1=172.16.12.75 IP.2=10.26.15.53 IP.3=10.13.13.2
```
签发命令（`scripts/initialize-deployment.sh` 实际用法，RSA3072 / SHA256 / 825 天，CAcreateserial）：
```bash
openssl req -new -newkey rsa:3072 -sha256 -nodes -config config/openssl-server.cnf -keyout certs/server.key -out certs/server.csr
openssl x509 -req -sha256 -in certs/server.csr -CA certs/ca.crt -CAkey certs/ca.key -CAcreateserial \
  -days 825 -extfile config/openssl-server.cnf -extensions req_ext -out certs/server.crt
```
**含义**：**新服务证书不需要新建 CA**——用同一 CA 再签一张 `trainlive` 证书，已经被信任 `ca.crt` 的浏览器/客户端零改动即可免警告访问。注意 ① `ca.key` 保持 0600、项目目录 0700；② `ca.srl` 要一并复制（否则两个 `-CAcreateserial` 序列号文件可能撞号）；③ **必须包含 3 个 IP SAN**（`172.16.12.75`/`10.26.15.53`/`10.13.13.2`），因为 `*.cpu75.internal` 这类域名在本网**不解析**；④ 825 天有效期与浏览器策略一致，沿用即可。

### 项 5｜可复用的 nginx / 项目骨架

`/home/liangzhu/mlflow-prod/` 结构（作为 `trainlive-prod` 模板）：
```
compose.yaml   Dockerfile   config/{nginx.conf,openssl-server.cnf}   certs/{ca.crt,ca.key,ca.srl,server.crt,server.key}
scripts/{initialize-deployment.sh,mlflow-entrypoint.sh,backup.sh,smoke-test.py,verify-perf.py,...}
secrets/{postgres_password,auth_admin_password,flask_secret_key}（0600，仅引用路径）
backups/（配置历史快照）
```
可直接原样复用的 nginx 模式（`config/nginx.conf`，2026-10-07 性能优化后版本）：
- `listen 443 ssl; http2 on;` + `ssl_protocols TLSv1.2 TLSv1.3` + `ssl_session_cache shared:SSL:10m`
- **gzip**：`gzip on; gzip_comp_level 5; gzip_min_length 512; gzip_proxied any; gzip_vary on;` + 覆盖 `application/javascript|json|xml|text/css|svg` 等
- **大文件流式**：`proxy_request_buffering off`（上传不落盘）+ 普通路径 `proxy_buffering on` + `proxy_max_temp_file_size 128m`；下载/上传大文件路径单独 `proxy_buffering off`
- **长超时**：`proxy_connect_timeout 60s; proxy_read_timeout 3600s; proxy_send_timeout 3600s;`
- **可观测**：`log_format timed ... rt=$request_time urt=$upstream_response_time`，`access_log ... timed`（直接定位慢请求）
- `client_max_body_size 0;`、`error_page 497 =301 https://$http_host$request_uri;`、`add_header X-Content-Type-Options nosniff always;`
- 上游 header：`Host $http_host` + `X-Real-IP` + `X-Forwarded-For` + `X-Forwarded-Proto https`
- compose 骨架：`restart: unless-stopped`、`init: true`、healthcheck（nginx 用 `wget --no-check-certificate -qO- https://127.0.0.1/health`）、`frontend`/`backend(internal: true)` 双网、`mem_limit`/`cpus` 限制、`secrets:` 文件挂载（**不写 env**）。
**含义**：平台的 nginx 配置与 compose 骨架可以直接复制这套"已调优、已在实机跑过"的模式，零试错成本；只有 `location` 段与后端服务名需要改。

### 项 6｜Mac 侧访问进路实测（为新服务选入口）

```bash
curl -sk -o /dev/null -w "..." https://10.26.15.53:15000/health      # 校园直连
curl -sk -o /dev/null -w "..." https://172.16.12.75:15000/health     # WireGuard 隧道
```
| 进路 | /health 总耗时 | 建连 | TLS 握手 | HTTP 版本 |
|---|---|---|---|---|
| `10.26.15.53`（校园 NAT 直连） | **0.029 / 0.029 / 0.029 / 0.029 / 0.053 s** | 8 ms | 19–43 ms | h2 |
| `172.16.12.75`（WireGuard） | **0.222 / 0.224 / 0.292 / 0.310 / 0.352 s** | 72–158 ms | 147–236 ms | h2 |

大文件（gzip 后 1,244,755 B 的 `main.32eac661.js`，3 次）：
| 进路 | 耗时 | 吞吐 |
|---|---|---|
| `10.26.15.53` | 0.160 / 0.164 / 0.234 s | **5.3–7.8 MB/s** |
| `172.16.12.75` | 1.04 / 1.63 / 2.35 s | **0.53–1.19 MB/s** |

**含义**：**推荐入口 `https://10.26.15.53:15001`**（校园网/办公网），延迟低 8–10×、吞吐高 5–10×；`172.16.12.75:15001` 保留给 CP0/集群内客户端（不经 VPN，内网直连）。文档/UI 中同时给出两个地址。

### 项 7｜定时任务与权限

```bash
crontab -l  →  You (liangzhu) are not allowed to use this program (crontab)
ls -ld /var/spool/cron → drwx------ root root      # 无法读写
systemctl is-active crond → active                  # 系统 cron 在跑，但没有 liangzhu 的入口
systemctl list-timers --all → dnf-makecache / systemd-tmpfiles-clean / cloudflared-update / sysstat-collect
ls -ld /etc/systemd/system → drwxr-xr-x root root   # 不可写
sudo -n -l → (ALL) ALL（需密码）；NOPASSWD 仅限 docker ps/images/info/logs/inspect/run -d --name %_*/exec -it %_*/stop %_*
id → uid=1002(liangzhu) gid=1002 组=liangzhu,wheel,docker      # 在 docker 组
```
**既有先例**：`swanlab-logrotate` 容器 `image=repo.swanlab.cn/self-hosted/logrotate:1.0 cmd=[cron] restart=no`——**用容器跑 cron**。
**含义**：备份（`pg_dump`→`/share`）、指标降采样/保留策略、证书过期提醒，**一律做成 sidecar cron 容器**（照抄 swanlab-logrotate 模式），不要指望宿主机 crontab/systemd timer。另：liangzhu 在 `wheel`+`docker` 组，具备 sudo（需密码）与 docker 全权，运维脚本以 liangzhu 运行即可，但**自动化不得依赖交互式密码**。

### 项 8｜数据库落盘位置的现实约束

- 根盘：`/dev/mapper/openeuler-root` 414.1G LV，`/` 407G，**剩 106G**；**没有第二块本地盘**（`lsblk` 只有 sda）。
- 现有量级参照：`mlflow-prod_postgres-data` 卷（PG16，含全部实验元数据）**仅 104.8MB**；`docker` 全部 Local Volumes 4.29GB。
- `/share` 参数：`nfs4 vers=4.2 hard sec=sys rsize/wsize=262144`，服务端 `172.16.8.211:/openclaw_share`，客户端出口 `172.16.13.75`（bond1）。
- 容器 root 在 `/share` 上可写：mlflow 工件目录项 `drwx------ 4 0 0`——**属主是 uid 0，说明该导出未做 root_squash**，新平台容器以 root 写归档目录可行。
- `/share` 写入延迟实测：touch 3ms / mkdir 2ms / 8 MiB 20ms（顺序写、写回缓存，不能代表随机 IO 与 fsync）。

**容量预算（按 8 卡、5s 采样、逐卡一行估算）**：
| 数据 | 估算 |
|---|---|
| 硬件样本 | 8 行/样本 ÷ 5s = 1.6 行/s ≈ 138k 行/天；约 120 B/行 → **≈17 MB/天、0.5 GB/月、6 GB/年** |
| 指标点（step 级） | 1 万 step × 8 指标 ≈ 2 MB/run（可忽略） |
| 日志/事件 | 每 run 数 MB 级 |
| 结论 | 原始 5s 数据保留 90 天 ≈ 1.5 GB + 分钟级聚合永久保留 ≈ 0.5 GB/年；**根盘 106G 完全够，DB 放本地卷即可** |

### 附｜其他影响部署的事实（同批实测）

- **容器/网络命名冲突面**：现有容器名包括 `npu-collector`（`npu-collector:v0.1`，cmd `python npu_collector.py --data-dir /data --agg 30`，**已退出**，挂 `token-stats_npu-data` 卷 1.699GB，网 `token-stats_default`）、`hpc-stats`（uvicorn `:8089`，已退出）、`swanlab-logrotate`、`token-stats`、`bld*`、`mlflow-*`、`liangzhu_blog`。→ 新项目**统一加 `trainlive-` 前缀**，避免撞名；也别复用 `npu-collector` / `hpc-stats` 这些名字。
- Docker 网络已有 14 个（`bridge/host/none` + 11 个项目网络，网段 172.18–172.28 多数被占），新 compose 会自动分配下一个空闲 /16，无需手工指定。
- 宿主机 `python3` = **3.9.9**（`/usr/bin/python3`）——宿主机脚本注意语法版本；容器内用 `python:3.12-slim`。
- **时间同步正常**：`timedatectl` `System clock synchronized: yes`，`chronyc tracking` Stratum 3（ref 203.107.6.88），偏差 `-0.000197 s`。→ 图表时间轴不会因 cpu75 侧漂移出问题（CP0 侧见 task-1）。
- `/share` 无可用配额查询：`quota -s` 因 `/root/aispace` 权限失败 → **liangzhu 在 `/share` 上没有可核实到的人均配额**，只有聚合 1.4T 可用。
- 宿主机 9100/9090/8899/1717/18788 有监听但 `ps` 未见 node_exporter/prometheus/grafana 进程名 → **没有现成的宿主监控可直接复用**；平台自带宿主机指标采集才有意义（但这是 task-1/设计域）。

---

## 三、对部署方案的直接含义（决策速查）

| 决策点 | 结论 | 依据 |
|---|---|---|
| **入口端口** | **15001/tcp（HTTPS）**；`15002` 留给后续；内部 PG/API 不发布 | 15001 `BIND_OK`、`ss` 无占用、`10.26.15.53:15001` 类可达性已被 16000 实机证明 |
| **绑定地址** | compose `ports: - "172.16.12.75:15001:443"`（如需 VPN 侧再加 `"10.13.13.2:15001:443"`）；**禁止绑 `10.26.15.53`** | 该 IP 不在本机（NAT），绑定必失败 |
| **推荐访问入口** | 校园网：`https://10.26.15.53:15001`；CP0/内网：`https://172.16.12.75:15001` | 延迟 29ms vs 222–352ms；吞吐 5.3–7.8 MB/s vs 0.53–1.19 MB/s |
| **证书** | 复用 `mlflow-prod/certs` 的内部 CA，为平台签新证书 `CN=trainlive.cpu75.internal`，SAN = `DNS:trainlive.cpu75.internal, DNS:cpu75, IP:172.16.12.75, IP:10.26.15.53, IP:10.13.13.2`，RSA3072/SHA256/**825 天** | CA 有效期至 2036；已分发的 `ca.crt` 直接信任新证书；域名不解析故 IP SAN 必须齐 |
| **密钥管理** | 复制 `ca.crt`+`ca.key`+`ca.srl` 到 `trainlive-prod/certs/`（目录 0700、key 0600），沿用 `secrets/`+`*_FILE` 模式，不写 env、不入文档 | 与 mlflow-prod 一致；`ca.srl` 同源避免序列号撞号 |
| **镜像构建** | 本地 `docker build`/`compose build`；基础镜像全部本地已有（`python:3.12-slim` + `nginx:alpine`；前端若需构建用 `node:22-alpine`）；新镜像走 registry-mirrors 并记录 digest；产线做法：wheelhouse 离线安装 | pull 33.5s 成功、pip 容器内可用、docker.io 直连不可达 |
| **DB 落盘** | **PostgreSQL 16.1**（本地已有 `repo.swanlab.cn/self-hosted/postgres:16.1`）数据目录放**根盘 docker 命名卷**；每日 `pg_dump → /share/users/liangzhu/trainlive-archive/backup/` 由 sidecar cron 容器执行；**不要放 `/share` NFS** | NFS `hard` 挂载 + bond1 单路径 → 抖动即 D 状态阻塞；本地盘仅 106G 但数据量 6 GB/年量级 |
| **归档根目录** | **`/share/users/liangzhu/trainlive-archive/`**（需部署时创建，已实测父目录可写、容器 root 可写、延迟低）；建议子目录 `artifacts/`、`backup/`、`logs/`、`exports/` | touch/mkdir/8MiB 写全部成功且已清理 |
| **后端服务** | 应用容器与 DB 走 `backend`（`internal: true`）网络，仅 nginx 发布端口；沿用 `mem_limit`/`cpus`（建议 app 2cpu/4g，db 4cpu/8g，nginx 1cpu/512m） | mlflow-prod 已验证的骨架；宿主 128 核 / 459G 可用，配额充裕 |
| **定时任务** | 容器内 cron（sidecar），不做宿主机 crontab/systemd | liangzhu 无 crontab 权限；swanlab-logrotate 已是先例 |
| **背压/可靠性设计前提** | 归档写入必须容忍 `/share` 不可用（重试+队列落本地盘）；UI 读路径不得强依赖 NFS | `hard` 挂载语义 + 根盘可用性更高 |

---

## 四、未能核实项与原因

1. **新服务从 CP0 是否可达未验证** —— CP0 侧到 `172.16.12.75:15001` 的连通性属 task-1 范围；因 15001 尚未有服务，无法端到端验证。（已知 CP0 → `172.16.12.75:15000` 通，且同主机同网段，风险低。）
2. **未真实签发 `trainlive` 证书** —— 签发会在 `certs/` 产生新文件，超出本任务允许的写范围；仅核实了 CA 私钥可读、`openssl 1.1.1wa` 可用、现有 cnf/命令可直接复用。
3. **未真正执行一次 `docker build`** —— 已验证 pull + 容器内 pip 联网 + 本地基础镜像齐全 + buildx v0.17.1 存在，构建可行性证据充分但未实跑（避免额外写入镜像层）。
4. **`/share` 服务端 export 选项（root_squash/no_root_squash、配额）未能读取** —— 客户端 `cat /proc/mounts` 看不到 export 选项，`quota -s` 因 `/root/aispace` 权限失败；仅从"容器 root 写入的工件属主为 uid 0"反推未做 root squash。
5. **校园 NAT 的全量行为未穷举** —— 只测了 TCP（22/15000/8088/6379/8300/3300/20000 + 随机端口 + 一个真实监听）；**UDP 是否同样 1:1 转发未测**（当前平台设计只用 TCP，影响可忽略）。
6. **cpu75 自身访问 `10.26.15.53` 不通**（无 hairpin）——因此该地址**只适用于外部客户端**；此项为已核实事实，但它对"宿主机自检脚本"是坑，已在建议中规避。
7. **`/share` 随机 IO / 并发性能未测** —— 仅单次 8 MiB 顺序写 20ms；大量小文件（例如逐 step 落盘）性能未知，故已建议这类写入一律避开 NFS。
8. **9100/9090/1717/18788 等监听进程身份未知** —— `ss -tlnp` 无进程名（非 root），`ps` 未见常见 exporter；仅确认端口被占，未确认归属服务。
9. **根盘 109.8GB"可回收镜像"未回收** —— `docker image prune` 属破坏性操作且可能影响其他项目（大量 `bld_api_mgnt` 历史 tag），本任务红线禁止，仅作为容量余量记录；若后续确实需要空间，须由项目所有者决策。
