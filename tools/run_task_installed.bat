@echo off
rem Task entry: run the repo CLI against the repo data dir (D:\code\gzhzdfw).
rem 2026-11-30: scheduled jobs used to set GZH_HOME=%APPDATA%\gzhzdfw-desktop,
rem which split data from the local service (python -m server.main, repo db).
rem Renewal now lives here, so jobs must share one HOME with the service.
rem The desktop app (desktop/main.js) still defaults to its userData dir unless
rem GZH_HOME is provided.
setlocal
set "PYTHONUTF8=1"
cd /d "D:\code\gzhzdfw"
"C:\Python314\python.exe" "D:\code\gzhzdfw\main.py" %*
