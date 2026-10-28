@echo off
chcp 936 >nul
cd /d "%~dp0"
echo.
echo   旧版 Flask 控制台(8777 端口)已被新网站取代, 正在启动新界面...
"%SystemRoot%\System32\ping.exe" -n 2 127.0.0.1 >nul 2>&1
call "%~dp0启动网站.bat" %*
