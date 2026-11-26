#!/usr/bin/env bash
# 金方砖演示系统 · Linux 启动脚本
# 用法：./deploy/start.sh          前台运行（调试用）
# 生产环境建议用 systemd 托管，见 deploy/shenhui-demo.service
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

export PORT="${PORT:-8000}"
export SHENHUI_HOST="${SHENHUI_HOST:-127.0.0.1}"
export SHENHUI_DATA_DIR="${SHENHUI_DATA_DIR:-$ROOT/runtime}"

exec python3 demo_launcher.py
