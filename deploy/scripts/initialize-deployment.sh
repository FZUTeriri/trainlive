#!/usr/bin/env bash
# trainlive-prod —— 幂等部署初始化（**在 cpu75 上运行**）
#
#   1. 复用 mlflow-prod 的内部 CA（只读复制）签发本平台证书（CN=trainlive.cpu75.internal）
#   2. 生成运行所需 secrets（DB 口令 / 管理员 token / nginx basic auth 口令）——已存在则保留
#   3. 创建归档根 /share/users/liangzhu/trainlive-archive/{artifacts,blobs,manifests,datasets,backup,logs}
#   4. 规范化挂载文件的读权限（nginx worker 以 uid nginx 运行）
#   5. 校验 compose 语法
#
# 安全：私钥与口令**只写文件、绝不打印内容**（只输出路径与权限）。
# 用法：cd /home/liangzhu/trainlive-prod && ./scripts/initialize-deployment.sh
# 环境：MLFLOW_CA_DIR（默认 /home/liangzhu/mlflow-prod/certs）
#       TRAINLIVE_ARCHIVE_BASE（默认 /share/users/liangzhu/trainlive-archive）
#       HTPASSWD_USER（默认 trainlive） / HTPASSWD_PASSWORD（不给则随机生成）
set -euo pipefail

project_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${project_dir}"

MLFLOW_CA_DIR="${MLFLOW_CA_DIR:-/home/liangzhu/mlflow-prod/certs}"
ARCHIVE_BASE="${TRAINLIVE_ARCHIVE_BASE:-/share/users/liangzhu/trainlive-archive}"
HTPASSWD_USER="${HTPASSWD_USER:-trainlive}"

umask 077
mkdir -p certs secrets wheelhouse
chmod 0700 certs secrets

echo "== trainlive-prod initialize (project=${project_dir}) =="

# --- 0. 挂载文件读权限规范化 -------------------------------------------------
# nginx worker 在容器内以 uid nginx 运行；凡 bind-mount 进容器的文件（config/ www/）必须可读。
chmod 0755 scripts/*.sh 2>/dev/null || true
chmod 0644 compose.yaml 2>/dev/null || true
[[ -d config ]] && find config -type f -exec chmod 0644 {} +
[[ -d www ]] && find www -type f -exec chmod 0644 {} +
[[ -d cron ]] && find cron -type f -exec chmod 0755 {} +
echo "  权限规范化完成（config/ www/ 0644，scripts/ cron/ 0755）"

# --- 1. CA 三件套（只读复制，绝不改动 mlflow-prod）---------------------------
for f in ca.crt ca.key ca.srl; do
    if [[ ! -s "${MLFLOW_CA_DIR}/${f}" ]]; then
        echo "ERROR: 缺少 CA 文件：${MLFLOW_CA_DIR}/${f}" >&2
        exit 1
    fi
    if [[ ! -s "certs/${f}" ]]; then
        cp -p "${MLFLOW_CA_DIR}/${f}" "certs/${f}"
        echo "  已复制 ${f} <- ${MLFLOW_CA_DIR}/${f}（源目录未改动）"
    else
        echo "  保留已有 certs/${f}"
    fi
done
chmod 0600 certs/ca.key certs/ca.srl
chmod 0644 certs/ca.crt

# --- 2. 服务器证书（幂等：已存在则保留）-------------------------------------
if [[ ! -s certs/server.key || ! -s certs/server.crt ]]; then
    echo "  签发服务器证书（CN=trainlive.cpu75.internal，825 天）"
    openssl req -new -newkey rsa:3072 -sha256 -nodes \
        -config config/openssl-server.cnf \
        -keyout certs/server.key \
        -out certs/server.csr
    if [[ -s certs/ca.srl ]]; then
        serial_args=(-CAserial certs/ca.srl)
    else
        serial_args=(-CAcreateserial)
    fi
    openssl x509 -req -sha256 \
        -in certs/server.csr \
        -CA certs/ca.crt \
        -CAkey certs/ca.key \
        "${serial_args[@]}" \
        -days 825 \
        -extfile config/openssl-server.cnf \
        -extensions req_ext \
        -out certs/server.crt
    rm -f certs/server.csr
else
    echo "  保留已有 certs/server.crt（要重签：删除 server.crt + server.key 后重跑本脚本）"
fi
chmod 0600 certs/server.key
chmod 0644 certs/server.crt

# --- 3. secrets（已存在则保留；内容一律不打印）-------------------------------
gen_secret() {  # $1=文件 $2=字节数
    if [[ ! -s "$1" ]]; then
        openssl rand -hex "$2" > "$1"
        chmod 0600 "$1"
        echo "  生成 $1（0600，内容不显示）"
    else
        echo "  保留已有 $1"
    fi
}
gen_secret secrets/pg_password 24
gen_secret secrets/admin_token 32

if [[ ! -s secrets/htpasswd ]]; then
    HTPASSWD_USER="${HTPASSWD_USER}" FORCE=1 ./scripts/make-htpasswd.sh \
        "${HTPASSWD_USER}" "${HTPASSWD_PASSWORD:-}" >/dev/null
    echo "  生成 secrets/htpasswd（用户 ${HTPASSWD_USER}，0600）与 secrets/htpasswd_password（明文，0600）"
else
    echo "  保留已有 secrets/htpasswd"
fi
chmod 0600 secrets/* 2>/dev/null || true

# --- 4. 归档根目录 ------------------------------------------------------------
mkdir -p "${ARCHIVE_BASE}"/{artifacts,blobs,manifests,datasets,backup,logs}
chmod 0755 "${ARCHIVE_BASE}"
echo "  归档根就绪：${ARCHIVE_BASE}/{artifacts,blobs,manifests,datasets,backup,logs}"

# --- 5. 校验 ------------------------------------------------------------------
echo "  -- 证书链 --"
openssl verify -CAfile certs/ca.crt certs/server.crt
openssl x509 -in certs/server.crt -noout -subject -dates -ext subjectAltName | sed 's/^/    /'
echo "  -- 密钥/口令权限（只看权限列，不看内容）--"
ls -l certs secrets | awk '{print "    " $1, $NF}'
if command -v docker >/dev/null 2>&1; then
    docker compose config --quiet && echo "  compose config OK"
fi

echo "== 初始化完成：${project_dir} =="
echo "next: docker compose build api && docker compose up -d"
echo "      curl -sk -o /dev/null -w '%{http_code}\\n' https://172.16.12.75:15001/healthz"
echo "      浏览器口令见 secrets/htpasswd_password（0600，勿贴聊天/文档）"
