#!/usr/bin/env bash
# 備份所有故事與記憶：sudo ./backup.sh [輸出目錄]
# 短暫停止 bot 以取得一致的 SQLite / qdrant 快照（約數秒）。
# 環境變數 BACKUP_S3（例如 s3://bucket/backups）有設定時同時上傳到 S3；本機保留 14 天。
# 部署時由 line-bot-backup.timer 每天執行（讀 deploy/.env）。
set -euo pipefail
cd "$(dirname "$0")"
out_dir="${1:-/var/backups/line-bot}"
mkdir -p "$out_dir"
file="$out_dir/line-bot-data-$(date +%Y%m%d-%H%M%S).tgz"
docker compose stop bot
trap 'docker compose start bot' EXIT
tar -czf "$file" data
docker compose start bot
trap - EXIT
echo "備份完成：$file"
find "$out_dir" -name 'line-bot-data-*.tgz' -mtime +14 -delete
if [[ -n "${BACKUP_S3:-}" ]]; then
    aws s3 cp "$file" "${BACKUP_S3%/}/$(basename "$file")" --only-show-errors --sse AES256
    echo "已上傳：${BACKUP_S3%/}/$(basename "$file")"
fi
