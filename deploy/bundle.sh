#!/usr/bin/env bash
# 在開發機打包部署檔：./deploy/bundle.sh → dist/line-bot-<時間>.tgz
# 到 VM：scp dist/line-bot-*.tgz vm: && ssh vm 'mkdir -p lb && tar xzf line-bot-*.tgz -C lb && sudo lb/deploy/install.sh'
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p dist
name="line-bot-$(date +%Y%m%d-%H%M%S)"
COPYFILE_DISABLE=1 tar --no-xattrs -czf "dist/$name.tgz" \
    --exclude=__pycache__ --exclude=deploy/.env --exclude=deploy/data \
    --exclude=.claude-flow --exclude=ruvector.db --exclude='._*' \
    Dockerfile .dockerignore pyproject.toml uv.lock .python-version README.md src content deploy
echo "dist/$name.tgz"
