@echo off
REM ============================================================
REM  DEV ONLY: this bat uses the repo copy of data\ (debug / dev).  Prod runs
REM  the INSTALLED app exe with --daily (name is Chinese, not spelled here).
REM
REM  THREE RULES FOR THIS FILE - it has broken twice already:
REM    1. ASCII only. cmd.exe parses .bat in the OEM codepage, not
REM       UTF-8, so any Chinese byte breaks the parser mid-line.
REM    2. CRLF line endings. LF-only makes cmd mis-split comments.
REM    3. No stray closing paren inside a REM line - cmd reads it as
REM       the end of a block and starts running prose as commands.
REM  Reasoning for each step lives in the project docs, not here.
REM
REM  Why cd first: the CLI reads .env relative to CWD and the DB path
REM  is relative too. Without it we silently create an empty DB
REM  somewhere else.
REM
REM  Why UTF-8: under GBK, Chinese and emoji raise UnicodeEncodeError,
REM  and the log then only says "a stage failed" with no hint that the
REM  real cause was encoding.
REM ============================================================
setlocal
cd /d "%~dp0.."
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1

if not exist data\daily mkdir data\daily

REM The local sign service only accelerates kouling resolution. Without it
REM the run falls back to plain direct links, which is a supported mode -
REM not a failure. We only note its absence, never auto-start it.
powershell -NoProfile -Command "if (-not (Test-NetConnection -ComputerName 127.0.0.1 -Port 29341 -InformationLevel Quiet -WarningAction SilentlyContinue)) { Write-Output 'WARN sign service 127.0.0.1:29341 not listening - kouling links will be skipped, direct links only' }" >> data\daily\run.log 2>&1

REM Timestamp from PowerShell, not %DATE%: cmd emits %DATE% in the OEM
REM codepage, which leaves mojibake bytes inside a UTF-8 log.
echo. >> data\daily\run.log
powershell -NoProfile -Command "Write-Output ('===== run at ' + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + ' =====')" >> data\daily\run.log 2>&1

REM Arguments are passed through for manual debugging:
REM     tools\daily.bat --dry-run
REM     tools\daily.bat --stages sync,retire
REM Called with no arguments by the scheduler, this runs every stage.
REM -u = unbuffered. Without it python block-buffers stdout when it is
REM redirected to a file, so run.log stays empty until the process exits -
REM you cannot watch a 15-minute run make progress.
python -u -m qqdrive.cli daily %* >> data\daily\run.log 2>&1
echo exit=%ERRORLEVEL% >> data\daily\run.log
endlocal
