@echo off
chcp 936 >nul
setlocal EnableExtensions
title 金方砖综合业务管理平台

cd /d "%~dp0"

echo ==============================================================
echo   金方砖综合业务管理平台 · 一键启动
echo ==============================================================
echo.

rem ---- 1. 定位 Python ----
set "PYEXE="
for /f "tokens=*" %%P in ('where python 2^>nul') do (
  set "PYEXE=%%P"
  goto :gotpython
)
:gotpython
if "%PYEXE%"=="" (
  echo [错误] 未找到 Python。请先安装 Python 3.10 及以上版本，安装时勾选"加入 PATH"。
  goto :fail
)
echo [1/4] Python: %PYEXE%

rem ---- 2. 依赖检查；缺失则自动安装，代理失效时自动清代理重试 ----
"%PYEXE%" -c "import flask, flask_login, flask_sqlalchemy, flask_wtf, openpyxl, waitress" >nul 2>nul
if errorlevel 1 (
  echo [2/4] 依赖不完整，正在安装（首次可能需要几分钟）...
  "%PYEXE%" -m pip install -r requirements.txt
  if errorlevel 1 (
    echo [提示] 常规安装失败，清除代理配置后重试...
    set "HTTP_PROXY="
    set "HTTPS_PROXY="
    set "http_proxy="
    set "https_proxy="
    set "ALL_PROXY="
    set "all_proxy="
    "%PYEXE%" -m pip install --index-url https://pypi.org/simple -r requirements.txt
    if errorlevel 1 (
      echo [错误] 依赖安装失败。请手动执行：pip install -r requirements.txt
      goto :fail
    )
  )
) else (
  echo [2/4] 依赖已就绪
)

rem ---- 3. 数据库检查；首次运行自动建库并写 schema ----
set "DATA_DIR=%SHENHUI_DATA_DIR%"
if "%DATA_DIR%"=="" set "DATA_DIR=D:\shenhui"
set "DB_FILE=%DATA_DIR%\instance\system.db"
if not exist "%DB_FILE%" (
  echo [3/4] 首次运行，正在初始化数据库...
  "%PYEXE%" app.py init-db
  if errorlevel 1 (
    echo [错误] 数据库初始化失败。
    goto :fail
  )
) else (
  echo [3/4] 数据库已就绪
)

rem ---- 4. 启动服务；延迟打开浏览器 ----
set "PORT=%SHENHUI_PORT%"
if "%PORT%"=="" set "PORT=8000"
set "URL=http://127.0.0.1:%PORT%"

echo [4/4] 正在启动服务...
echo.
echo 浏览器将在几秒后自动打开；如未打开，请手动访问：%URL%
echo 其他电脑访问请用屏幕上输出的"局域网访问"地址
echo 停止服务：在本窗口按 Ctrl + C
echo.

start "" powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Sleep -Seconds 5; Start-Process '%URL%'"

"%PYEXE%" app.py
if errorlevel 1 (
  echo.
  echo [错误] 服务异常退出，请查看上方输出。
  goto :fail
)

echo.
echo 服务已停止。
pause
exit /b 0

:fail
echo.
echo ==============================================================
echo   启动失败，请按上方提示处理后重试。
echo ==============================================================
pause
exit /b 1
