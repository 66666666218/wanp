<#
  网盘资源矩阵系统 —— 迁移包一键还原
  在新机器上解压迁移包后执行：
    powershell -NoProfile -ExecutionPolicy Bypass -File restore.ps1
  可选参数：
    -ProjectDir D:\code\zidongfatieyanghao   目标目录（默认与原机一致）
    -SkipDeps                                跳过 pip / playwright 安装
    -NoTask                                  不注册 Windows 计划任务
    -Start                                   还原完成后立即启动计划任务

  做的事：校验包完整性 → 检查 9006 未被占用 → 找 Python → 装依赖 →
  备份旧 .env/数据库 → 复制文件 → 改写写死路径 → 注册计划任务 → 跑体检。
#>
param(
    [string]$ProjectDir = "D:\code\zidongfatieyanghao",
    [switch]$SkipDeps,
    [switch]$NoTask,
    [switch]$Start
)
$ErrorActionPreference = "Stop"
$env:PYTHONIOENCODING = "utf-8"
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}

$pkg = Split-Path -Parent $MyInvocation.MyCommand.Path
# 允许从 <项目>\tools\restore.ps1 运行：包根在上一级
if (-not (Test-Path (Join-Path $pkg "app"))) {
    $parent = Split-Path -Parent $pkg
    if (Test-Path (Join-Path $parent "app")) { $pkg = $parent }
}

Write-Host ""
Write-Host "== 网盘资源矩阵系统 · 迁移还原 ==" -ForegroundColor Cyan
Write-Host "包目录  : $pkg"
Write-Host "目标目录: $ProjectDir"

foreach ($need in @("app", ".env", "data\matrix.db")) {
    if (-not (Test-Path (Join-Path $pkg $need))) { throw "迁移包不完整，缺少: $need" }
}

# 0. 目标目录已有旧数据库、且本机 9006 正在跑时，不要覆盖（会写坏运行中的库）
$busy = $false
try { $busy = [bool](Get-NetTCPConnection -LocalPort 9006 -State Listen -ErrorAction SilentlyContinue) } catch {}
$hasOldDb = Test-Path (Join-Path $ProjectDir "data\matrix.db")
if ($busy -and $hasOldDb) {
    throw "本机 9006 已在监听，且目标目录已有 data\matrix.db。请先停止服务再还原。"
}
if ($busy) {
    Write-Host "提示: 本机 9006 在跑，但目标目录没有旧数据库（全新还原），继续。" -ForegroundColor DarkYellow
}

# 1. 找 Python（优先 3.13，其次 3.x）
function Resolve-Python {
    $cands = @(
        @{ Cmd = "py";     Args = @("-3.13") },
        @{ Cmd = "py";     Args = @("-3") },
        @{ Cmd = "python"; Args = @() }
    )
    foreach ($c in $cands) {
        if (-not (Get-Command $c.Cmd -ErrorAction SilentlyContinue)) { continue }
        try {
            $args = @($c.Args) + @("-c", "import sys;print(sys.executable)")
            $exe = (& $c.Cmd @args 2>$null | Select-Object -First 1)
            if ($exe -and (Test-Path $exe)) {
                $ver = (& $exe -c "import sys;print('%d.%d'%sys.version_info[:2])").Trim()
                $major, $minor = $ver.Split(".")
                if ([int]$major -eq 3 -and [int]$minor -ge 10) {
                    return [pscustomobject]@{ Exe = (Resolve-Path $exe).Path; Version = $ver }
                }
            }
        } catch {}
    }
    throw "找不到 Python 3.10+。请先安装 Python 3.13 64 位并加入 PATH。"
}
$py = Resolve-Python
Write-Host "Python  : $($py.Exe) ($($py.Version))" -ForegroundColor DarkGray

# 2. 依赖
if (-not $SkipDeps) {
    Write-Host ""
    Write-Host "[1/5] 安装依赖（首次可能要几分钟）..." -ForegroundColor Yellow
    Push-Location $pkg
    & $py.Exe -m pip install -r requirements.txt
    if ($LASTEXITCODE -ne 0) { Pop-Location; throw "pip install 失败" }
    & $py.Exe -m playwright install chromium
    if ($LASTEXITCODE -ne 0) { Pop-Location; throw "playwright install chromium 失败" }
    Pop-Location
} else {
    Write-Host "[1/5] 跳过依赖安装（-SkipDeps）" -ForegroundColor DarkGray
}

