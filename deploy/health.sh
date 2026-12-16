#!/usr/bin/env bash
# 容器狀態與最近幾分鐘的 bot log（錯誤、連線、啟動）；bot 沒通過健康檢查時結束碼不是 0。目標設定在 deploy/remote.env
# 用法：./deploy/health.sh [分鐘數，預設 5]
set -euo pipefail
cd "$(dirname "$0")/.."
since="${1:-5}"

exec ./deploy/remote-run.sh \
    'docker compose ps --format "{{.Service}} {{.Status}}"' \
    "docker compose logs --since ${since}m bot 2>&1 | grep -E 'ERROR|Traceback|WARNING|connected|startup complete' | tail -20" \
    'docker compose ps bot --format "{{.Health}}" | grep -qx healthy || { echo "bot 沒有通過健康檢查"; exit 1; }'
