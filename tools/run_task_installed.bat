@echo off
rem Task entry: run repo CLI against the installed app data dir,
rem so scheduled jobs and the desktop app share one database.
rem Desktop app sets GZH_HOME=%APPDATA%\gzhzdfw-desktop (see desktop/main.js).
setlocal
set "GZH_HOME=%APPDATA%\gzhzdfw-desktop"
set "PYTHONUTF8=1"
cd /d "D:\code\gzhzdfw"
"C:\Python314\python.exe" "D:\code\gzhzdfw\main.py" %*
