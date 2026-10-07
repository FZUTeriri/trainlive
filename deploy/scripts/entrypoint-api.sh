#!/usr/bin/env bash
# trainlive API 容器入口：把 compose secrets 变成环境变量后 exec 真正的命令。
#
# 为什么不直接在 compose 里写 env：
#   密码/token 进 env 会出现在 `docker inspect`、`compose config` 与子进程环境里；
#   走 /run/secrets（0444、root 属主）只在容器内可读，宿主机文件仍保持 0600。
set -euo pipefail

read_secret() {
    local f="$1"
    if [[ -r "$f" ]]; then
        tr -d '\n\r' < "$f"
    fi
}

# ---- 数据库 DSN（server-core 的 settings.dsn() 读 TRAINLIVE_DB_DSN）----
if [[ -z "${TRAINLIVE_DB_DSN:-}" ]]; then
    pw="$(read_secret /run/secrets/pg_password)"
    if [[ -z "$pw" ]]; then
        echo "ERROR: /run/secrets/pg_password 缺失或不可读" >&2
        exit 1
    fi
    host="${TRAINLIVE_DB_HOST:-trainlive-postgres}"
    port="${TRAINLIVE_DB_PORT:-5432}"
    user="${TRAINLIVE_DB_USER:-trainlive}"
    db="${TRAINLIVE_DB_NAME:-trainlive}"
    export TRAINLIVE_DB_DSN="postgresql://${user}:${pw}@${host}:${port}/${db}"
fi

# ---- 管理员 token（O3/O4/O6 与归档写动作；settings.admin_token() 读 env）----
if [[ -z "${TRAINLIVE_ADMIN_TOKEN:-}" ]]; then
    admin="$(read_secret /run/secrets/admin_token)"
    if [[ -n "$admin" ]]; then
        export TRAINLIVE_ADMIN_TOKEN="$admin"
    fi
fi

# ---- 归档根（容器内路径；宿主 /share/users/liangzhu/trainlive-archive 挂到 /archive）----
export TRAINLIVE_ARCHIVE_ROOT="${TRAINLIVE_ARCHIVE_ROOT:-/archive/artifacts}"
export TRAINLIVE_ARCHIVE_ROOTS="${TRAINLIVE_ARCHIVE_ROOTS:-$TRAINLIVE_ARCHIVE_ROOT}"
export TRAINLIVE_PREVIEW_ROOTS="${TRAINLIVE_PREVIEW_ROOTS:-/archive}"

exec "$@"
