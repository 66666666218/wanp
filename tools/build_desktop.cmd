@echo off
rem ============================================================
rem  重新打包「矩阵控制台」主程序 exe(原生窗口版,不开浏览器)
rem
rem  ★ 一般用 tools\build_installer.cmd(它会先打主程序再打安装包)。
rem    本文件只打**主程序**,适合"只想换桌面上那个 exe"的时候。
rem
rem  注意:app/ 的改动**不用重打**(薄启动器,业务在 venv 里跑),
rem        只有改 launcher 本身或换打包参数才需要。
rem ============================================================
chcp 65001 >nul
cd /d D:\code\zidongfatieyanghao
if errorlevel 1 (
    echo [错误] 进不了 D:\code\zidongfatieyanghao
    pause
    exit /b 1
)

echo [1/4] 清理上次打包产物...
if exist build_pyi rmdir /s /q build_pyi
if exist dist rmdir /s /q dist

echo [2/4] 找 pywebview 的 lib 目录...
rem ★ 必须**显式**打进去:PyInstaller 的 hook 有时收不到这一层
rem   (pywebview 按 webview\lib\runtimes\<arch>\native 找 WebView2Loader.dll),
rem   漏了就是 "Cannot find win-arm64",窗口开不出来。
set WVLIB=
for /f "delims=" %%i in ('C:\Python314\python.exe -c "import webview,os;print(os.path.join(os.path.dirname(webview.__file__),'lib'))"') do set WVLIB=%%i
if not exist "%WVLIB%" (
    echo [错误] 找不到 pywebview 的 lib 目录^("%WVLIB%"^)
    pause
    exit /b 1
)
echo       %WVLIB%

echo [3/4] 打包中(约 1-2 分钟)...
C:\Python314\python.exe -m PyInstaller --onefile --windowed --noconfirm ^
    --name "矩阵控制台" ^
    --distpath dist --workpath build_pyi --specpath build_pyi ^
    --collect-all webview --collect-all pythonnet ^
    --collect-all clr_loader --collect-all proxy_tools ^
    --hidden-import webview.platforms.edgechromium ^
    --add-data "%WVLIB%;webview/lib" ^
    tools\desktop_launcher.py
if errorlevel 1 (
    echo [错误] 打包失败,看上面的输出
    pause
    exit /b 1
)

echo [4/4] 拷到桌面...
rem ★ 桌面路径不能用 %USERPROFILE%\Desktop —— 本机桌面被重定向到 D:\Desktop
set DESKTOP=
for /f "delims=" %%i in ('powershell -NoProfile -Command "[Environment]::GetFolderPath('Desktop')"') do set DESKTOP=%%i
if "%DESKTOP%"=="" set DESKTOP=D:\Desktop
copy /y "dist\矩阵控制台.exe" "%DESKTOP%\矩阵控制台.exe" >nul
if errorlevel 1 (
    echo [错误] 拷贝到桌面失败(目标:%DESKTOP%)
    pause
    exit /b 1
)
echo [完成] 桌面上的「矩阵控制台.exe」已更新(%DESKTOP%)
pause
