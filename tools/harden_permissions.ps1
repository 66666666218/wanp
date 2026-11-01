param(
  [string[]]$Paths = @()
)
# 收紧敏感文件权限：只保留当前用户、SYSTEM、Administrators。
# 用法（在项目根目录，用**将来运行服务的那个账号**执行）：
#   powershell -ExecutionPolicy Bypass -File tools\harden_permissions.ps1
#   powershell -ExecutionPolicy Bypass -File tools\harden_permissions.ps1 -Paths .env,license.key

$root = Split-Path -Parent $PSScriptRoot
if (-not $Paths -or $Paths.Count -eq 0) {
  $Paths = @(
    (Join-Path $root ".env"),
    (Join-Path $root "license.key"),
    (Join-Path $root "data")
  )
}
$who = "$env:USERDOMAIN\$env:USERNAME"
foreach ($p in $Paths) {
  if (-not (Test-Path $p)) {
    Write-Host "跳过（不存在）: $p"
    continue
  }
  try {
    if ((Get-Item $p) -is [System.IO.DirectoryInfo]) {
      icacls $p /inheritance:r /grant:r "${who}:(OI)(CI)F" "SYSTEM:(OI)(CI)F" "Administrators:(OI)(CI)F" | Out-Null
    } else {
      icacls $p /inheritance:r /grant:r "${who}:F" "SYSTEM:F" "Administrators:F" | Out-Null
    }
    Write-Host "已收紧: $p"
  } catch {
    Write-Host "失败: $p -> $($_.Exception.Message)"
  }
}
