#!/usr/bin/env bash
# ==============================================================
# 申辉精化综合业务管理平台（正式版）· Ubuntu 一键安装
#
# 说明：官网静态站已拆分到独立仓库 guanwang-jfz（jinfangzhuan.cn 的页面、
# 图片与 Nginx 官网段都在那边），本仓库只管业务系统。
# WEBSITE 变量保留以兼容旧调用，但脚本内强制为 0，官网相关分支不会执行。
#
# 服务器上 git clone 本仓库后，在仓库目录里执行：
#   sudo bash deploy/install_ubuntu.sh 121.43.152.108
#
# 服务器 80/443 已有站点、8080 被其它服务占用时，用 DEMO_PORT 换端口：
#   DEMO_PORT=8081 sudo -E bash deploy/install_ubuntu.sh
#
# 只生成业务系统反代配置，不复制任何静态页、不占用 80 端口。
#
# 数据库用 PostgreSQL（本机安装）：脚本自动建角色/库、把连接串写进
# /etc/shenhui/db.env（640 root:www-data），再按 D12 规则执行 Alembic
# 迁移（db-upgrade，空库/真实旧库/旧 create_all 库三态自动判别），
# 最后执行 init-db 只做幂等播种。表结构不再由 create_all 生成。
# 重跑脚本会复用已有密码与数据；PG_DB / PG_USER 可用环境变量覆盖。
#
# 端口冲突时可覆盖（APP_PORT / DEMO_PORT 两个）：
#   APP_PORT=8100 DEMO_PORT=8181 sudo -E bash deploy/install_ubuntu.sh 121.43.152.108
#
# 官网按钮要指向别处时，改 guanwang-jfz 仓库的 assets/demo-config.js。
# ==============================================================
set -euo pipefail

HOST="${1:-121.43.152.108}"
APP_PORT="${APP_PORT:-8000}"        # Flask 后端，仅监听 127.0.0.1
DEMO_PORT="${DEMO_PORT:-8080}"      # Nginx 对外承载业务系统
WEB_PORT="${WEB_PORT:-80}"          # 保留：旧版官网段用，本脚本不再使用
WEBSITE="${WEBSITE:-0}"             # 官网已拆到 guanwang-jfz，固定为 0
# 官网静态站已迁出本仓库，传入 WEBSITE=1 也按 0 处理，避免脚本去找不存在的 website/
if [[ "$WEBSITE" != "0" ]]; then
  echo "⚠ 官网静态站已拆分到独立仓库 guanwang-jfz，本脚本只部署业务系统（按 WEBSITE=0 执行）。"
  WEBSITE=0
fi
# 默认指向本项目固定公网 IP：HOST 常传域名，而 Cloudflare 不代理 8081，
# 用域名拼按钮地址会打不开。换服务器时用 DEMO_PUBLIC_URL 覆盖。
DEMO_PUBLIC_URL="${DEMO_PUBLIC_URL:-http://121.43.152.108:${DEMO_PORT}/}"

PKG_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEST="/opt/shenhui"
WEBROOT="/var/www/jinfangzhuan"

if [[ "$WEBSITE" == "1" ]]; then
  MODE_NOTE="官网 + 业务系统"
  WEB_NOTE=" / 官网 $WEB_PORT"
else
  MODE_NOTE="仅业务系统"
  WEB_NOTE=""
fi

if [[ "$EUID" -ne 0 ]]; then
  echo "请用 sudo 运行：sudo bash deploy/install_ubuntu.sh"
  exit 1
fi

echo "== 0. 当前监听端口（先看清服务器上已有的服务）=="
ss -ltnp 2>/dev/null | sed -n '1,40p' || true
echo

port_busy() {
  ss -ltn 2>/dev/null | awk 'NR>1 {print $4}' | grep -qE "[:.]${1}$"
}

# 本部署上一阶段生成的 Nginx 站点自己占着同一个 DEMO_PORT，
# 重跑时会被覆盖成同样端口的新配置，属于可复用，不算端口冲突。
own_nginx_listen() {
  local p="$1" conf=/etc/nginx/sites-available/jinfangzhuan
  [[ -f "$conf" ]] || return 1
  grep -qE "^[[:space:]]*listen[[:space:]]+${p};" "$conf" || return 1
  ss -ltnp 2>/dev/null | grep -E "[:.]${p}[[:space:]]" | grep -q 'nginx'
}

