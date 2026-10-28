@echo off
chcp 936 >nul
setlocal
cd /d "%~dp0"
title gzhzdfw · 公众号二创工作台

rem ============================================================
rem  一键启动: 缺前端依赖就装, 缺构建产物就构建, 然后起后端并开浏览器
rem  强制重建前端产物: 启动网站.bat rebuild
rem ============================================================

set "PORT=8787"
set "FORCE="
if /i "%~1"=="rebuild" set "FORCE=1"

rem ---- 端口优先从 .env 读(读不到就用默认) ----
if exist ".env" for /f "usebackq tokens=1,2 delims==" %%a in (`findstr /b /i "API_PORT=" ".env" 2^>nul`) do set "PORT=%%b"
if "%PORT%"=="" set "PORT=8787"

echo.
echo   gzhzdfw · 公众号二创工作台
echo   ---------------------------------------------

rem ---- 端口已被占用: 说明服务已经在跑, 直接开页面 ----
netstat -ano | findstr /c:"LISTENING" | findstr /c:":%PORT% " >nul 2>&1
if not errorlevel 1 (
  echo   端口 %PORT% 已有服务在运行, 直接打开页面
  start "" "http://127.0.0.1:%PORT%"
  echo.
  echo   如需重启, 先关掉那个黑窗口再双击本脚本。
  rem 用 ping 代替 timeout: Windows 的 timeout.exe 在输出被重定向时会直接报错退出,
  rem 而且有些机器的 PATH 里 Git/MSYS 的 timeout 排在前面, 裸写 timeout 会调到 Unix 版
  "%SystemRoot%\System32\ping.exe" -n 4 127.0.0.1 >nul 2>&1
  exit /b 0
)

rem ---- 找 Python: 优先能 import fastapi 的那个 ----
set "PY="
call :try_py "%USERPROFILE%\.workbuddy\binaries\python\envs\default\Scripts\python.exe"
call :try_py "C:\Python314\python.exe"
call :try_py "python"
if not defined PY goto :no_python

rem ---- 找 npm ----
where npm >nul 2>&1
if errorlevel 1 goto :no_node

rem ---- 前端依赖 ----
rem 注意: 上面这段不能写成 if (...) 块 —— 块内 %errorlevel% 在解析时就展开了,
rem 会拿到 npm 执行之前的值, 装失败也照样往下跑。
if exist "frontend\node_modules" goto :deps_ok
echo   [1/3] 安装前端依赖 ^(第一次要几分钟^)...
pushd frontend
call npm install --no-fund --no-audit
set "EC=%errorlevel%"
popd
if not "%EC%"=="0" goto :npm_fail
goto :deps_done

:deps_ok
echo   [1/3] 前端依赖已就绪

:deps_done

rem ---- 前端构建 ----
if defined FORCE goto :do_build
if not exist "web\dist\index.html" goto :do_build
echo   [2/3] 前端产物已存在 ^(要重建请带 rebuild 参数^)
goto :start_server

:do_build
echo   [2/3] 构建前端...
pushd frontend
call npm run build
set "EC=%errorlevel%"
popd
if not "%EC%"=="0" goto :npm_fail

:start_server
echo   [3/3] 启动后端 ...
echo.
echo   页面地址: http://127.0.0.1:%PORT%
echo   接口文档: http://127.0.0.1:%PORT%/api/docs
echo   关闭本窗口即停止服务。
echo.

rem 等服务真正监听后再开浏览器(最多等 30 秒, 避免开太早白屏)
start "" /b powershell -NoProfile -WindowStyle Hidden -Command "$u='http://127.0.0.1:%PORT%';for($i=0;$i -lt 60;$i++){try{$c=New-Object Net.Sockets.TcpClient('127.0.0.1',%PORT%);$c.Close();break}catch{Start-Sleep -m 500}};Start-Process $u"

"%PY%" -m server.main
echo.
echo   服务已退出。
pause
exit /b 0

rem ============================================================

:try_py
if defined PY goto :eof
if not exist "%~1" if not "%~1"=="python" goto :eof
"%~1" -c "import fastapi, uvicorn, requests, bs4, jinja2" >nul 2>&1
if not errorlevel 1 set "PY=%~1"
goto :eof

:no_python
echo.
echo   [X] 没找到可用的 Python 环境(需要 fastapi / uvicorn / requests / bs4 / jinja2)
echo       装一下: pip install -r requirements.txt
echo.
pause
exit /b 1

:no_node
echo.
echo   [X] 没找到 npm(Node.js)。前端需要 Node 18+ 才能构建。
echo       装好 Node 后重新双击本脚本; 已经构建过 web\dist 的话也可以直接跑:
echo         python -m server.main
echo.
pause
exit /b 1

:npm_fail
echo.
echo   [X] 前端构建/安装失败, 上面有 npm 的原始报错。
echo       常见原因: 网络拉不到 npm 包 ^(换镜像: npm config set registry https://registry.npmmirror.com^)
echo.
pause
exit /b 1
