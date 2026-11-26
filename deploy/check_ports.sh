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
echo "==================== 本部署包占用的端口 ===================="
echo "80    官网静态站（Nginx）"
echo "8080  第二套演示系统（Nginx -> 127.0.0.1:8000）"
echo "8000  Flask 演示进程（只监听 127.0.0.1）"
echo "5005  第一套项目管理系统演示（服务器原有服务，不要动）"
echo
echo "端口被占用时：APP_PORT=8100 DEMO_PORT=8181 WEB_PORT=8081 sudo -E bash deploy/install_ubuntu.sh"
