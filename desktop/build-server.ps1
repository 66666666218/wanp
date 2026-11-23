# 构建 Windows 安装包：前端 → PyInstaller 后端 → Electron NSIS
param([switch]$SkipInstaller, [switch]$Sign)
# 用法（PowerShell，管理员非必需）：
#   cd D:\code\gzhzdfw\desktop
#   powershell -ExecutionPolicy Bypass -File .\build-server.ps1
$ErrorActionPreference = "Stop"

$root = Split-Path $PSScriptRoot -Parent
Set-Location $root

Write-Host "[1/6] 构建前端 (web/dist)..."
npm --prefix frontend run build

Write-Host "[2/6] Cython 编译核心模块 (build/cython-src)..."
$stage = Join-Path $root "build\cython-src"
python (Join-Path $root "tools\cython_build.py") --out $stage
if ($LASTEXITCODE -ne 0) { throw "Cython 编译失败" }
# 编译后先验证：.pyd 必须能独立导入，避免把坏包打进去
Push-Location $stage
python -c "import pipeline.decider, pipeline.filters, pipeline.compliance, pipeline.heat, prompts.rewrite, core.cloud_license, pipeline.rewriter; print('cython imports ok')"
$importOk = $LASTEXITCODE
Pop-Location
if ($importOk -ne 0) { throw "Cython 模块导入校验失败" }

Write-Host "[3/6] PyInstaller 打包后端（从 staging 树，不含已编译 .py）..."
$out = Join-Path $PSScriptRoot "dist-server"
if (Test-Path $out) { Remove-Item -Recurse -Force $out }
New-Item -ItemType Directory -Force $out | Out-Null
$work = Join-Path $PSScriptRoot "build\work"
$spec = Join-Path $PSScriptRoot "build"
# ★ 必须在 staging 目录里执行：否则 PyInstaller 会把仓库里的同名 .py 一起收进包，
#   客户端的 .pyd 就形同虚设。
Push-Location $stage
python -m PyInstaller --noconfirm --clean --onefile --name gzhzdfw-server `
  --distpath $out --workpath $work --specpath $spec `
  --paths . `
  --hidden-import pipeline.decider `
  --hidden-import pipeline.filters `
  --hidden-import pipeline.compliance `
  --hidden-import pipeline.heat `
  --hidden-import pipeline.rewriter `
  --hidden-import pipeline.memory `
  --hidden-import prompts.rewrite `
  --hidden-import core.cloud_license `
  --hidden-import sources.demand `
  --add-data "$stage\web\dist;web/dist" `
  --collect-all uvicorn `
  --collect-all playwright `
  --collect-submodules cryptography `
  server/main.py
$pyiOk = $LASTEXITCODE
Pop-Location
if ($pyiOk -ne 0) { throw "PyInstaller 打包失败" }

Write-Host "[4/6] 生成后端完整性清单..."
$exePath = Join-Path $out "gzhzdfw-server.exe"
$sha = (Get-FileHash $exePath -Algorithm SHA256).Hash.ToLower()
$ver = python -c "import json,sys;print(json.load(open(sys.argv[1],encoding='utf-8'))['version'])" (Join-Path $root "desktop\package.json")
if ($LASTEXITCODE -ne 0 -or -not $ver) { throw "读取 desktop/package.json 版本号失败" }
# ★ 三处版本号必须同步: desktop/package.json(安装包) / core/version.py(/api/health 与
#   云端上报) / frontend/package.json(前端显示)。2.1.8 与 2.2.0 都栽过: 只改
#   desktop/package.json, 打出来的 exe 仍上报旧版本, 界面显示与实际包版本对不上。
$verPy = python -c "import sys;sys.path.insert(0,sys.argv[1]);from core.version import VERSION;print(VERSION)" $root
$verFe = python -c "import json,sys;print(json.load(open(sys.argv[1],encoding='utf-8'))['version'])" (Join-Path $root "frontend\package.json")
if ($ver.Trim() -ne $verPy.Trim() -or $ver.Trim() -ne $verFe.Trim()) {
  throw "版本号不一致: desktop/package.json=$($ver.Trim()) core/version.py=$($verPy.Trim()) frontend/package.json=$($verFe.Trim()) —— 三处必须相同"
}
Write-Host "  版本号三处一致: $($ver.Trim())"
$json = @{ server_sha256 = $sha; version = $ver.Trim(); built_at = (Get-Date).ToString("s") } |
  ConvertTo-Json
