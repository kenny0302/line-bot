#!/usr/bin/env bash
# 把本機 .env（加上伺服器網域）更新到 EC2 的 /opt/line-bot/deploy/.env，不經 SSH。
# 先在伺服器上比對，只列出設定的名稱：伺服器有而本機沒有時中止，其他差異確認後才覆蓋並重啟 bot。
# 設定相同時也可以重啟：上次寫進去了但重啟失敗時，再跑一次就能補上。
# 經 S3 暫存（5 分鐘有效的 presigned URL），結束時刪除 S3 物件。用法：./deploy/push-env.sh
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; . deploy/remote.env; set +a
DOMAIN=${DOMAIN:?在 deploy/remote.env 設定 DOMAIN}

# 這些由伺服器決定：不從本機帶過去，伺服器有設定的照樣保留
server_only='PUBLIC_URL|DATA_DIR|CONTENT_DIR'
# deploy/remote.env 有設定的以它為準
tmp=$(mktemp); trap 'rm -f "$tmp"' EXIT
prefix='^[[:space:]]*(export[[:space:]]+)?'
grep -vE "$prefix($server_only|DOMAIN${BACKUP_S3:+|BACKUP_S3})=" .env > "$tmp"
echo "DOMAIN=$DOMAIN" >> "$tmp"
[[ -z "${BACKUP_S3:-}" ]] || echo "BACKUP_S3=$BACKUP_S3" >> "$tmp"

key="env/$(date +%s)-$RANDOM.env"
trap 'rm -f "$tmp"; aws s3 rm "s3://$BUCKET/$key" --only-show-errors' EXIT
aws s3 cp "$tmp" "s3://$BUCKET/$key" --only-show-errors --sse AES256
presign() { aws s3 presign "s3://$BUCKET/$key" --expires-in 300; }

# 只印名稱，不印值。同一個名稱出現兩次時以最後一個為準，和 docker compose 相同
compare='
{ sub(/^[ \t]*(export[ \t]+)?/, "") }
/^[A-Za-z_][A-Za-z0-9_]*=/ {
    value = substr($0, length($1) + 2)
    if (FILENAME == ARGV[1]) old[$1] = value; else new[$1] = value
}
END {
    for (k in old) if (k !~ /^('$server_only')$/) {
        if (!(k in new)) { if (old[k] != "") print "missing", k }
        else if (old[k] != new[k]) print "changed", k
    }
    for (k in new) if (!(k in old)) print "added", k
}'
url=$(presign)
diff=$(./deploy/remote-run.sh \
    "umask 077; new=\$(mktemp); trap 'rm -f \"\$new\"' EXIT" \
    "curl -fsSL -o \"\$new\" '$url'" \
    "old=/opt/line-bot/deploy/.env; [ -f \"\$old\" ] || old=/dev/null" \
    "awk -F= '$compare' \"\$old\" \"\$new\"")
names() { sed -n "s/^$1 /  /p" <<< "$diff" | sort; }

if [[ -n "$(names missing)" ]]; then
    { echo "伺服器有這些設定，本機 .env 沒有，沒有更新。補進本機再跑一次；真的不要的寫成「名稱=」："; names missing; } >&2
    exit 1
fi
same=
if [[ -z "$(names changed)$(names added)" ]]; then
    same=1
    echo "伺服器的設定已經和本機相同；只有上次重啟失敗、bot 還沒換上新設定時才需要繼續"
fi
[[ -z "$(names changed)" ]] || { echo "會改掉伺服器上的值："; names changed; }
[[ -z "$(names added)" ]] || { echo "會新增："; names added; }
echo "更新並重啟 bot？輸入 y 確認"
answer=; read -r answer || true
if [[ "$answer" != y ]]; then
    [[ -z "$same" ]] || exit 0
    echo "沒有確認，沒有更新。不能輸入的環境用：echo y | ./deploy/push-env.sh" >&2
    exit 1
fi

url=$(presign)
./deploy/remote-run.sh \
    "umask 077" \
    "curl -fsSL -o /opt/line-bot/deploy/.env.new '$url'" \
    "grep -E '$prefix($server_only)=' /opt/line-bot/deploy/.env >> /opt/line-bot/deploy/.env.new 2>/dev/null || true" \
    "mv /opt/line-bot/deploy/.env.new /opt/line-bot/deploy/.env" \
    "docker compose up -d --force-recreate --wait --wait-timeout 120 bot >/dev/null 2>&1 && echo env-updated" || {
    echo "沒有更新完成：bot 可能還在用舊設定，或用新設定起不來。用 ./deploy/health.sh 看原因，再跑一次 ./deploy/push-env.sh 並輸入 y" >&2
    exit 1
}
