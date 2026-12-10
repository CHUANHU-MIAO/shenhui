@echo off
chcp 936 >nul
rem Python 3.15 默认 UTF-8 模式，控制台是 GBK：强制 Python 输出用 GBK，避免中文乱码
set "PYTHONIOENCODING=gbk"
setlocal EnableExtensions
title 申辉精化综合业务管理平台

cd /d "%~dp0"

echo ==============================================================
echo   申辉精化综合业务管理平台 · 一键启动
echo ==============================================================
echo.

rem ---- 1. 定位 Python ----
rem 优先用项目自带 .venv（依赖装在这里）；没有 venv 才回落到 PATH 里的 python。
set "PYEXE="
if exist "%~dp0..\.venv\Scripts\python.exe" (
  rem 归一成绝对路径，避免 Python 对含 .. 的 exec_prefix 发出警告
  for %%I in ("%~dp0..\.venv\Scripts\python.exe") do set "PYEXE=%%~fI"
  goto :gotpython
)
for /f "tokens=*" %%P in ('where python 2^>nul') do (
  set "PYEXE=%%P"
  goto :gotpython
)
:gotpython
if "%PYEXE%"=="" (
  echo [错误] 未找到 Python。请先安装 Python 3.10 及以上版本，安装时勾选"加入 PATH"。
  goto :fail
)
echo [1/5] Python: %PYEXE%

rem ---- 2. 依赖检查；缺失则自动安装，代理失效时自动清代理重试 ----
"%PYEXE%" -c "import flask, flask_login, flask_sqlalchemy, flask_wtf, openpyxl, waitress, psycopg, argon2" >nul 2>nul
if errorlevel 1 (
  echo [2/5] 依赖不完整，正在安装（首次可能需要几分钟）...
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
  echo [2/5] 依赖已就绪
)

rem ---- 3. 数据库服务（本机 PostgreSQL 免安装包，随项目附带）----
rem 说明：PostgreSQL 没有注册成 Windows 服务，机器重启后需要先拉起进程再启动本系统。
rem 找库顺序（环境变量 → 仓库上级目录的 pg → 常见安装盘），每种都试三种目录结构：
rem   pgsql\bin  /  pg17bin\pgsql\bin  /  bin
rem   1) %SHENHUI_PG_HOME%   2) <本脚本目录>\..\pg 与 \..\..\pg
rem   3) D:\opc\shenhui\pg   4) E:\opc\pgsql
rem   5) C:\Program Files\PostgreSQL\17 与 \16
set "PG_HOME="
set "PG_BIN="
set "PG_DATA="
rem 探测主机：默认回环；回环被系统过滤时可用 SHENHUI_PG_HOST 指定局域网 IP
set "PG_HOST=%SHENHUI_PG_HOST%"
if "%PG_HOST%"=="" set "PG_HOST=127.0.0.1"
set "PG_PORT=%SHENHUI_PG_PORT%"
if "%PG_PORT%"=="" set "PG_PORT=5432"

call :find_pg "%SHENHUI_PG_HOME%"
if not defined PG_BIN call :find_pg "%~dp0..\pg"
if not defined PG_BIN call :find_pg "%~dp0..\..\pg"
if not defined PG_BIN call :find_pg "D:\opc\shenhui\pg"
if not defined PG_BIN call :find_pg "E:\opc\pgsql"
if not defined PG_BIN call :find_pg "C:\Program Files\PostgreSQL\17"
if not defined PG_BIN call :find_pg "C:\Program Files\PostgreSQL\16"
if defined SHENHUI_PG_DATA set "PG_DATA=%SHENHUI_PG_DATA%"

if not defined PG_BIN (
  echo [3/5] 未找到本机 PostgreSQL 目录，按外部数据库处理（127.0.0.1:%PG_PORT%）
  echo        若随后报"连不上数据库"，请设置 SHENHUI_PG_HOME 指向安装目录后重试。
  goto :pg_ready
)
echo [3/5] PostgreSQL: %PG_BIN%

