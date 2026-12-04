@echo off
rem ============================================================
rem  ★ 2026-12-03 起【已废弃,勿再用于客户包】
rem    本脚本打的安装包依赖 C:\Python314(本机已不存在)和开发机项目目录
rem    D:\code\zidongfatieyanghao —— 客户机装完双击报「找不到项目目录」。
rem    客户安装包改用 tools\build_pc_installer.py(自包含,整包释放到用户目录)。
rem ============================================================
rem  打「安装包」(一次做完:主程序 + 安装器)
rem
rem  产物:D:\Desktop\矩阵控制台-安装包.exe
rem  双击它 = 装到 %LOCALAPPDATA%\Programs\矩阵控制台 + 桌面快捷方式
rem          + 开始菜单快捷方式 + 设置→应用 里的卸载项(不用管理员权限)
rem
rem  什么时候要重打:
rem    - 改了 tools\desktop_launcher.py(窗口/自愈/参数)
rem    - 改了 tools\installer.py(安装/卸载逻辑)
rem    - 改了打包参数
rem  **不用重打**:只改 app\ 里的业务代码 —— 启动器是薄壳,业务在 venv 里跑
rem
rem  注意:装出来的程序仍然依赖 D:\code\zidongfatieyanghao 这个项目目录
rem        (和 venv 里的 python)。项目目录挪了 = 要重新打包。
rem
rem  为什么用系统 Python(C:\Python314):项目 venv 是 managed Python,
rem  没带 tcl/tk,import 不了 tkinter(安装器的界面 + 启动器的兜底都要它)。
rem  路径全 ASCII,不写死中文用户名(bat 用 cp936 读文件,中文会乱码)。
rem ============================================================
chcp 65001 >nul
cd /d D:\code\zidongfatieyanghao
if errorlevel 1 (
    echo [错误] 进不了 D:\code\zidongfatieyanghao
    pause
    exit /b 1
)

echo [1/5] 清理上次产物...
if exist build_pyi rmdir /s /q build_pyi
if exist build_ins rmdir /s /q build_ins
if exist dist rmdir /s /q dist

echo [2/5] 找 pywebview 的 lib 目录...
rem ★ 必须**显式**把这一层打进去:PyInstaller 自带的 hook 有时收不到
rem   (pywebview 运行时按 webview\lib\runtimes\<arch>\native 找
rem   WebView2Loader.dll),漏了就是 "Cannot find win-arm64",窗口开不出来。
set WVLIB=
for /f "delims=" %%i in ('C:\Python314\python.exe -c "import webview,os;print(os.path.join(os.path.dirname(webview.__file__),'lib'))"') do set WVLIB=%%i
if not exist "%WVLIB%" (
    echo [错误] 找不到 pywebview 的 lib 目录^("%WVLIB%"^)
    pause
    exit /b 1
)
echo       %WVLIB%

echo [3/5] 打主程序(约 1-2 分钟)...
C:\Python314\python.exe -m PyInstaller --onefile --windowed --noconfirm ^
    --name "矩阵控制台" ^
    --distpath dist --workpath build_pyi --specpath build_pyi ^
    --collect-all webview --collect-all pythonnet ^
    --collect-all clr_loader --collect-all proxy_tools ^
    --hidden-import webview.platforms.edgechromium ^
    --add-data "%WVLIB%;webview/lib" ^
    tools\desktop_launcher.py
if errorlevel 1 (
    echo [错误] 主程序打包失败
    pause
    exit /b 1
)

echo [4/5] 打安装包(把主程序当 payload 装进去)...
rem  ★ 安装器也是 --windowed 的 onefile:双击就一个窗口,不弹黑框
rem  ★ --add-data 的路径必须写**绝对路径**:相对路径是按 --specpath 解析的
rem    (会变成 build_ins\dist\... 找不到)
C:\Python314\python.exe -m PyInstaller --onefile --windowed --noconfirm ^
    --name "矩阵控制台-安装包" ^
    --distpath dist --workpath build_ins --specpath build_ins ^
    --add-data "D:\code\zidongfatieyanghao\dist\矩阵控制台.exe;payload" ^
    tools\installer.py
if errorlevel 1 (
    echo [错误] 安装包打包失败
    pause
    exit /b 1
)

echo [5/5] 拷到桌面...
rem ★ 桌面路径不能用 %USERPROFILE%\Desktop —— 本机桌面被重定向到 D:\Desktop
rem   (注册表 User Shell Folders),%USERPROFILE%\Desktop 是没人看的旧目录。
set DESKTOP=
for /f "delims=" %%i in ('powershell -NoProfile -Command "[Environment]::GetFolderPath('Desktop')"') do set DESKTOP=%%i
if "%DESKTOP%"=="" set DESKTOP=D:\Desktop
copy /y "dist\矩阵控制台-安装包.exe" "%DESKTOP%\矩阵控制台-安装包.exe" >nul
if errorlevel 1 (
    echo [错误] 拷贝到桌面失败(目标:%DESKTOP%)
    pause
    exit /b 1
)
echo.
echo [完成] 桌面上的「矩阵控制台-安装包.exe」已更新(%DESKTOP%)
echo        双击安装 → 装完桌面上有「矩阵控制台」快捷方式,双击即用。
pause
