@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PLAYWRIGHT_BROWSERS_PATH=%~dp0browsers"

echo ============================================================
echo    网盘资源矩阵系统  v0.2.4   一键安装版
echo.
echo    第一次会联网下载运行环境(约 300MB),装完以后不再下载
echo    全程自动,不需要装 Python、不需要敲命令
echo ============================================================
echo.

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0_install.ps1"
if errorlevel 1 (
    echo.
    echo [没有装完] 请把上面的红字截图发给客服。
    echo            网络恢复后重新双击本文件,会从断的地方接着装。
    echo.
    pause
    exit /b 1
)

start "" /b "%~dp0runtime\python.exe" "%~dp0_open_console.py"

echo 服务启动中,浏览器会自动打开控制台。
echo 这个窗口不要关,关掉窗口服务就停了。
echo.
"%~dp0runtime\python.exe" "%~dp0_run.py" --all
echo.
echo 服务已停止。按任意键关闭窗口。
pause >nul
exit /b 0
