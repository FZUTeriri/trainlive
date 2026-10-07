#!/usr/bin/env bash
# 生成 nginx basic auth 口令文件（单一只读账号，F12）。
#
#   deploy/scripts/make-htpasswd.sh [用户名] [口令]
#
# - 不传口令则用 openssl 随机生成，并把**明文**写到 ./secrets/htpasswd_password（0600），
#   供部署者读取后告知使用者；明文绝不打印到 stdout/日志。
# - 产出 ./secrets/htpasswd（0600，不入库；仓库里只有 .htpasswd.example）。
# - 幂等：默认不覆盖已存在文件；--force 重新生成。
set -euo pipefail

project_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${project_dir}"

user="${1:-trainlive}"
pass="${2:-}"
force="${FORCE:-0}"

umask 077
mkdir -p secrets
chmod 0700 secrets

if [[ -s secrets/htpasswd && "$force" != "1" ]]; then
    echo "secrets/htpasswd 已存在（FORCE=1 可重新生成），未改动" >&2
    exit 0
fi

if [[ -z "$pass" ]]; then
    pass="$(openssl rand -base64 18 | tr -d '/+=' | cut -c1-16)"
fi

hash="$(openssl passwd -apr1 "$pass")"
printf '%s:%s\n' "$user" "$hash" > secrets/htpasswd
chmod 0600 secrets/htpasswd
printf '%s\n' "$pass" > secrets/htpasswd_password
chmod 0600 secrets/htpasswd_password

echo "已生成 secrets/htpasswd（用户 ${user}，0600，内容不显示）"
echo "明文口令写在 secrets/htpasswd_password（0600）；请读取后转交使用者，勿贴到聊天/文档："
echo "  cat ${project_dir}/secrets/htpasswd_password"
