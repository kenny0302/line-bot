#!/usr/bin/env bash
# 在雲端 VM 上安裝或更新 line-bot。於解開的 bundle 目錄內執行：sudo ./deploy/install.sh
# 程式同步到 /opt/line-bot；deploy/.env 與 deploy/data（所有故事與記憶）在更新時保留。
set -euo pipefail

APP_DIR=/opt/line-bot
SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"

[[ $EUID -eq 0 ]] || { echo "請用 sudo 執行"; exit 1; }

if ! command -v docker >/dev/null || ! docker compose version >/dev/null 2>&1; then
    echo "==> 安裝 Docker"
    if command -v apt-get >/dev/null; then
        curl -fsSL https://get.docker.com | sh
    elif command -v dnf >/dev/null; then
        dnf install -y docker
        mkdir -p /usr/local/lib/docker/cli-plugins
        curl -fsSL "https://github.com/docker/compose/releases/latest/download/docker-compose-linux-$(uname -m)" \
            -o /usr/local/lib/docker/cli-plugins/docker-compose
        chmod +x /usr/local/lib/docker/cli-plugins/docker-compose
    else
        echo "不支援的發行版，請先手動安裝 Docker 與 compose plugin"; exit 1
    fi
    systemctl enable --now docker
fi
# backup.sh 上傳 S3 用
if ! command -v aws >/dev/null; then
    echo "==> 安裝 aws cli"
    if command -v dnf >/dev/null; then
        dnf install -y -q awscli
    elif command -v snap >/dev/null; then
        # Ubuntu cloud image 的 apt 來源不一定有 awscli，用 snap 最穩
        snap install aws-cli --classic >/dev/null
    else
        apt-get update -qq >/dev/null && apt-get install -y -qq awscli >/dev/null
    fi
fi

# 小機器（例如 t4g.small 2GB）build image 時記憶體會衝高，補 2GB swap
mem_kb=$(awk '/MemTotal/ {print $2}' /proc/meminfo)
if [[ $mem_kb -lt 3000000 ]] && ! swapon --show | grep -q .; then
    echo "==> 記憶體不足 3GB，建立 2GB swap"
    fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
    grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

echo "==> 同步程式到 $APP_DIR"
mkdir -p "$APP_DIR"
if [[ "$SRC_DIR" != "$APP_DIR" ]]; then
    # 先清掉程式目錄，避免本機已刪除的檔案殘留（deploy/.env、deploy/data 不在其中）
    rm -rf "$APP_DIR/src" "$APP_DIR/content"
    tar -C "$SRC_DIR" --exclude=deploy/.env --exclude=deploy/data -cf - . | tar -C "$APP_DIR" -xf -
fi
cd "$APP_DIR/deploy"

if [[ ! -f .env ]]; then
    cp env.template .env
    chmod 600 .env
    echo "已建立 $APP_DIR/deploy/.env，請填入 DISCORD_BOT_TOKEN 或 TELEGRAM_BOT_TOKEN、LLM 金鑰等設定後重新執行此腳本"
    exit 1
fi
set -a; . ./.env; set +a
[[ -n "${DISCORD_BOT_TOKEN:-}${TELEGRAM_BOT_TOKEN:-}" ]] || { echo "deploy/.env 缺少 DISCORD_BOT_TOKEN 或 TELEGRAM_BOT_TOKEN（至少一個）"; exit 1; }

if [[ -z "${DOMAIN:-}" ]]; then
    ip=$(curl -fsS https://checkip.amazonaws.com | tr -d '[:space:]')
    DOMAIN="${ip//./-}.sslip.io"
    echo "DOMAIN=$DOMAIN" >> .env
    echo "==> 未設定 DOMAIN，使用 $DOMAIN"
fi

# 容器以 uid 10001 執行，需能寫入資料目錄
mkdir -p data && chown -R 10001:10001 data

echo "==> 建置並啟動"
docker compose up -d --build
# Caddyfile 是單檔掛載，同步後是新檔案，要重啟 caddy 才會讀到
docker compose restart caddy
# 20GB 磁碟上 build cache 會累積到數 GB，只保留 2GB 加速下次 build
docker builder prune -f --keep-storage 2GB >/dev/null
docker image prune -f >/dev/null

echo "==> 啟用每日備份"
cp line-bot-backup.service line-bot-backup.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now line-bot-backup.timer >/dev/null

echo "==> 等待 bot 就緒"
for _ in $(seq 1 60); do
    [[ "$(docker inspect -f '{{.State.Health.Status}}' "$(docker compose ps -q bot)")" == healthy ]] && break
    sleep 2
done


docker compose ps --format "{{.Service}} {{.Status}}"
echo "完成：頭像網址 https://$DOMAIN/avatars/，bot 會自動連線到已設定 token 的平台"
