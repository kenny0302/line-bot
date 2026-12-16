#!/usr/bin/env bash
# 立刻備份伺服器的 data/（與每日備份同一支 backup.sh，bot 會停幾秒），並確認備份檔裡有資料庫。
# 還沒安裝過、沒有資料可備份時直接成功。用法：./deploy/remote-backup.sh
set -euo pipefail
exec "$(dirname "$0")/remote-run.sh" '
if [ ! -f data/story.db ]; then echo "伺服器上還沒有資料，不用備份"; exit 0; fi
systemctl start line-bot-backup || { journalctl -u line-bot-backup -n 20 --no-pager -o cat; exit 1; }
file=$(ls -t /var/backups/line-bot/line-bot-data-*.tgz | head -1)
tar -tzf "$file" | grep -qx data/story.db || { echo "備份檔裡沒有 story.db：$file"; exit 1; }
ls -lh "$file"'
