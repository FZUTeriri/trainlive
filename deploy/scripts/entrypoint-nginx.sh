#!/bin/sh
# trainlive-nginx 入口包装：把 compose secret 复制成 worker 可读的口令文件后，再交给官方 entrypoint。
#
# 为什么需要它（实机踩坑，2026-10-08）：
#   compose 的 `secrets:` 在**非 swarm** 模式下是 bind mount，**保留宿主机权限**（本项目 0600 / uid 1002），
#   `mode:` 字段不生效。nginx worker 以 uid 101(nginx) 运行，读 /run/secrets/htpasswd 直接
#   `Permission denied` → 带正确口令的请求反而 500（无口令是 401）。
#
# 做法：容器内以 root 启动时复制一份到 /etc/nginx/htpasswd（0640 root:nginx，失败退 0644），
# 宿主机文件保持 0600 不变，最小暴露面。
set -e

if [ -f /run/secrets/htpasswd ]; then
    install -m 0640 -o root -g nginx /run/secrets/htpasswd /etc/nginx/htpasswd 2>/dev/null \
        || install -m 0644 -o root -g root /run/secrets/htpasswd /etc/nginx/htpasswd
    echo "[entrypoint-nginx] htpasswd 已就绪（$(wc -l < /etc/nginx/htpasswd) 个账号）"
else
    echo "[entrypoint-nginx] 警告：/run/secrets/htpasswd 不存在，basic auth 将不可用" >&2
fi

exec /docker-entrypoint.sh "$@"
