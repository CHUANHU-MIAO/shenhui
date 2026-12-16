#!/usr/bin/env bash
# 申辉精化综合业务管理平台 · Linux 启动脚本
# 用法：./deploy/start.sh          前台运行（调试用）
# 生产环境建议用 systemd 托管，见 deploy/shenhui.service
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT/shenhui_app"

export SHENHUI_PORT="${SHENHUI_PORT:-8000}"
export SHENHUI_HOST="${SHENHUI_HOST:-127.0.0.1}"
export SHENHUI_DATA_DIR="${SHENHUI_DATA_DIR:-$ROOT/runtime}"
# 交付裁剪（V1.3 §1.3 一期边界，与 deploy/shenhui.service、一键启动.bat 一致）：
# 只交付客户维护闭环；合同/时效/供应商/统一文件库/AI 助手关闭。
# 源码与数据保留，客户加购后删掉对应 key 重启即可恢复。
# 可关的 key：contract expiry customer supplier dept employee file_library assistant
# 2026-12-16 客户要求交付供应商维护模块：关停清单不再含 supplier
# （如需回退关停：export SHENHUI_OFF_MODULES="${SHENHUI_OFF_MODULES:-supplier}"）
export SHENHUI_OFF_MODULES="${SHENHUI_OFF_MODULES:-}"

exec python3 app.py
