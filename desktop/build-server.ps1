# 构建 Windows 安装包：前端 → PyInstaller 后端 → Electron NSIS
param([switch]$SkipInstaller)
# 用法（PowerShell，管理员非必需）：
#   cd D:\code\gzhzdfw\desktop
#   powershell -ExecutionPolicy Bypass -File .\build-server.ps1
$ErrorActionPreference = "Stop"

$root = Split-Path $PSScriptRoot -Parent
Set-Location $root

Write-Host "[1/4] 构建前端 (web/dist)..."
npm --prefix frontend run build

Write-Host "[2/4] PyInstaller 打包后端..."
$out = Join-Path $PSScriptRoot "dist-server"
if (Test-Path $out) { Remove-Item -Recurse -Force $out }
New-Item -ItemType Directory -Force $out | Out-Null
$work = Join-Path $PSScriptRoot "build\work"
$spec = Join-Path $PSScriptRoot "build"
python -m PyInstaller --noconfirm --clean --onefile --name gzhzdfw-server `
  --distpath $out --workpath $work --specpath $spec `
  --add-data "$root\web\dist;web/dist" `
  --collect-all uvicorn `
  --collect-all playwright `
  --collect-submodules cryptography `
  server/main.py

if (!(Test-Path (Join-Path $out "gzhzdfw-server.exe"))) {
  throw "PyInstaller 没有产出 gzhzdfw-server.exe"
}

Write-Host "[3/4] 复制 Playwright 浏览器(仅当前版本需要的)..."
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
        print(f'{b["name"]}-{b["revision"]}')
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

if ($SkipInstaller) {
  Write-Host "跳过 electron-builder（只构建前端+后端）"
  exit 0
}

Write-Host "[4/4] electron-builder 生成安装包..."
Set-Location $PSScriptRoot
if (!(Test-Path (Join-Path $PSScriptRoot "node_modules"))) {
  npm install
}
# ★ 不要再调 `npm run dist`：package.json 的 dist = build:server + electron-builder，
#   而本脚本正是 build:server 的实现，会无限递归重建（2026-11-02 实测把产物删了）。
npx electron-builder

Write-Host ""
Write-Host "完成。安装包在 desktop\release\ 下。"
Write-Host "首次启动会把 server\env.example 复制到 %APPDATA%\gzhzdfw-desktop\.env，请填写 API Key。"
