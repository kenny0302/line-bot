#!/usr/bin/env bash
# 從開發機部署到 EC2，不需 SSH：打包 → 上傳 S3 → presigned URL → SSM 在機器上下載並執行 install.sh
# 用法：./deploy/remote-deploy.sh（目標設定在 deploy/remote.env）
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; . deploy/remote.env; set +a

# 打包的是工作目錄：只部署已 commit、檢查通過的程式
if [[ -n "$(git status --porcelain)" ]]; then
    echo "工作目錄有未 commit 的修改，先 commit 再部署：" >&2
    git status --short >&2
    exit 1
fi
./scripts/check.sh

bundle=$(./deploy/bundle.sh)
key="bundles/$(basename "$bundle")"
echo "==> 上傳 s3://$BUCKET/$key"
aws s3 cp "$bundle" "s3://$BUCKET/$key" --only-show-errors
# 機器不需要 S3 權限：給它一小時有效的下載網址
url=$(aws s3 presign "s3://$BUCKET/$key" --expires-in 3600)

params=$(URL="$url" python3 -c '
import json, os
print(json.dumps({"commands": [
    "set -eu",  # SSM 用 /bin/sh（dash），沒有 pipefail
    "rm -rf /tmp/lb /tmp/lb.tgz && mkdir -p /tmp/lb",
    "curl -fsSL -o /tmp/lb.tgz \"%s\"" % os.environ["URL"],
    "tar xzf /tmp/lb.tgz -C /tmp/lb && rm -f /tmp/lb.tgz",
    "/tmp/lb/deploy/install.sh",
]}))')

echo "==> 透過 SSM 在 $INSTANCE_ID 執行 install.sh"
cid=$(aws ssm send-command --instance-ids "$INSTANCE_ID" --document-name AWS-RunShellScript \
    --comment "line-bot deploy $(basename "$bundle")" --timeout-seconds 1800 \
    --parameters "$params" --query Command.CommandId --output text)

while :; do
    sleep 10
    status=$(aws ssm get-command-invocation --command-id "$cid" --instance-id "$INSTANCE_ID" --query Status --output text 2>/dev/null || echo Pending)
    case "$status" in Pending|InProgress|Delayed) printf . ;; *) echo; break ;; esac
done
aws ssm get-command-invocation --command-id "$cid" --instance-id "$INSTANCE_ID" \
    --query '[StandardOutputContent,StandardErrorContent]' --output text | grep -vE '^\s*$' | tail -20
echo "==> $status"
[[ "$status" == Success ]]
