# 注册/卸载「云端数据快照每日同步」Windows 计划任务。
#
# 用法（在本机仓库根目录执行）：
#   powershell -ExecutionPolicy Bypass -File tools\sync_cloud_task.ps1
#   powershell -ExecutionPolicy Bypass -File tools\sync_cloud_task.ps1 -At 04:30
#   powershell -ExecutionPolicy Bypass -File tools\sync_cloud_task.ps1 -Remove
#
# 为什么需要：云端 /data/candidates 在快照超过 48h 时返回 503，安装版默认
# CLOUD_CANDIDATES=1 会因此停止出稿。手工同步靠记忆，漏一天就全停。
param(
  [string]$SshHost = "root@103.117.136.167",
  [string]$KeyPath = "$HOME\.ssh\gzhzdfw_ed25519",
  [string]$At = "04:30",
  [string]$TaskName = "gzhzdfw-cloud-sync",
  [switch]$Remove
)

$ErrorActionPreference = "Stop"

if ($Remove) {
  Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction Stop
  Write-Host "已删除计划任务: $TaskName"
  exit 0
}

$root = Split-Path -Parent $PSScriptRoot
$script = Join-Path $root "tools\sync_cloud_data.py"
$logDir = Join-Path $root "logs"
$log = Join-Path $logDir "cloud_sync.log"
if (-not (Test-Path $script)) { throw "找不到同步脚本: $script" }
if (-not (Test-Path $KeyPath)) { throw "找不到 SSH 私钥: $KeyPath" }
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

$python = (Get-Command python -ErrorAction Stop).Source
# 计划任务本身不保存控制台输出，包一层 powershell 把 stdout/stderr 追加到日志。
# -u 让 python 不做块缓冲：任务被强杀时也能看到执行到哪一步。
$inner = "& '$python' -u '$script' --upload --host $SshHost --key '$KeyPath' *>> '$log'"
$action = New-ScheduledTaskAction -Execute "powershell.exe" `
  -Argument "-NoProfile -ExecutionPolicy Bypass -Command `"$inner`"" `
  -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Daily -At $At
# ExecutionTimeLimit 原来写死 30 分钟：redian 快照从 108MB 涨到 155MB 后，
# 直传要 21 分钟，余量已经不够；一旦超时任务被杀且日志全丢，变成静默失败。
# 现在上传走 gzip（约 64MB），耗时降到几分钟；上限放宽到 2 小时兜底。
# DisallowStartIfOnBatteries 默认 true：笔记本拔电就跳过当天同步，
# 同样会造成 48h 过期停稿，这里显式关掉。
$settings = New-ScheduledTaskSettingsSet `
  -StartWhenAvailable `
  -DontStopIfGoingOnBatteries `
  -AllowStartIfOnBatteries `
  -ExecutionTimeLimit (New-TimeSpan -Hours 2)

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
  -Settings $settings -Force `
  -Description "每日同步 redian/memory 快照到 license-server（48h 过期会停止出稿）" | Out-Null

Write-Host "已注册计划任务: $TaskName（每天 $At，日志 $log）"
