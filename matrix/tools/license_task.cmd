@echo off
rem ============================================================
rem  Windows Task Scheduler entry (zidongfatieyanghao-license).
rem  卡密授权服务器常驻:主服务开启 LICENSE_REQUIRED 后,
rem  心跳/激活都打 http://127.0.0.1:9777,这台必须一直在。
rem  1) If port 9777 is already listening, do nothing (single instance).
rem  2) Else run license_server/boot.py in the foreground.
rem ============================================================
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d D:\code\zidongfatieyanghao
if errorlevel 1 exit /b 1

powershell -NoProfile -Command "if (Get-NetTCPConnection -LocalPort 9777 -State Listen -ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }"
if not errorlevel 1 (
    echo [task] port 9777 already listening, skip
    exit /b 0
)

echo ==== %date% %time% license server start ==== > logs\license_task.out
"C:\Program Files\Python313\python.exe" license_server\boot.py >> logs\license_task.out 2>&1
exit /b %errorlevel%
