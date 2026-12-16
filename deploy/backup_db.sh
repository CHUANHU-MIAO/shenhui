#!/usr/bin/env bash
# 生产库每日备份（shenhui-backup.timer 每日 02:00 触发）。
# - 从 /etc/shenhui/db.env 读 SHENHUI_DATABASE_URL，pg_dump | gzip 单文件落盘
# - 目录：/opt/shenhui/runtime/backup/；保留 14 天（RETAIL_DAYS 可改）
# - 校验：产物 < 1KB 视为失败（运维手册口径），失败时 exit 1（systemd 标记 failed 可告警）
# - 幂等：目录不存在自动创建；文件名带时间戳不覆盖历史
set -u
set -o pipefail  # 复审 P1-13：pg_dump 失败不再被 gzip 退出码掩盖
umask 077        # 备份含全库数据，仅属主可读

RETAIL_DAYS=14
BACKUP_DIR="/opt/shenhui/runtime/backup"
TS=$(date +%Y%m%d_%H%M%S)
OUT="$BACKUP_DIR/backup_$TS.sql.gz"
TMP="$OUT.part"

# 连接串优先取 systemd EnvironmentFile 注入（xazx 读不了 db.env 640），
# 兜底尝试自行 source（本地/手工执行场景），失败不阻塞
if [ -z "${SHENHUI_DATABASE_URL:-}" ] && [ -r /etc/shenhui/db.env ]; then
    set -a; . /etc/shenhui/db.env; set +a
fi

if [ -z "${SHENHUI_DATABASE_URL:-}" ]; then
    echo "[$TS] 失败：SHENHUI_DATABASE_URL 未配置（/etc/shenhui/db.env）" >&2
    exit 1
fi

URL="${SHENHUI_DATABASE_URL/postgresql+psycopg:/postgresql:}"
mkdir -p "$BACKUP_DIR"

if pg_dump "$URL" | gzip > "$TMP" && gzip -t "$TMP" 2>/dev/null; then
    SIZE=$(stat -c%s "$TMP" 2>/dev/null || echo 0)
    if [ "$SIZE" -lt 1024 ]; then
        echo "[$TS] 失败：备份产物仅 ${SIZE} 字节（按失败处理，勿当备份使用）" >&2
        rm -f "$TMP"
        exit 1
    fi
    chmod 600 "$TMP"
    mv "$TMP" "$OUT"  # 校验通过才原子改名，截断文件不会顶替完好备份
    # 保留策略：删除 14 天前的备份
    find "$BACKUP_DIR" -name "backup_*.sql.gz" -mtime "+$RETAIL_DAYS" -delete 2>/dev/null
    echo "[$TS] 备份完成：$OUT（$(du -h "$OUT" | cut -f1)），保留 $RETAIL_DAYS 天"
else
    echo "[$TS] 失败：pg_dump/gzip 退出码非 0 或产物完整性校验失败" >&2
    rm -f "$TMP"
    exit 1
fi
