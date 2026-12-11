@echo off
chcp 936 >nul
cd /d "%~dp0.."
echo === 申辉精化综合业务管理平台 · 安装 ===
rem 优先用项目自带 .venv（依赖装在这里）；没有 venv 才回落到 PATH 里的 python。
set "PYEXE="
if exist "%~dp0..\..\.venv\Scripts\python.exe" (
  for %%I in ("%~dp0..\..\.venv\Scripts\python.exe") do set "PYEXE=%%~fI"
  goto :gotpython
)
where python >nul 2>nul
if errorlevel 1 (
  echo 未找到 python，请先安装 Python 3.10 及以上版本并加入 PATH。
  pause
  exit /b 1
)
for /f "tokens=*" %%P in ('where python') do (
  set "PYEXE=%%P"
  goto :gotpython
)
:gotpython
set "JOB_DIR=%~dp0.."
set "APP_DIR=%~dp0.."
"%PYEXE%" -m pip install -r requirements.txt
"%PYEXE%" app.py init-db
echo === 注册计划任务 ===
schtasks /create /tn "申辉精化平台-每日备份" /tr "\"%PYEXE%\" \"%~dp0..\jobs\backup_job.py\"" /sc daily /st 02:00 /f
schtasks /create /tn "申辉精化平台-认领超时" /tr "\"%PYEXE%\" \"%~dp0..\jobs\claim_timeout_job.py\"" /sc daily /st 08:30 /f
schtasks /create /tn "申辉精化平台-回收候选" /tr "\"%PYEXE%\" \"%JOB_DIR%\jobs\recycle_job.py\"" /sc daily /st 02:30 /f
schtasks /create /tn "申辉精化平台-停滞扫描" /tr "\"%PYEXE%\" \"%JOB_DIR%\jobs\stale_job.py\"" /sc daily /st 03:00 /f
schtasks /create /tn "申辉精化平台-通知投递" /tr "\"%PYEXE%\" \"%JOB_DIR%\jobs\notification_job.py\"" /sc daily /st 09:00 /f
schtasks /create /tn "申辉精化平台-样品对账" /tr "\"%PYEXE%\" \"%JOB_DIR%\jobs\sample_reconcile_job.py\"" /sc daily /st 03:30 /f
schtasks /create /tn "申辉精化平台-健康度重算" /tr "\"%PYEXE%\" \"%JOB_DIR%\jobs\health_recalc_job.py\"" /sc daily /st 04:00 /f
schtasks /create /tn "申辉精化平台-钉钉同步" /tr "cmd.exe /d /c \"cd /d \"%APP_DIR%\" && set \"PYTHONPATH=%APP_DIR%\" && \"%PYEXE%\" -m flask --app app dingtalk-sync --mode all\"" /sc daily /st 01:00 /f
schtasks /create /tn "申辉精化平台-开机自启" /tr "\"%~dp0..\一键启动.bat\"" /sc onlogon /f
echo === 安装完成 ===
echo 默认账号 admin / 123456，请登录后立即修改密码。
echo 启动服务：运行 start.bat
pause
