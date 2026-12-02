@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "PLAYWRIGHT_BROWSERS_PATH=%~dp0browsers"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

if not exist "runtime\python.exe" goto nobase

echo ============================================================
echo    网盘资源矩阵系统  v0.2.4   绿色版
echo    第一次启动会自动生成配置并引导激活卡密
echo ============================================================
echo.

"%~dp0runtime\python.exe" "%~dp0_setup.py"
if errorlevel 1 goto setupfail

start "" /b "%~dp0runtime\python.exe" "%~dp0_open_console.py"

echo 服务启动中,浏览器会自动打开控制台。
echo 这个窗口不要关,关掉窗口服务就停了。
echo.
"%~dp0runtime\python.exe" "%~dp0_run.py" --all
echo.
echo 服务已停止。按任意键关闭窗口。
pause >nul
exit /b 0

:nobase
echo [错误] 找不到运行环境 runtime\python.exe
echo        请确认压缩包是完整解压的(不要只解压一部分),杀毒软件误删也会这样。
echo        重新解压原压缩包再试;还不行请联系客服。
echo.
pause
exit /b 1

:setupfail
echo.
echo 设置没有完成。重新双击「启动.bat」可以再来一次。
echo.
pause
exit /b 1
