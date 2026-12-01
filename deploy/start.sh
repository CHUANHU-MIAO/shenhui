#!/usr/bin/env bash
# 金方砖综合业务管理平台 · Linux 启动脚本
# 用法：./deploy/start.sh          前台运行（调试用）
# 生产环境建议用 systemd 托管，见 deploy/shenhui.service
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT/shenhui_app"

export SHENHUI_PORT="${SHENHUI_PORT:-8000}"
export SHENHUI_HOST="${SHENHUI_HOST:-127.0.0.1}"
export SHENHUI_DATA_DIR="${SHENHUI_DATA_DIR:-$ROOT/runtime}"
# 交付裁剪（与 deploy/shenhui.service 保持一致）：统一文件库（AI 助手已交付）
# 可关的 key：contract expiry customer supplier dept employee file_library assistant
export SHENHUI_OFF_MODULES="${SHENHUI_OFF_MODULES:-file_library}"

exec python3 app.py
