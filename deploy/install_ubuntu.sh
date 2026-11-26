#!/usr/bin/env bash
# ==============================================================
# 金方砖 官网 + 综合业务管理平台演示版 · Ubuntu 一键安装
#
# 服务器上 git clone 仓库后，在仓库目录里执行：
#   sudo bash deploy/install_ubuntu.sh
#   sudo bash deploy/install_ubuntu.sh 121.43.152.108      # 指定公网 IP 或域名
# 脚本把运行文件复制到 /opt/shenhui-demo、官网复制到 /var/www/jinfangzhuan
# 仓库里不放演示库，首次启动由 demo_launcher.py 自动建库并灌入样例数据
#
# 端口冲突时可覆盖（三个都能改）：
#   APP_PORT=8100 DEMO_PORT=8181 WEB_PORT=8081 \
#     sudo -E bash deploy/install_ubuntu.sh 121.43.152.108
#
# 有域名 + HTTPS 时直接给完整地址：
#   DEMO_PUBLIC_URL=https://demo.example.com/ \
#     sudo -E bash deploy/install_ubuntu.sh example.com
# ==============================================================
set -euo pipefail

HOST="${1:-121.43.152.108}"
APP_PORT="${APP_PORT:-8000}"        # Flask 后端，仅监听 127.0.0.1
DEMO_PORT="${DEMO_PORT:-8080}"      # Nginx 对外承载演示系统
WEB_PORT="${WEB_PORT:-80}"          # Nginx 对外承载官网静态页
DEMO_PUBLIC_URL="${DEMO_PUBLIC_URL:-http://${HOST}:${DEMO_PORT}/}"

PKG_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEST="/opt/shenhui-demo"
WEBROOT="/var/www/jinfangzhuan"

if [[ "$EUID" -ne 0 ]]; then
  echo "请用 sudo 运行：sudo bash deploy/install_ubuntu.sh"
  exit 1
fi

echo "== 0. 当前监听端口（先看清服务器上已有的两个服务）=="
ss -ltnp 2>/dev/null | sed -n '1,40p' || true
echo

port_busy() {
  ss -ltn 2>/dev/null | awk 'NR>1 {print $4}' | grep -qE "[:.]${1}$"
}

# 重复安装时先停掉自己，避免把自身占的端口误判成冲突
if systemctl is-active --quiet shenhui-demo 2>/dev/null; then
  systemctl stop shenhui-demo
fi

for p in "$APP_PORT" "$DEMO_PORT"; do
  if port_busy "$p"; then
    echo "✗ 端口 $p 已被占用，改用其它端口再试："
    echo "    APP_PORT=8100 DEMO_PORT=8181 sudo -E bash deploy/install_ubuntu.sh $HOST"
    ss -ltnp 2>/dev/null | grep -E "[:.]${p}([[:space:]]|$)" || true
    exit 1
  fi
done
if port_busy "$WEB_PORT"; then
  echo "⚠ 端口 $WEB_PORT 已被占用。若占用者是已有 Nginx，脚本会自动共用；"
  echo "  若不是 Nginx，请用 WEB_PORT=其它端口 重新运行。"
fi
echo "端口检查通过：后端 $APP_PORT / 演示 $DEMO_PORT / 官网 $WEB_PORT"
echo

echo "== 1. 检查系统依赖 =="
need=()
command -v python3   >/dev/null 2>&1 || need+=(python3)
command -v nginx     >/dev/null 2>&1 || need+=(nginx)
command -v unzip     >/dev/null 2>&1 || need+=(unzip)
command -v curl      >/dev/null 2>&1 || need+=(curl)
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
mkdir -p "$DEST/shenhui_app" "$DEST/demo_assets/raw" "$DEST/runtime" "$WEBROOT/assets"
cp -a "$PKG_ROOT/shenhui_app/."     "$DEST/shenhui_app/"
cp -a "$PKG_ROOT/demo_assets/raw/." "$DEST/demo_assets/raw/"
cp -a "$PKG_ROOT/demo_launcher.py" "$PKG_ROOT/demo_seed.py" \
      "$PKG_ROOT/requirements.txt"  "$DEST/"
cp -a "$PKG_ROOT/website/."         "$WEBROOT/"
# 仓库里不含 runtime/：首次启动时 demo_launcher.py 自动建库并灌 10 客户 / 14 合同 / 9 时效 / 10 附件
echo "程序目录：$DEST（演示库首次启动自动生成）"
echo "官网目录：$WEBROOT"
echo

echo "== 3. 创建 Python 虚拟环境并安装依赖 =="
if [[ ! -x "$DEST/.venv/bin/python3" ]]; then
  python3 -m venv "$DEST/.venv"
