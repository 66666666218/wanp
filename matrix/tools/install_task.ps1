# Register the daily Windows scheduled task for the matrix service.
# Run:  powershell -NoProfile -ExecutionPolicy Bypass -File tools\install_task.ps1
$ErrorActionPreference = "Stop"

$taskName = "zidongfatieyanghao-daily"
$project  = "D:\code\zidongfatieyanghao"
$entry    = Join-Path $project "tools\service_task.cmd"
if (-not (Test-Path $entry)) { throw "missing entry: $entry" }

$action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c `"$entry`"" -WorkingDirectory $project

# Daily 09:00 + at logon: logon covers reboots, daily covers "process died overnight".
$tDaily = New-ScheduledTaskTrigger -Daily -At 09:00
$tLogon = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"

# IgnoreNew = never double-start; unlimited runtime; restart on failure.
$settings = New-ScheduledTaskSettingsSet `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -StartWhenAvailable `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 5) `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries

# Interactive: the browser publishing channel needs the logged-on desktop session.
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" `
    -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $tDaily, $tLogon `
    -Settings $settings -Principal $principal -Force `
    -Description "Netdisk matrix system: start resident service daily 09:00 and at logon (Web 9006 + scheduled jobs)." | Out-Null

$t = Get-ScheduledTask -TaskName $taskName
"{0} state={1}" -f $t.TaskName, $t.State
$t.Triggers | ForEach-Object { "  trigger: {0} at {1}" -f $_.CimClass.CimClassName, $_.StartBoundary }