# 3. 备份旧文件并复制
$pkgFull = [IO.Path]::GetFullPath($pkg).TrimEnd("\")
$dstFull = [IO.Path]::GetFullPath($ProjectDir).TrimEnd("\")
$sameDir = ($pkgFull -ieq $dstFull)

New-Item -ItemType Directory -Force -Path $ProjectDir | Out-Null
$stamp = Get-Date -Format "yyyyMMdd_HHmmss"
if (-not $sameDir) {
    Write-Host "[2/5] 复制文件..." -ForegroundColor Yellow
    foreach ($name in @(".env", "data\matrix.db")) {
        $dst = Join-Path $ProjectDir $name
        if (Test-Path $dst) {
            $bak = "$dst.bak_$stamp"
            Copy-Item $dst $bak -Force
            Write-Host "      已备份旧文件: $bak" -ForegroundColor DarkGray
        }
    }
    Get-ChildItem $pkg -Force | Where-Object {
        $_.Name -notin @("restore.ps1", "MIGRATION_INFO.txt", "SHA256SUMS.txt")
    } | ForEach-Object {
        Copy-Item $_.FullName -Destination $ProjectDir -Recurse -Force
    }
} else {
    Write-Host "[2/5] 包目录就是目标目录，跳过复制" -ForegroundColor DarkGray
}

# 4. 改写写死路径 / Python 路径
Write-Host "[3/5] 改写写死路径..." -ForegroundColor Yellow
$oldPath = "D:\code\zidongfatieyanghao"
$oldPy = "%USERPROFILE%\.workbuddy\binaries\python\envs\default\Scripts\python.exe"
$oldPyRaw = ".workbuddy\binaries\python\envs\default\Scripts\python.exe"
$targets = @(
    "tools\start_service.cmd",
    "tools\service_task.cmd",
    "tools\install_task.ps1",
    "tools\desktop_launcher.py",
    "tools\build_desktop.cmd",
    "tools\build_installer.cmd"
)
foreach ($rel in $targets) {
    $f = Join-Path $ProjectDir $rel
    if (-not (Test-Path $f)) { continue }
    $t = [IO.File]::ReadAllText($f, [Text.Encoding]::UTF8)
    $t2 = $t.Replace($oldPath, $ProjectDir)
    if ($rel -like "*.cmd") { $t2 = $t2.Replace($oldPy, $py.Exe) }
    if ($rel -like "*.py") {
        $t2 = $t2.Replace($oldPyRaw, $py.Exe)
        # 把 `Path(os.environ["USERPROFILE"]) / (r"…")` 收成一行绝对路径，
        # 免得新机上虽然能跑、读起来却像还在用旧环境的 venv。
        $t2 = [regex]::Replace($t2,
            'Path\(os\.environ\["USERPROFILE"\]\) / \(\s*r"[^"]+"\)',
            ('Path(r"' + $py.Exe + '")'))
    }
    if ($t2 -ne $t) {
        [IO.File]::WriteAllText($f, $t2, (New-Object System.Text.UTF8Encoding($false)))
        Write-Host "      $rel" -ForegroundColor DarkGray
    }
}

# 5. 计划任务
if (-not $NoTask) {
    Write-Host "[4/5] 注册计划任务..." -ForegroundColor Yellow
    $inst = Join-Path $ProjectDir "tools\install_task.ps1"
    if (-not (Test-Path $inst)) { throw "缺少 $inst" }
    & powershell -NoProfile -ExecutionPolicy Bypass -File $inst
    if ($LASTEXITCODE -ne 0) { throw "计划任务注册失败，请手动运行: $inst" }
} else {
    Write-Host "[4/5] 跳过计划任务（-NoTask）" -ForegroundColor DarkGray
}

# 6. 体检
Write-Host "[5/5] 运行体检..." -ForegroundColor Yellow
Push-Location $ProjectDir
& $py.Exe tools\doctor.py
$doctorCode = $LASTEXITCODE
Pop-Location

Write-Host ""
Write-Host "== 还原完成 ==" -ForegroundColor Green
Write-Host "控制台: http://127.0.0.1:9006/   （口令见 .env 的 WEB_PASSWORD）"
Write-Host "启动  : Start-ScheduledTask -TaskName 'zidongfatieyanghao-daily'"
Write-Host "体检退出码: $doctorCode （0 = 命令跑完；逐项结果看上面）"
if ($Start) {
    Start-ScheduledTask -TaskName "zidongfatieyanghao-daily"
    Write-Host "已启动计划任务。" -ForegroundColor Green
}
