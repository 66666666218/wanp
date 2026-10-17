# 注册/更新「每日运营」计划任务。
#
#   powershell -ExecutionPolicy Bypass -File tools\install-daily-task.ps1
#   powershell -ExecutionPolicy Bypass -File tools\install-daily-task.ps1 -Rounds 4
#   powershell -ExecutionPolicy Bypass -File tools\install-daily-task.ps1 -Time 09:00,21:00
#   powershell -ExecutionPolicy Bypass -File tools\install-daily-task.ps1 -Uninstall
#
# 跑什么（2026-10-17 改，A 方案）：
#   默认跑**安装好的运营台**（`QQ频道运营台.exe --daily`），数据根 = 安装目录 ——
#   界面和自动发帖共用一套 `data/`。以前跑的是仓库里的 `tools\daily.bat`，
#   而界面在安装目录 ⇒ 同一台机器长出了两套数据，窗口里的记录永远停在"装软件
#   那一刻"。`-Dev` 可以退回 daily.bat（开发仓库那份时用），两者别同时用。
#
# ⚠️ 本文件必须存成 **UTF-8 with BOM**。PowerShell 5.1 没有 BOM 时按 ANSI 读，
#    中文会变乱码 —— 而乱码出现在 `throw` 的提示里，看的人只会一头雾水。
#
# ⚠️ **不存密码**：任务以当前用户身份、只在登录时运行。
#    存密码意味着凭据落进任务计划，"能跑"换来的是"多一处凭据"，
#    对一台个人机器不划算。
#
# ⚠️ 一天跑几轮 = 同一个频道每天被投几次。加轮次**之前**先确认两件事：
#    1. `PUBLISH_DAILY_LIMIT` 是真·每日上限（跨进程查库，2026-10-13 已修）
#    2. `DAILY_JOIN_LIMIT` 也是真·每日（同上）
#    否则加轮次会把这些数字静默放大同样的倍数。

param(
    [string[]]$Time = @(),
    [int]$Rounds = 0,
    [string]$Window = "09:00-23:00",
    [string]$TaskName = "qqqindao-daily",
    [string]$Exe = "",
    [switch]$Dev,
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

# `QQ频道运营台.exe` 在哪儿？安装器写的卸载注册项里有 InstallLocation，
# 这是**最权威**的一处（和"卸载"读的是同一个键）。读不到再退回默认安装位置。
function Find-AppExe {
    $keys = @(
        "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\QQChannelConsole"
    )
    foreach ($k in $keys) {
        if (Test-Path $k) {
            $loc = (Get-ItemProperty $k).InstallLocation
            if ($loc) {
                $p = Join-Path $loc "QQ频道运营台.exe"
                if (Test-Path $p) { return $p }
            }
        }
    }
    $p = Join-Path $env:LOCALAPPDATA "QQ频道运营台\QQ频道运营台.exe"
    if (Test-Path $p) { return $p }
    return ""
}

$devMode = $Dev.IsPresent
if ($Exe -ne "") { $devMode = $false }

if ($devMode) {
    if (-not (Test-Path $bat)) {
        throw "找不到 $bat —— -Dev 需要它作为执行入口"
    }
    $entry = $bat
    $arg = ""
    $workDir = $root
    $logDir = Join-Path $root "data\daily"
} else {
    $appExe = $Exe
    if ($appExe -eq "") { $appExe = Find-AppExe }
    if ($appExe -eq "") {
        throw "找不到 QQ频道运营台.exe。先装一次软件（安装包在桌面），或者用 -Exe <exe路径> 指定；开发时可以用 -Dev 跑仓库的 daily.bat。"
    }
    if (-not (Test-Path $appExe)) { throw "指定的 exe 不存在：$appExe" }
    $appExe = (Resolve-Path $appExe).Path
    $appDir = Split-Path -Parent $appExe
    $entry = $appExe
    $arg = "--daily"
    # 工作目录也跟着 exe 走：`--daily` 自己会 chdir，这里给对是为了
    # "任务计划程序里显示的那一行"和实际跑的是同一个地方。
    $workDir = $appDir
    $logDir = Join-Path $appDir "data\daily"
}

# `-Rounds N` 在 `-Window` 给的时段里**均匀**铺 N 个触发点。
# 为什么不是整点固定几个：轮次是要逐步加上去的，"均匀铺开"比
# "记住 09/13/15/21 这几个时间点" 更容易维护，也不会在扩轮次时挤成一堆。
function Get-RoundTimes {
    param([int]$N, [string]$Window)
    $parts = $Window.Split("-")
    $start = [datetime]::ParseExact($parts[0].Trim(), "HH:mm", $null)
    $end   = [datetime]::ParseExact($parts[1].Trim(), "HH:mm", $null)
    if ($N -le 1) { return @($start.ToString("HH:mm")) }
    $step = ($end - $start).TotalMinutes / ($N - 1)
    return @(0..($N - 1) | ForEach-Object {
        $start.AddMinutes($_ * $step).ToString("HH:mm")
    })
}

if ($Rounds -gt 0) {
    $Time = Get-RoundTimes -N $Rounds -Window $Window
} elseif (-not $Time -or $Time.Count -eq 0) {
    $Time = @("09:00", "21:00")     # 默认两轮
}

$action = New-ScheduledTaskAction -Execute $entry -Argument $arg -WorkingDirectory $workDir
$triggers = @($Time | ForEach-Object { New-ScheduledTaskTrigger -Daily -At $_ })

# ⚠️ `-DontStopOnIdleEnd` 是**必须**的（2026-10-12 实测踩过）。
#    `New-ScheduledTaskSettingsSet` 的**默认值**是 StopOnIdleEnd=$true +
#    IdleDuration=PT10M —— 意思是"电脑恢复非空闲时停止任务"。
#    结果：21:00 开始跑，21:26 用户回来动了一下电脑，Windows 就把任务杀了
#    （LastTaskResult = 3221225786 = 0xC000013A = 控制台进程被终止），
#    而且**死在投放阶段中间**，池子已消耗、日报还没写。
# ⚠️ `-WakeToRun` 也必须显式给（2026-10-17 发现丢过一次）：
#    00:00 / 03:00 / 06:00 这三轮是**夜里**跑的，电脑一睡就整夜不动。
#    早先这个开关是手工设上去的，脚本里没有 —— 于是任何一次"改轮次"的重注册
#    都会把它静默清掉，而且**不会报错**，只是夜里那几轮再也不跑。
#    设置项一律写在脚本里，别靠"上次手动调过"。
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -DontStopOnIdleEnd `
    -StartWhenAvailable `
    -WakeToRun `
    -ExecutionTimeLimit (New-TimeSpan -Hours 2)

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $triggers `
    -Settings $settings -Force `
    -Description "QQ频道网盘资源：每日纳新→采集→解析→投放→巡检（qqqindao）" | Out-Null

Write-Host "已注册计划任务：$TaskName"
Write-Host "  执行    : $entry $arg"
Write-Host "  工作目录: $workDir"
Write-Host ("  每天 {0} 轮: {1}" -f $Time.Count, ($Time -join " / "))
Write-Host ""
Write-Host "查看：schtasks /query /tn $TaskName /v /fo LIST"
Write-Host "立即跑一次：schtasks /run /tn $TaskName"
Write-Host "日志：$(Join-Path $logDir 'run.log')"