$integrityPath = Join-Path $PSScriptRoot "build\integrity.json"
[System.IO.File]::WriteAllText($integrityPath, $json,
  (New-Object System.Text.UTF8Encoding($false)))
if (!(Test-Path $integrityPath)) { throw "integrity.json 生成失败" }
Write-Host "  server_sha256=$sha"


if (!(Test-Path (Join-Path $out "gzhzdfw-server.exe"))) {
  throw "PyInstaller 没有产出 gzhzdfw-server.exe"
}

Write-Host "[5/6] 复制 Playwright 浏览器(仅当前版本需要的)..."
$dest = Join-Path $out "ms-playwright"
if (Test-Path $dest) { Remove-Item -Recurse -Force $dest }
New-Item -ItemType Directory -Force $dest | Out-Null
$pw = Join-Path $env:LOCALAPPDATA "ms-playwright"
if (Test-Path $pw) {
  # 只复制 playwright 当前版本 browsers.json 里声明的目录，避免把历史版本全打进安装包
  $py = @'
import json, pathlib, playwright
p = pathlib.Path(playwright.__file__).parent / "driver" / "package" / "browsers.json"
for b in json.loads(p.read_text(encoding="utf-8"))["browsers"]:
    if b["name"] in ("chromium", "chromium-headless-shell", "ffmpeg"):
        # ★ 安装目录用下划线(chromium_headless_shell-1228)，
        #   browsers.json 里的名字用连字符(chromium-headless-shell)。
        #   以前直接拼连字符，导致 headless shell 永远复制不到，
        #   安装版扫码/浏览器兜底会报 Executable doesn't exist。
        folder = b["name"].replace("-", "_")
        print(f'{folder}-{b["revision"]}')
'@
  $dirs = $py | python -
  foreach ($d in $dirs) {
    $src = Join-Path $pw $d
    if (Test-Path $src) {
      Copy-Item $src (Join-Path $dest $d) -Recurse -Force
      Write-Host "  + $d"
    } else {
      Write-Warning "缺少浏览器目录 $src"
    }
  }
} else {
  Write-Warning "未找到 $pw；请先运行: python -m playwright install chromium"
  Write-Warning "否则安装包里的扫码登录/续期会因缺少 Chromium 失败。"
}

# 没有 Chromium 的安装包能装上但扫码/续期必坏；构建直接失败，别把半成品发出去。
$chromium = Get-ChildItem $dest -Directory -Filter "chromium-*" -ErrorAction SilentlyContinue
if (-not $chromium) {
  throw "ms-playwright 里没有 Chromium，安装包不完整。请先运行: python -m playwright install chromium"
}

if ($SkipInstaller) {
  Write-Host "跳过 electron-builder（只构建前端+后端）"
  exit 0
}

Write-Host "[6/6] electron-builder 生成安装包..."
Set-Location $PSScriptRoot
if (!(Test-Path (Join-Path $PSScriptRoot "node_modules"))) {
  npm install
}
# 有代码签名证书时加 -Sign：设置 CSC_LINK / CSC_KEY_PASSWORD 环境变量即可。
# 没证书时保持 signAndEditExecutable=false，否则 winCodeSign 的符号链接问题会挡构建。
$builderArgs = @()
if ($Sign) {
  if (-not $env:CSC_LINK) {
    Write-Warning "已指定 -Sign，但没有 CSC_LINK；electron-builder 将跳过签名。"
  }
  $builderArgs += "--config.win.signAndEditExecutable=true"
}
# ★ 不要再调 `npm run dist`：package.json 的 dist = build:server + electron-builder，
#   而本脚本正是 build:server 的实现，会无限递归重建（2026-11-02 实测把产物删了）。
npx electron-builder @builderArgs

Write-Host ""
Write-Host "完成。安装包在 desktop\release\ 下。"
Write-Host "首次启动会把 server\env.example 复制到 %APPDATA%\gzhzdfw-desktop\.env，请填写 API Key。"
