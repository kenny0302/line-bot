#!/usr/bin/env bash
# 把本機 .env（加上伺服器網域）更新到 EC2 的 /opt/line-bot/deploy/.env，不經 SSH。
# 經 S3 暫存（5 分鐘有效的 presigned URL），寫入後立刻刪除 S3 物件。用法：./deploy/push-env.sh
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; . deploy/remote.env; set +a
DOMAIN=${DOMAIN:?在 deploy/remote.env 設定 DOMAIN}

tmp=$(mktemp); trap 'rm -f "$tmp"' EXIT
grep -vE '^(PUBLIC_URL|DOMAIN|DATA_DIR|CONTENT_DIR|BACKUP_S3)=' .env > "$tmp"
echo "DOMAIN=$DOMAIN" >> "$tmp"
[[ -z "${BACKUP_S3:-}" ]] || echo "BACKUP_S3=$BACKUP_S3" >> "$tmp"

key="env/$(date +%s)-$RANDOM.env"
aws s3 cp "$tmp" "s3://$BUCKET/$key" --only-show-errors --sse AES256
trap 'rm -f "$tmp"; aws s3 rm "s3://$BUCKET/$key" --only-show-errors' EXIT
url=$(aws s3 presign "s3://$BUCKET/$key" --expires-in 300)

params=$(URL="$url" python3 -c '
import json, os
print(json.dumps({"commands": [
    "set -eu",
    "umask 077",
    "curl -fsSL -o /opt/line-bot/deploy/.env.new \"%s\"" % os.environ["URL"],
    "mv /opt/line-bot/deploy/.env.new /opt/line-bot/deploy/.env",
    "cd /opt/line-bot/deploy && docker compose up -d --force-recreate bot >/dev/null 2>&1 && echo env-updated",
]}))')
cid=$(aws ssm send-command --instance-ids "$INSTANCE_ID" --document-name AWS-RunShellScript \
    --comment "line-bot push env" --parameters "$params" --query Command.CommandId --output text)
for _ in $(seq 1 30); do
    sleep 4
    status=$(aws ssm get-command-invocation --command-id "$cid" --instance-id "$INSTANCE_ID" --query Status --output text 2>/dev/null || echo Pending)
    case "$status" in Pending|InProgress|Delayed) ;; *) break ;; esac
done
aws ssm get-command-invocation --command-id "$cid" --instance-id "$INSTANCE_ID" --query '[StandardOutputContent,StandardErrorContent]' --output text | grep -vE '^\s*$' || true
echo "==> $status"
[[ "$status" == Success ]]
