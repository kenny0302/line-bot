#!/usr/bin/env bash
# lint 與測試；CI 和 deploy/remote-deploy.sh 都跑這支
set -euo pipefail
cd "$(dirname "$0")/.."
uv run ruff check .
uv run pytest -q "$@"
