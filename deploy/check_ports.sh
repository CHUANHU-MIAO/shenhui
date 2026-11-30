#!/usr/bin/env bash
# 查看服务器上所有监听端口、运行中的服务、Docker 端口映射
# 用法：sudo bash deploy/check_ports.sh
echo "==================== 监听中的端口 ===================="
ss -tulpn | grep LISTEN || true
echo
echo "==================== 运行中的 systemd 服务 ===================="
systemctl list-units --type=service --state=running --no-pager || true
echo
echo "==================== Docker 容器端口 ===================="
if command -v docker >/dev/null 2>&1; then
  docker ps --format 'table {{.Names}}\t{{.Ports}}' 2>/dev/null || true
else
  echo "(未安装 Docker)"
fi
echo
echo "==================== 本服务器端口规划 ===================="
echo "80/443     已有站点 hbxazx.cn / godsay.icu（现有 Nginx），不要动"
echo "8080       已被现有 python3 服务占用，不要动"
echo "8081       业务系统（Nginx 反代 -> 127.0.0.1:8000）"
echo "8000       Flask 业务进程，只监听 127.0.0.1"
echo "5005       项目管理系统 PMS，不要动"
echo "5001/3000  其它现有服务，不要动"
echo
echo "第一阶段：WEBSITE=0 DEMO_PORT=8081 sudo -E bash deploy/install_ubuntu.sh"
echo "第二阶段：DEMO_PORT=8081 sudo -E bash deploy/install_ubuntu.sh jinfangzhuan.cn"
