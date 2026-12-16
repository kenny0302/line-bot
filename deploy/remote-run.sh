#!/usr/bin/env bash
# 透過 SSM 在伺服器執行指令，等它跑完並印出結果；遠端失敗時結束碼不是 0。目標設定在 deploy/remote.env
# 用法：./deploy/remote-run.sh '指令' ['指令'...]      在 /opt/line-bot/deploy 依序執行，一個失敗就停
#       ./deploy/remote-run.sh --python 檔案.py        在 bot 容器裡執行本機的 Python 檔（例如唯讀查詢）
# 指令以 root 身分在正式環境執行；SSM 最多回傳 24000 字，輸出多時自己加 tail
set -euo pipefail
repo="$(cd "$(dirname "$0")/.." && pwd)"
[[ $# -gt 0 ]] || { sed -n '2,5p' "$0"; exit 2; }
set -a; . "$repo/deploy/remote.env"; set +a

if [[ "$1" == --python ]]; then
    [[ $# -eq 2 && -f "$2" ]] || { echo "用法：$0 --python 檔案.py" >&2; exit 2; }
    set -- "echo $(base64 < "$2" | tr -d '\n') | base64 -d | docker compose exec -T bot python -"
fi

# SSM 把各行併成一個 /bin/sh（dash）腳本，沒有 pipefail。第一次安裝前還沒有這個目錄
params=$(python3 -c '
import json, sys
print(json.dumps({"commands": ["set -e", "cd /opt/line-bot/deploy 2>/dev/null || cd /tmp", *sys.argv[1:]]}))
' "$@")
cid=$(aws ssm send-command --instance-ids "$INSTANCE_ID" --document-name AWS-RunShellScript \
    --comment "line-bot remote-run" --parameters "$params" --query Command.CommandId --output text)

get() { aws ssm get-command-invocation --command-id "$cid" --instance-id "$INSTANCE_ID" --query "$1" --output text; }
misses=0
while :; do
    sleep "${POLL_SECONDS:-3}"
    # 剛送出時還查不到；一直查不到就是憑證或連線的問題，不能無限等下去
    if ! status=$(get Status 2>/dev/null); then
        misses=$((misses + 1))
        [[ $misses -lt 10 ]] && continue
        get Status >&2 || true
        echo "查不到指令 $cid 的結果，它可能還在伺服器上執行" >&2
        exit 1
    fi
    misses=0
    case "$status" in Pending|InProgress|Delayed) ;; *) break ;; esac
done
get StandardOutputContent
get StandardErrorContent >&2
[[ "$status" == Success ]] || { echo "遠端指令沒有成功：$status" >&2; exit 1; }