# 重复安装时先停掉自己，避免把自身占的端口误判成冲突
if systemctl is-active --quiet shenhui 2>/dev/null; then
  systemctl stop shenhui
fi

for p in "$APP_PORT" "$DEMO_PORT"; do
  if port_busy "$p" && ! own_nginx_listen "$p"; then
    echo "✗ 端口 $p 已被占用，改用其它端口再试："
    echo "    DEMO_PORT=8082 bash deploy/install_ubuntu.sh $HOST"
    echo "    或者：APP_PORT=8100 DEMO_PORT=8181 bash deploy/install_ubuntu.sh $HOST"
    ss -ltnp 2>/dev/null | grep -E "[:.]${p}([[:space:]]|$)" || true
    exit 1
  fi
  if port_busy "$p"; then
    echo "端口 $p 由本部署上一阶段的 Nginx 配置占用，本次重跑将复用并覆盖"
  fi
done
if [[ "$WEBSITE" == "1" ]] && port_busy "$WEB_PORT"; then
  echo "⚠ 端口 $WEB_PORT 已被占用。若占用者是已有 Nginx，脚本会自动共用；"
  echo "  若不是 Nginx，请用 WEB_PORT=其它端口 重新运行。"
fi
echo "安装模式：$MODE_NOTE"
echo "端口：后端 $APP_PORT / 业务系统 $DEMO_PORT$WEB_NOTE"
echo

