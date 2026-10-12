# 注册/更新「每日运营」计划任务。
#
#   powershell -ExecutionPolicy Bypass -File tools\install-daily-task.ps1
#   powershell -ExecutionPolicy Bypass -File tools\install-daily-task.ps1 -Time 09:00,21:00
#   powershell -ExecutionPolicy Bypass -File tools\install-daily-task.ps1 -Uninstall
#
# ⚠️ 本文件必须存成 **UTF-8 with BOM**。PowerShell 5.1 没有 BOM 时按 ANSI 读，
#    中文会变乱码 —— 而乱码出现在 `throw` 的提示里，看的人只会一头雾水。
#
# ⚠️ **不存密码**：任务以当前用户身份、只在登录时运行。
#    存密码意味着凭据落进任务计划，"能跑"换来的是"多一处凭据"，
#    对一台个人机器不划算。
#
# ⚠️ 默认 **两个时间点**（09:00 / 21:00）：需求方口径是"一天分几轮去投递"，
#    一天十几条集中在一次里，比分成两轮更像在刷屏。

param(
    [string[]]$Time = @("09:00", "21:00"),
    [string]$TaskName = "qqqindao-daily",
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$bat = Join-Path $PSScriptRoot "daily.bat"

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "已注销计划任务：$TaskName"
    exit 0
}

if (-not (Test-Path $bat)) {
    throw "找不到 $bat —— 计划任务需要它作为执行入口"
}

$action = New-ScheduledTaskAction -Execute $bat -WorkingDirectory $root
$triggers = @($Time | ForEach-Object { New-ScheduledTaskTrigger -Daily -At $_ })
# ⚠️ `-DontStopOnIdleEnd` 是**必须**的（2026-10-12 实测踩过）。
#    `New-ScheduledTaskSettingsSet` 的**默认值**是 StopOnIdleEnd=$true +
#    IdleDuration=PT10M —— 意思是"电脑恢复非空闲时停止任务"。
#    结果：21:00 开始跑，21:26 用户回来动了一下电脑，Windows 就把任务杀了
#    （LastTaskResult = 3221225786 = 0xC000013A = 控制台进程被终止），
#    而且**死在投放阶段中间**，池子已消耗、日报还没写。
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -DontStopOnIdleEnd `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Hours 2)

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $triggers `
    -Settings $settings -Force `
    -Description "QQ频道网盘资源：每日纳新→采集→解析→投放→巡检（qqqindao）" | Out-Null

Write-Host "已注册计划任务：$TaskName"
Write-Host "  执行    : $bat"
Write-Host "  工作目录: $root"
foreach ($t in $Time) { Write-Host "  触发    : 每天 $t" }
Write-Host ""
Write-Host "查看：schtasks /query /tn $TaskName /v /fo LIST"
Write-Host "立即跑一次：schtasks /run /tn $TaskName"
Write-Host "日志：$root\data\daily\run.log"