"%PG_BIN%\pg_isready.exe" -h %PG_HOST% -p %PG_PORT% -q >nul 2>nul
if errorlevel 1 (
  echo [3/5] 数据库未运行，正在启动...（探测地址 %PG_HOST%:%PG_PORT%）
  if not exist "%PG_DATA%\PG_VERSION" (
    echo [错误] 数据库目录不存在：%PG_DATA%
    echo        如数据库装在别处，请设置环境变量 SHENHUI_PG_HOME 指向该目录。
    goto :fail
  )
  rem 上次非正常退出会留下 postmaster.pid，导致本次启动失败；此时进程已确认不在运行，可直接清理。
  if exist "%PG_DATA%\postmaster.pid" del /f /q "%PG_DATA%\postmaster.pid" >nul 2>nul
  "%PG_BIN%\pg_ctl.exe" -D "%PG_DATA%" -l "%PG_HOME%\pg.log" -o "-p %PG_PORT%" -w -t 120 start
  if errorlevel 1 (
    echo [错误] 数据库启动失败，请查看日志：%PG_HOME%\pg.log
    goto :fail
  )
) else (
  echo [3/5] 数据库已在运行
)

rem pg_ctl -w 只保证进程起来了，不保证端口真能连（曾出现"服务器已启动"但端口不通）。
rem 这里再等最多 20 秒，用 pg_isready 确认 TCP 真的可连接。
set /a PG_TRIES=0
:pg_wait
"%PG_BIN%\pg_isready.exe" -h %PG_HOST% -p %PG_PORT% -q -t 1 >nul 2>nul
if not errorlevel 1 goto :pg_ready
set /a PG_TRIES+=1
if %PG_TRIES% geq 12 (
  echo [3/5] [警告] %PG_HOST%:%PG_PORT% 仍不可连接，数据库日志尾部：
  powershell -NoProfile -Command "if (Test-Path '%PG_HOME%\pg.log') { Get-Content -Tail 15 '%PG_HOME%\pg.log' } else { Write-Host '没有找到 %PG_HOME%\pg.log' }"
  goto :pg_ready
)
ping -n 2 127.0.0.1 >nul
goto :pg_wait

:pg_ready

rem ---- 4. 数据库结构与初始化（库不存在时由 check_db / init-db 自动建库，D93）----
echo [4/5] 检查数据库结构...
"%PYEXE%" scripts\check_db.py
if errorlevel 2 (
  echo.
  echo [错误] 数据库不可用。正在收集诊断信息（把下面整段发回即可定位）...
  echo.
  "%PYEXE%" scripts\doctor.py
  goto :fail
)
if errorlevel 1 (
  echo       正在初始化数据库（首次运行或结构待升级）...
  "%PYEXE%" app.py init-db
  if errorlevel 1 (
    echo.
    echo [错误] 数据库初始化失败，请按上面的提示处理。
    goto :fail
  )
)

rem ---- 4.5 交付范围（V1.3 §1.3 一期边界）----
rem 只交付客户维护闭环；合同/时效/供应商/统一文件库/AI 助手关闭。
rem 源码与数据都保留，客户加购后删掉对应 key 重启即可恢复。
rem 与 deploy/start.sh、deploy/shenhui.service 保持一致。
set "SHENHUI_OFF_MODULES=contract,expiry,supplier,file_library,assistant"

rem ---- 5. 启动服务；延迟打开浏览器 ----
set "PORT=%SHENHUI_PORT%"
if "%PORT%"=="" set "PORT=8000"
set "URL=http://127.0.0.1:%PORT%"

echo [5/5] 正在启动服务...
echo.
echo 浏览器将在几秒后自动打开；如未打开，请手动访问：%URL%
echo 其他电脑访问请用屏幕上输出的"局域网访问"地址
echo 停止服务：在本窗口按 Ctrl + C（数据库会继续运行）
echo.
echo 默认管理员：admin / 123456（首次登录会要求改密码）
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

:find_pg
rem %~1 = 候选 PostgreSQL 根目录；命中则设置 PG_HOME / PG_BIN / PG_DATA
if "%~1"=="" exit /b 0
for %%L in ("%~1\pgsql\bin" "%~1\pg17bin\pgsql\bin" "%~1\bin") do (
  if not defined PG_BIN if exist "%%~L\pg_ctl.exe" (
    set "PG_HOME=%~f1"
    set "PG_BIN=%%~fL"
    set "PG_DATA=%~f1\data"
  )
)
exit /b 0