fi
"$DEST/.venv/bin/pip" install -q -r "$DEST/requirements.txt"
echo "依赖安装完成（Flask / Flask-Login / Flask-SQLAlchemy / Flask-WTF / openpyxl / waitress）"
echo

echo "== 4. 把官网上的「第二套演示」按钮指向真实地址 =="
sed -i "s|^window.DEMO_URL = .*|window.DEMO_URL = \"${DEMO_PUBLIC_URL}\";|" \
  "$WEBROOT/assets/demo-config.js"
grep '^window.DEMO_URL' "$WEBROOT/assets/demo-config.js"
echo "第一套（5005）保持原样，不动服务器上已有的服务"
echo

echo "== 5. 生成 systemd 服务 =="
sed -e "s|Environment=PORT=8000|Environment=PORT=${APP_PORT}|" \
    "$PKG_ROOT/deploy/shenhui-demo.service" \
    > /etc/systemd/system/shenhui-demo.service
echo "ExecStart=$DEST/.venv/bin/python3 demo_launcher.py  PORT=$APP_PORT"
echo

echo "== 6. 生成 Nginx 配置（官网 + 演示站一份配置管好）=="
CONF=/etc/nginx/sites-available/jinfangzhuan
cp "$PKG_ROOT/deploy/nginx-all.conf" "$CONF"
sed -i -e "s|listen 8080;|listen ${DEMO_PORT};|g" \
       -e "s|listen 80 default_server;|listen ${WEB_PORT} default_server;|" \
       -e "s|http://127.0.0.1:8000|http://127.0.0.1:${APP_PORT}|g" "$CONF"

# 服务器上若已有别的 default_server 站点，不能重复声明，改为按主机名匹配
OTHER_DEFAULT=false
for f in /etc/nginx/sites-enabled/*; do
  [[ -e "$f" ]] || continue
  [[ "$(readlink -f "$f")" == "$(readlink -f "$CONF")" ]] && continue
  if grep -q "default_server" "$f"; then OTHER_DEFAULT=true; break; fi
done
if [[ "$OTHER_DEFAULT" == true ]]; then
  sed -i "0,/listen ${WEB_PORT} default_server;/s//listen ${WEB_PORT};/" "$CONF"
  sed -i "0,/server_name _;/s//server_name ${HOST};/" "$CONF"
  echo "检测到已有 default_server 站点，官网段改为 server_name ${HOST} 共用 ${WEB_PORT} 端口"
fi
ln -sfn "$CONF" /etc/nginx/sites-enabled/jinfangzhuan
nginx -t
echo

echo "== 7. 权限与防火墙 =="
chown -R www-data:www-data "$DEST" "$WEBROOT"
chmod -R 755 "$WEBROOT"
if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "Status: active"; then
  ufw allow "${WEB_PORT}/tcp" >/dev/null
  ufw allow "${DEMO_PORT}/tcp" >/dev/null
  echo "ufw 已放行 ${WEB_PORT} / ${DEMO_PORT}"
else
  echo "系统防火墙未启用或未安装 ufw；请到云厂商安全组放行 ${WEB_PORT} 与 ${DEMO_PORT}"
fi
echo

echo "== 8. 启动服务 =="
systemctl daemon-reload
systemctl enable --now shenhui-demo >/dev/null
systemctl enable --now nginx >/dev/null 2>&1 || systemctl start nginx
systemctl reload nginx
systemctl is-active shenhui-demo | sed 's/^/shenhui-demo: /'
echo

echo "== 9. 本机健康检查（首次启动需建库灌数据，最多等 30 秒）=="
for i in $(seq 1 15); do
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "http://127.0.0.1:${APP_PORT}/" || true)
  [[ "$code" == "200" ]] && break
  sleep 2
done
for u in "http://127.0.0.1:${APP_PORT}/" "http://127.0.0.1:${DEMO_PORT}/"; do
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 8 "$u" || true)
  echo "$u -> $code"
done
code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 8 \
  -H "Host: ${HOST}" "http://127.0.0.1:${WEB_PORT}/" || true)
echo "官网(Host: ${HOST}) -> $code"
echo

echo "==================== 部署完成 ===================="
echo "官网：        http://${HOST}:${WEB_PORT}/"
echo "第二套演示：  ${DEMO_PUBLIC_URL}"
echo "第一套演示：  http://${HOST}:5005/   （服务器原有服务，未改动）"
echo "后端 ${APP_PORT} 只监听 127.0.0.1，不对公网开放"
echo
echo "常用命令："
echo "  systemctl status shenhui-demo        # 看状态"
echo "  systemctl restart shenhui-demo      # 重启演示"
echo "  journalctl -u shenhui-demo -f       # 看实时日志"
echo "  sudo bash deploy/check_ports.sh     # 查端口与服务"
echo "  更新代码：在仓库目录执行 sudo git pull，再重跑本脚本（不会清空演示数据）"
echo "=================================================="
