@echo off
rem ============================================================
rem  Windows Task Scheduler entry (zidongfatieyanghao-daily).
rem  1) If port 9006 is already listening, do nothing (single instance).
rem  2) Else run the service in the foreground so the task stays alive.
rem  Console output goes to logs\service_task.out (truncated each start);
rem  the app itself also rotates logs\matrix.log.
rem ============================================================
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
rem ★ 2026-11-24:授权模块拒绝被 PYTHONPATH 注入的解释器（09:48 全挂 4 分钟）。
rem   计划任务环境目前干净，但手工运行或环境被污染时会拒启 —— 主动清掉。
set PYTHONPATH=
cd /d D:\code\zidongfatieyanghao
if errorlevel 1 exit /b 1

powershell -NoProfile -Command "if (Get-NetTCPConnection -LocalPort 9006 -State Listen -ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }"
if not errorlevel 1 (
    echo [task] port 9006 already listening, skip
    exit /b 0
)

echo ==== %date% %time% service start ==== > logs\service_task.out
"C:\Program Files\Python313\python.exe" -m app.main --all >> logs\service_task.out 2>&1
exit /b %errorlevel%