echo "== 1. 检查系统依赖 =="
need=()
command -v python3   >/dev/null 2>&1 || need+=(python3)
command -v nginx     >/dev/null 2>&1 || need+=(nginx)
command -v unzip     >/dev/null 2>&1 || need+=(unzip)
command -v curl      >/dev/null 2>&1 || need+=(curl)
command -v psql      >/dev/null 2>&1 || need+=(postgresql postgresql-client libpq-dev)
python3 -c 'import ensurepip' >/dev/null 2>&1 || need+=(python3-venv)
if (( ${#need[@]} )); then
  echo "需要安装：${need[*]}"
  apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${need[@]}"
else
  echo "依赖齐全"
fi
echo

echo "== 2. 释放程序文件（仓库 -> 运行目录）=="
mkdir -p "$DEST/shenhui_app" "$DEST/runtime"
cp -a "$PKG_ROOT/shenhui_app/."     "$DEST/shenhui_app/"
cp -a "$PKG_ROOT/requirements.txt"  "$DEST/"
# 复制 alembic.ini：日常升级走 db-upgrade（不依赖本文件），
# 但回滚需要用标准 alembic 命令，/opt/shenhui 里得有它。
cp -a "$PKG_ROOT/alembic.ini"       "$DEST/"
if [[ "$WEBSITE" == "1" ]]; then
  mkdir -p "$WEBROOT/assets"
  cp -a "$PKG_ROOT/website/." "$WEBROOT/"
  echo "官网目录：$WEBROOT"
else
  echo "不释放任何静态页（官网在 guanwang-jfz 仓库），80/443 现有站点保持原样"
fi
# 仓库里不含 runtime/：附件与备份落在这里，库本身在 PostgreSQL 里
echo "程序目录：$DEST（附件 runtime/，数据库 PostgreSQL）"
echo

echo "== 3. 创建 Python 虚拟环境并安装依赖 =="
if [[ ! -x "$DEST/.venv/bin/python3" ]]; then
  python3 -m venv "$DEST/.venv"
fi
"$DEST/.venv/bin/pip" install -q -r "$DEST/requirements.txt"
echo "依赖安装完成（Flask / Flask-Login / Flask-SQLAlchemy / Flask-WTF / openpyxl / waitress / psycopg）"
echo

echo "== 4. 数据库（PostgreSQL）=="
PG_DB="${PG_DB:-shenhui}"
PG_USER="${PG_USER:-shenhui}"
DB_ENV=/etc/shenhui/db.env
mkdir -p /etc/shenhui

systemctl enable --now postgresql >/dev/null 2>&1 || systemctl start postgresql

# 复用上次生成的密码：重跑脚本不能让库密码和配置文件对不上
if [[ -f "$DB_ENV" ]]; then
  EXIST_URL="$(grep -m1 '^SHENHUI_DATABASE_URL=' "$DB_ENV" | cut -d= -f2- || true)"
  PG_PASSWORD="$(printf '%s' "$EXIST_URL" | sed -n 's|.*://[^:]*:\([^@]*\)@.*|\1|p')"
fi
if [[ -z "${PG_PASSWORD:-}" ]]; then
  PG_PASSWORD="$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24)"
  echo "已生成新的数据库密码"
fi

if su - postgres -c "psql -tAc \"SELECT 1 FROM pg_roles WHERE rolname='${PG_USER}'\"" | grep -q 1; then
  su - postgres -c "psql -q -c \"ALTER ROLE ${PG_USER} WITH LOGIN PASSWORD '${PG_PASSWORD}'\"" >/dev/null
  echo "角色 ${PG_USER} 已存在，密码已与配置文件对齐"
else
  su - postgres -c "psql -q -c \"CREATE ROLE ${PG_USER} LOGIN PASSWORD '${PG_PASSWORD}'\"" >/dev/null
  echo "已创建角色 ${PG_USER}"
fi

if su - postgres -c "psql -tAc \"SELECT 1 FROM pg_database WHERE datname='${PG_DB}'\"" | grep -q 1; then
  echo "数据库 ${PG_DB} 已存在，保留现有数据"
else
  su - postgres -c "psql -q -c \"CREATE DATABASE ${PG_DB} OWNER ${PG_USER} ENCODING 'UTF8'\"" >/dev/null
  echo "已创建数据库 ${PG_DB}（UTF8）"
fi

umask 077
cat > "$DB_ENV" <<ENVEOF
SHENHUI_DATABASE_URL=postgresql://${PG_USER}:${PG_PASSWORD}@127.0.0.1:5432/${PG_DB}
ENVEOF
umask 022
chown root:www-data "$DB_ENV"
chmod 640 "$DB_ENV"
echo "连接串已写入 $DB_ENV（root:www-data 640，密码不落日志）"
echo

echo "== 5. 数据库结构迁移 + 初始化数据（先 Alembic 迁移，再播种）=="
chown -R www-data:www-data "$DEST"

# 统一入口：db-upgrade 与 init-db 共用 migrations/versioning 的 D12 探测逻辑。
# PYTHONPATH 显式指向 shenhui_app，避免 flask --app 绝对路径导入不到 config/models。
run_app_cli() {
  sudo -u www-data env \
    SHENHUI_ENV=prod \
    SHENHUI_DATA_DIR="$DEST/runtime" \
    SHENHUI_DATABASE_URL="postgresql://${PG_USER}:${PG_PASSWORD}@127.0.0.1:5432/${PG_DB}" \
    PYTHONPATH="$DEST/shenhui_app" \
    "$DEST/.venv/bin/python3" -m flask --app "$DEST/shenhui_app/app.py" "$@"
}

# 结构无法判定时 db-upgrade 返回非零，set -e 会让脚本停在这里而不是带病启动。
run_app_cli db-upgrade 2>&1 | tail -20
run_app_cli init-db 2>&1 | tail -5
run_app_cli db-info 2>&1 | tail -5 || true
echo

echo "== 6. 官网按钮地址 =="
echo "本脚本不改官网文件。官网按钮地址在 guanwang-jfz 仓库的 assets/demo-config.js 里配置。"
echo "本机业务系统地址：http://${HOST}:${DEMO_PORT}/（换 IP 后同步改那边这一行）"
echo

echo "== 7. 生成 systemd 服务 =="
sed -e "s|Environment=SHENHUI_PORT=8000|Environment=SHENHUI_PORT=${APP_PORT}|" \
    "$PKG_ROOT/deploy/shenhui.service" \
    > /etc/systemd/system/shenhui.service
# 2026-12-16 复审 P1-13：备份定时任务纳入安装流程（此前缺失，新环境无备份）
cp "$PKG_ROOT/deploy/backup_db.sh" /opt/shenhui/deploy/backup_db.sh
chmod 755 /opt/shenhui/deploy/backup_db.sh
cp "$PKG_ROOT/deploy/shenhui-backup.service" /etc/systemd/system/shenhui-backup.service
cp "$PKG_ROOT/deploy/shenhui-backup.timer" /etc/systemd/system/shenhui-backup.timer
systemctl enable --now shenhui-backup.timer

cp "$PKG_ROOT/deploy/shenhui-claim-timeout.service" \
   /etc/systemd/system/shenhui-claim-timeout.service
cp "$PKG_ROOT/deploy/shenhui-claim-timeout.timer" \
   /etc/systemd/system/shenhui-claim-timeout.timer
cp "$PKG_ROOT/deploy/shenhui-recycle.service" \
   /etc/systemd/system/shenhui-recycle.service
cp "$PKG_ROOT/deploy/shenhui-recycle.timer" \
   /etc/systemd/system/shenhui-recycle.timer
cp "$PKG_ROOT/deploy/shenhui-stale.service" \
   /etc/systemd/system/shenhui-stale.service
cp "$PKG_ROOT/deploy/shenhui-stale.timer" \
   /etc/systemd/system/shenhui-stale.timer
cp "$PKG_ROOT/deploy/shenhui-notification.service" \
   /etc/systemd/system/shenhui-notification.service
cp "$PKG_ROOT/deploy/shenhui-notification.timer" \
   /etc/systemd/system/shenhui-notification.timer
cp "$PKG_ROOT/deploy/shenhui-sample-reconcile.service" \
   /etc/systemd/system/shenhui-sample-reconcile.service
cp "$PKG_ROOT/deploy/shenhui-sample-reconcile.timer" \
   /etc/systemd/system/shenhui-sample-reconcile.timer
cp "$PKG_ROOT/deploy/shenhui-health-recalc.service" \
   /etc/systemd/system/shenhui-health-recalc.service
cp "$PKG_ROOT/deploy/shenhui-health-recalc.timer" \
   /etc/systemd/system/shenhui-health-recalc.timer
cp "$PKG_ROOT/deploy/shenhui-dingtalk-sync.service" \
   /etc/systemd/system/shenhui-dingtalk-sync.service
cp "$PKG_ROOT/deploy/shenhui-dingtalk-sync.timer" \
   /etc/systemd/system/shenhui-dingtalk-sync.timer
echo "ExecStart=$DEST/.venv/bin/python3 $DEST/shenhui_app/app.py  PORT=$APP_PORT"
echo "认领超时任务：每日 08:30（shenhui-claim-timeout.timer）"
echo "业务定时任务：钉钉 01:00、回收候选 02:30、停滞 03:00、样品对账 03:30、健康度 04:00、通知 09:00"
echo

echo "== 8. 生成 Nginx 配置 =="
CONF=/etc/nginx/sites-available/jinfangzhuan
if [[ "$WEBSITE" == "1" ]]; then
  cp "$PKG_ROOT/deploy/nginx-all.conf" "$CONF"
  sed -i -e "s|listen 8080;|listen ${DEMO_PORT};|g" \
         -e "s|listen 80 default_server;|listen ${WEB_PORT} default_server;|" \
         -e "s|http://127.0.0.1:8000|http://127.0.0.1:${APP_PORT}|g" "$CONF"

  # 服务器上若已有别的 default_server 站点，不能重复声明，改为按主机名匹配
  OTHER_DEFAULT=false
  for f in /etc/nginx/sites-enabled/*; do
    [[ -e "$f" ]] || continue
    if [[ "$(readlink -f "$f")" == "$(readlink -f "$CONF")" ]]; then continue; fi
    if grep -q "default_server" "$f"; then OTHER_DEFAULT=true; break; fi
  done
  if [[ "$OTHER_DEFAULT" == true ]]; then
    sed -i "0,/listen ${WEB_PORT} default_server;/s//listen ${WEB_PORT};/" "$CONF"
    sed -i "0,/server_name _;/s//server_name ${HOST} www.${HOST};/" "$CONF"
    echo "检测到已有 default_server 站点，官网段改为 server_name ${HOST} www.${HOST} 共用 ${WEB_PORT} 端口"
  fi
else
  # 只有业务系统反代，绝不监听 80/443，不碰现有站点
  cp "$PKG_ROOT/deploy/nginx-app-only.conf" "$CONF"
  sed -i -e "s|listen 8080;|listen ${DEMO_PORT};|g" \
         -e "s|http://127.0.0.1:8000|http://127.0.0.1:${APP_PORT}|g" "$CONF"
  echo "仅业务系统模式：Nginx 只新增 listen ${DEMO_PORT}（反代 127.0.0.1:${APP_PORT}），80/443 不受影响"
fi
ln -sfn "$CONF" /etc/nginx/sites-enabled/jinfangzhuan
nginx -t
echo

echo "== 9. 权限与防火墙 =="
chown -R www-data:www-data "$DEST"
if [[ "$WEBSITE" == "1" ]]; then
  chown -R www-data:www-data "$WEBROOT"
  chmod -R 755 "$WEBROOT"
fi
if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "Status: active"; then
  ufw allow "${DEMO_PORT}/tcp" >/dev/null
  if [[ "$WEBSITE" == "1" ]]; then ufw allow "${WEB_PORT}/tcp" >/dev/null; fi
  echo "ufw 已放行 $DEMO_PORT$WEB_NOTE"
else
  echo "系统防火墙未启用或未安装 ufw；请到云厂商安全组放行 $DEMO_PORT$WEB_NOTE"
fi
echo

echo "== 10. 启动服务 =="
systemctl daemon-reload
systemctl enable shenhui >/dev/null
# 重复安装（git pull 后重跑）必须 restart，否则 waitress 仍跑旧代码
systemctl restart shenhui
echo "shenhui 已重启，加载本次释放的代码"
systemctl enable --now shenhui-claim-timeout.timer >/dev/null
echo "shenhui-claim-timeout.timer 已启用，每日 08:30 执行认领超时扫描"
systemctl enable --now shenhui-dingtalk-sync.timer >/dev/null
systemctl enable --now shenhui-recycle.timer >/dev/null
systemctl enable --now shenhui-stale.timer >/dev/null
systemctl enable --now shenhui-sample-reconcile.timer >/dev/null
systemctl enable --now shenhui-health-recalc.timer >/dev/null
systemctl enable --now shenhui-notification.timer >/dev/null
echo "6 个业务 timer 已启用：钉钉同步、回收候选、停滞扫描、样品对账、健康度重算、通知投递"
systemctl enable --now nginx >/dev/null 2>&1 || systemctl start nginx
systemctl reload nginx
systemctl is-active shenhui | sed 's/^/shenhui: /'
echo

echo "== 11. 本机健康检查（最多等 30 秒）=="
for i in $(seq 1 15); do
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "http://127.0.0.1:${APP_PORT}/" || true)
  [[ "$code" == "200" ]] && break
  sleep 2
done
for u in "http://127.0.0.1:${APP_PORT}/" "http://127.0.0.1:${DEMO_PORT}/"; do
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 8 "$u" || true)
  echo "$u -> $code"
done
if [[ "$WEBSITE" == "1" ]]; then
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 8 \
    -H "Host: ${HOST}" "http://127.0.0.1:${WEB_PORT}/" || true)
  echo "官网(Host: ${HOST}) -> $code"
fi
echo

echo "==================== 部署完成 ===================="
echo "业务系统：    http://${HOST}:${DEMO_PORT}/"
echo "PMS 入口：    http://${HOST}:5005/   （服务器原有服务，未改动）"
echo "后端 ${APP_PORT} 只监听 127.0.0.1，不对公网开放"
echo "官网静态站：已独立到 guanwang-jfz 仓库，按其 README 部署到 80 端口"
echo
echo "常用命令："
echo "  systemctl status shenhui              # 看状态"
echo "  systemctl restart shenhui      # 重启业务系统"
echo "  journalctl -u shenhui -f             # 看实时日志"
echo "  sudo bash deploy/check_ports.sh     # 查端口与服务"
echo "  更新代码：在仓库目录执行 sudo git pull，再重跑本脚本（不会清空业务数据）"
echo
echo "数据库：PostgreSQL ${PG_DB}（连接串 /etc/shenhui/db.env）"
echo "  手动备份库：sudo -u postgres pg_dump -Fc ${PG_DB} > /tmp/${PG_DB}.dump"
echo "  看库表数量：cd /opt/shenhui && sudo -u www-data env SHENHUI_ENV=prod SHENHUI_DATA_DIR=/opt/shenhui/runtime SHENHUI_DATABASE_URL=\"\$(grep -m1 SHENHUI_DATABASE_URL /etc/shenhui/db.env | cut -d= -f2-)\" .venv/bin/python3 -m flask --app shenhui_app/app.py db-info"
echo "=================================================="
