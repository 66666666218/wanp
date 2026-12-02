@echo off
REM ============================================================
REM  One-click: scan QR -^> export token -^> register into pool
REM
REM  Usage:
REM      tools\add_qq.bat ^<label^> ^<token-name^>
REM  Example ^(label is any display name you like, e.g. your own naming^):
REM      tools\add_qq.bat account2 token2
REM      tools\add_qq.bat account3 token3
REM
REM  NOTE: This file is pure ASCII **on purpose**. Chinese labels
REM  arrive as command-line arguments (UTF-16, lossless) so this
REM  batch file can never be mangled by codepage issues.
REM ============================================================
setlocal
cd /d "%~dp0.."

if "%~1"=="" goto :usage
if "%~2"=="" goto :usage

set "LABEL=%~1"
set "TOKENNAME=%~2"
set "PY=C:\Python314\python.exe"
set "CLI=D:\nodejs\node_global\tencent-channel-cli.cmd"
set "TOKENFILE=%USERPROFILE%\.qqdrive\%TOKENNAME%"

echo.
echo [1/3] Login as "%LABEL%" - a QR code window will pop up, scan it with THAT account.
echo       ^(Credential Manager holds only ONE qq-cli:token entry, so do accounts one by one^)
echo.
call "%CLI%" login --json
if errorlevel 1 (
    echo.
    echo [FAILED] CLI login exited nonzero - nothing was exported.
    exit /b 1
)

echo.
echo [2/3] Exporting token to: %TOKENFILE%
"%PY%" "tools\export_token.py" --out "%TOKENFILE%"
if errorlevel 1 (
    echo.
    echo [FAILED] Token export failed - the token file was not written.
    exit /b 1
)

echo.
echo [3/3] Registering "%LABEL%" into the rotation pool ...
"%PY%" "tools\add_qq_account.py" "%LABEL%" "%TOKENNAME%"
if errorlevel 1 (
    echo.
    echo [FAILED] Registration failed. Token IS exported - just re-run step 3:
    echo          "%PY%" tools\add_qq_account.py "%LABEL%" "%TOKENNAME%"
    exit /b 1
)

echo.
echo [DONE] "%LABEL%" registered. The next daily round picks it up automatically -
echo        no restart, no config edit needed. Check with:
echo          "%PY%" -m qqdrive qq-accounts
exit /b 0

:usage
echo Usage: tools\add_qq.bat ^<label^> ^<token-name^>
echo   e.g. tools\add_qq.bat account2 token2
echo        tools\add_qq.bat account3 token3
exit /b 1
