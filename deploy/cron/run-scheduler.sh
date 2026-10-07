#!/usr/bin/env bash
# trainlive-cron 容器入口：容器内定时任务（不依赖发行版 cron 包 / 外网 apk）。
#
# 语义等价"每日定时"：启动后立刻跑一轮，然后按 DAILY_AT（默认 03:30 本地时间）对齐到下一个
# 触发点。任务清单：
#   1) pg_dump 冷备 → /archive/backup/trainlive_<UTC>.sql.gz（保留 7 天）
#   2) 保留策略：清理 hw_samples 超过 TRAINLIVE_HW_RETENTION_DAYS（默认 90 天）
#      （metric_points 永久保留、hw_rollup_1m 永久保留 —— 见 docs/03 §6）
#   3) 证书到期巡检：/certs/server.crt 剩余天数 < TRAINLIVE_CERT_WARN_DAYS 时告警
#   4) 归档水位巡检：打印 /archive 使用率，便于容量预警
#
# 所有输出走容器 stdout（docker logs trainlive-cron 可查）；失败只记录，不退出（restart 由 compose 管）。
set -uo pipefail

DAILY_AT="${DAILY_AT:-03:30}"
KEEP_DAYS="${TRAINLIVE_BACKUP_KEEP_DAYS:-7}"
HW_RETENTION_DAYS="${TRAINLIVE_HW_RETENTION_DAYS:-90}"
CERT_WARN_DAYS="${TRAINLIVE_CERT_WARN_DAYS:-30}"
ARCHIVE_DIR="${TRAINLIVE_ARCHIVE_DIR:-/archive}"
BACKUP_DIR="${ARCHIVE_DIR}/backup"
CERT_FILE="${TRAINLIVE_CERT_FILE:-/certs/server.crt}"

export PGPASSWORD="$(tr -d '\n\r' < /run/secrets/pg_password)"

log() { printf '%s [trainlive-cron] %s\n' "$(date -Is)" "$*"; }

wait_for_db() {
    for i in $(seq 1 60); do
        if pg_isready -q; then return 0; fi
        log "等待数据库就绪（$i/60）…"
        sleep 5
    done
    return 1
}

do_backup() {
    mkdir -p "$BACKUP_DIR" 2>/dev/null || true
    local stamp out
    stamp="$(date -u +%Y%m%dT%H%M%SZ)"
    out="${BACKUP_DIR}/trainlive_${stamp}.sql.gz"
    if pg_dump --no-owner --no-privileges | gzip -9 > "${out}.tmp"; then
        mv "${out}.tmp" "$out"
        log "备份完成：$out（$(du -h "$out" | cut -f1)）"
    else
        rm -f "${out}.tmp"
        log "备份失败（pg_dump 非零退出）"
        return 1
    fi
    # 保留策略：删除超过 KEEP_DAYS 的备份
    find "$BACKUP_DIR" -maxdepth 1 -name 'trainlive_*.sql.gz' -mtime "+${KEEP_DAYS}" -print -delete \
        | while read -r f; do log "清理旧备份：$f"; done
}

do_retention() {
    local n
    n="$(psql -tAq -c "WITH d AS (DELETE FROM hw_samples WHERE ts_unix_ms < (EXTRACT(EPOCH FROM now())*1000 - ${HW_RETENTION_DAYS}*86400000)::bigint RETURNING 1) SELECT count(*) FROM d;" 2>/dev/null)"
    if [[ -n "$n" ]]; then
        log "保留策略：删除 hw_samples ${n} 行（>${HW_RETENTION_DAYS} 天）；metric_points 永久保留"
    else
        log "保留策略：跳过（表可能尚未建立）"
    fi
}

do_cert_check() {
    if [[ ! -r "$CERT_FILE" ]]; then
        log "证书巡检：$CERT_FILE 不可读，跳过"
        return 0
    fi
    local end days
    end="$(openssl x509 -in "$CERT_FILE" -noout -enddate 2>/dev/null | cut -d= -f2)"
    if openssl x509 -in "$CERT_FILE" -noout -checkend $((CERT_WARN_DAYS * 86400)) >/dev/null 2>&1; then
        log "证书巡检：OK（到期 $end，剩余 > ${CERT_WARN_DAYS} 天）"
    else
        days="$(openssl x509 -in "$CERT_FILE" -noout -checkend 0 >/dev/null 2>&1 && echo '已进入告警窗口' || echo '已过期')"
        log "⚠️ 证书巡检：$CERT_FILE 到期 $end —— $days（阈值 ${CERT_WARN_DAYS} 天）请尽快续签"
    fi
}

do_usage() {
    local pct
    pct="$(df -h "$ARCHIVE_DIR" 2>/dev/null | awk 'NR==2{print $5" ("$4" 可用)"}')"
    log "归档水位：$ARCHIVE_DIR 已用 ${pct:-未知}"
}

run_all() {
    log "==== 定时任务开始（备份保留 ${KEEP_DAYS} 天 / hw 保留 ${HW_RETENTION_DAYS} 天）===="
    do_backup || true
    do_retention || true
    do_cert_check || true
    do_usage || true
    log "==== 定时任务结束 ===="
}

run_all
wait_for_db || log "数据库长时间未就绪，后续轮次继续重试"

while true; do
    # 对齐到下一个 DAILY_AT（本地时区）
    now_s=$(date +%s)
    next_s=$(date -d "today ${DAILY_AT}" +%s 2>/dev/null || echo $((now_s + 86400)))
    if (( next_s <= now_s )); then
        next_s=$(date -d "tomorrow ${DAILY_AT}" +%s 2>/dev/null || echo $((now_s + 86400)))
    fi
    sleep_s=$(( next_s - now_s ))
    log "下一轮：$(date -d "@${next_s}" -Is 2>/dev/null || echo "+${sleep_s}s")（${sleep_s}s 后）"
    sleep "$sleep_s"
    run_all
done
