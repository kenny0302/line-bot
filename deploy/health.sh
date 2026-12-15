#!/usr/bin/env bash
# 部署後檢查：容器狀態與最近幾分鐘的 bot log（錯誤、連線、啟動）。目標設定在 deploy/remote.env
# 用法：./deploy/health.sh [分鐘數，預設 5]
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; . deploy/remote.env; set +a
since="${1:-5}"

params=$(SINCE="$since" python3 -c '
import json, os
print(json.dumps({"commands": [
    "cd /opt/line-bot/deploy",
    "docker compose ps --format \"{{.Service}} {{.Status}}\"",
    "docker compose logs --since %sm bot 2>&1 | grep -E \"ERROR|Traceback|WARNING|connected|startup complete\" | tail -20" % os.environ["SINCE"],
]}))')

cid=$(aws ssm send-command --instance-ids "$INSTANCE_ID" --document-name AWS-RunShellScript \
    --comment "line-bot health" --parameters "$params" --query Command.CommandId --output text)
while :; do
    sleep 3
    status=$(aws ssm get-command-invocation --command-id "$cid" --instance-id "$INSTANCE_ID" --query Status --output text 2>/dev/null || echo Pending)
    case "$status" in Pending|InProgress|Delayed) ;; *) break ;; esac
done
aws ssm get-command-invocation --command-id "$cid" --instance-id "$INSTANCE_ID" --query StandardOutputContent --output text
[[ "$status" == Success ]]
