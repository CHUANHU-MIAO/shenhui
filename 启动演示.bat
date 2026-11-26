@echo off
chcp 65001 >nul
title 金方砖综合业务管理平台 · 演示模式
cd /d "%~dp0"
echo.
echo  正在启动演示系统（免登录，打开即进工作台）...
echo  本地访问： http://127.0.0.1:8000
echo  停止服务： 直接关闭本窗口或按 Ctrl + C
echo.
set "PORT=8000"
set "SHENHUI_HOST=0.0.0.0"
python demo_launcher.py
pause
