@echo off
chcp 936 >nul
cd /d "%~dp0.."
echo === 申辉精化综合业务管理平台 · 安装 ===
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
python -m pip install -r requirements.txt
python app.py init-db
echo === 注册计划任务 ===
schtasks /create /tn "申辉精化平台-每日备份" /tr "\"%PYEXE%\" \"%~dp0..\jobs\backup_job.py\"" /sc daily /st 02:00 /f
schtasks /create /tn "申辉精化平台-认领超时" /tr "\"%PYEXE%\" \"%~dp0..\jobs\claim_timeout_job.py\"" /sc daily /st 08:30 /f
schtasks /create /tn "申辉精化平台-开机自启" /tr "\"%~dp0..\一键启动.bat\"" /sc onlogon /f
echo === 安装完成 ===
echo 默认账号 admin / 123456，请登录后立即修改密码。
echo 启动服务：运行 start.bat
pause
