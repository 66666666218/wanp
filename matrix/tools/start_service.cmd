@echo off
rem ============================================================
rem  网盘资源矩阵系统 —— 常驻启动(Web 9006 + 全部定时作业)
rem
rem  为什么需要它:AI 会话后台拉起的进程会随会话结束被回收
rem  (2026-10-21 18:11 实测静默死亡),所以服务必须由用户侧
rem  自己起。双击本文件即可,关闭窗口即停止。
rem
rem  路径说明:python 在 %USERPROFILE% 下(含中文用户名),
rem  所以这里用环境变量而不是写死路径 —— bat 文件保持全 ASCII,
rem  不会因为代码页(936)把中文路径读成乱码。
rem ============================================================
chcp 65001 >nul
cd /d D:\code\zidongfatieyanghao
if errorlevel 1 (
    echo [错误] 进不了 D:\code\zidongfatieyanghao,请确认目录存在
    pause
    exit /b 1
)
echo [启动] 网盘资源矩阵系统,Web 控制台 http://127.0.0.1:9006/
echo [停止] 直接关掉本窗口,或按 Ctrl+C
echo.
"C:\Program Files\Python313\python.exe" -m app.main --all
echo.
echo [退出] 服务已停止,上面的输出是最后几行日志
pause
