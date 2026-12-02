# 网盘资源矩阵系统 · 一键安装(绿色版运行时)
# 由「一键安装并启动.bat」调用。做三件事:下运行时 → 装依赖 → 首次设置。
# 幂等:每一步都先看有没有,已经装过就跳过,中断后重跑能接着来。

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8

$root = Split-Path -Parent $MyInvocation.MyCommand.Definition
Set-Location $root
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $root 'browsers'

$PIP_MIRROR = 'https://pypi.tuna.tsinghua.edu.cn/simple'
$PY_URLS = @(
    'https://registry.npmmirror.com/-/binary/python/3.13.16/python-3.13.16-embed-amd64.zip',
    'https://www.python.org/ftp/python/3.13.16/python-3.13.16-embed-amd64.zip'
)
# ★ 官方源必须排第一:阿里镜像那份 get-pip.py 捆绑的是老版 pip,在
#   Python 3.13 上 `import distutils` 直接 ModuleNotFoundError(3.12 起
#   标准库已移除 distutils),实测踩过。官方 get-pip 会拉最新 pip。
$PIP_URLS = @(
    'https://bootstrap.pypa.io/get-pip.py',
    'https://mirrors.aliyun.com/pypi/get-pip.py'
)
$PW_MIRROR = 'https://registry.npmmirror.com/-/binary/playwright'

function Info($m) { Write-Host "      $m" -ForegroundColor DarkGray }

function Get-File($urls, $out) {
    foreach ($u in $urls) {
        try {
            Info "下载 $u"
            $curl = Get-Command curl.exe -ErrorAction SilentlyContinue
            if ($curl) {
                & curl.exe -L --fail --retry 3 --connect-timeout 20 -o $out $u
                if ($LASTEXITCODE -eq 0 -and (Test-Path $out) -and (Get-Item $out).Length -gt 10000) { return $true }
            } else {
                Invoke-WebRequest -Uri $u -OutFile $out -UseBasicParsing -TimeoutSec 1800
                if ((Get-Item $out).Length -gt 10000) { return $true }
            }
        } catch {
            Info '这个源不通,换下一个'
        }
    }
    return $false
}

Write-Host ''
Write-Host '============================================================' -ForegroundColor Cyan
Write-Host '   网盘资源矩阵系统 · 一键安装' -ForegroundColor Cyan
Write-Host '   第一次需要联网下载运行环境,之后不再下载' -ForegroundColor Cyan
Write-Host '============================================================' -ForegroundColor Cyan
Write-Host ''

# ---------- 1. Python 运行时 ----------
if (-not (Test-Path 'runtime\python.exe')) {
    Write-Host '[1/3] 下载运行环境(约 11MB)' -ForegroundColor Yellow
    if (-not (Get-File $PY_URLS 'py.zip')) {
        throw 'Python 运行环境下载失败。请检查网络(或代理/防火墙)后重新双击。'
    }
    New-Item -ItemType Directory -Force runtime | Out-Null
    if (Get-Command tar.exe -ErrorAction SilentlyContinue) {
        & tar.exe -xf py.zip -C runtime
    } else {
        Expand-Archive -Path py.zip -DestinationPath runtime -Force
    }
    Remove-Item py.zip -Force -ErrorAction SilentlyContinue
    $pth = @('python313.zip', '.', 'Lib\site-packages', '', 'import site')
    Set-Content -Path 'runtime\python313._pth' -Value $pth -Encoding Ascii
    Info '运行时就绪'
} else {
    Write-Host '[1/3] 运行环境已存在,跳过' -ForegroundColor DarkGray
}

# ---------- 2. 依赖 + 浏览器 ----------
$sp = 'runtime\Lib\site-packages'
if (-not (Test-Path "$sp\fastapi")) {
    Write-Host '[2/3] 安装依赖(约 300MB,3-10 分钟,别关窗口)' -ForegroundColor Yellow
    New-Item -ItemType Directory -Force $sp | Out-Null
    if (-not (Test-Path "$sp\pip")) {
        if (-not (Get-File $PIP_URLS 'get-pip.py')) {
            throw 'pip 引导脚本下载失败,请检查网络后重试。'
        }
        & runtime\python.exe get-pip.py --no-warn-script-location -i $PIP_MIRROR
        Remove-Item get-pip.py -Force -ErrorAction SilentlyContinue
        if ($LASTEXITCODE -ne 0) { throw 'pip 安装失败。' }
    }
    & runtime\python.exe -m pip install --no-warn-script-location --upgrade -r requirements.txt -i $PIP_MIRROR
    if ($LASTEXITCODE -ne 0) { throw '依赖安装失败(看上面最后几行报错,多半是网络中断,重跑即可续)。' }
    Info '依赖安装完成'
} else {
    Write-Host '[2/3] 依赖已存在,跳过' -ForegroundColor DarkGray
}

$hasBrowser = Get-ChildItem 'browsers' -Directory -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -like 'chromium-*' }
if (-not $hasBrowser) {
    Write-Host '[2/3] 下载浏览器组件(约 170MB)' -ForegroundColor Yellow
    New-Item -ItemType Directory -Force browsers | Out-Null
    # ★ 锁 playwright 版本:npmmirror 的浏览器镜像只同步到 1.64.1 对应的
    #   Chrome for Testing 156.0.8078.4。装最新版会去要 157.x,镜像没有,
    #   只能回退官方 CDN(国际链路,170MB 可能几十分钟)。
    & runtime\python.exe -m pip install --no-warn-script-location "playwright==1.64.1" -i $PIP_MIRROR
    $env:PLAYWRIGHT_DOWNLOAD_HOST = $PW_MIRROR
    & runtime\python.exe -m playwright install chromium
    if ($LASTEXITCODE -ne 0) {
        Info '国内镜像失败,改用官方源重试(可能会慢一些)'
        Remove-Item Env:PLAYWRIGHT_DOWNLOAD_HOST -ErrorAction SilentlyContinue
        & runtime\python.exe -m playwright install chromium
        if ($LASTEXITCODE -ne 0) { throw '浏览器组件下载失败,请检查网络后重试。' }
    }
    Info '浏览器就绪'
}

# ---------- 3. 首次设置(生成 .env + 激活向导) ----------
Write-Host '[3/3] 首次设置' -ForegroundColor Yellow
& runtime\python.exe _setup.py
if ($LASTEXITCODE -ne 0) { throw '设置没有完成(见上面的提示),重新双击即可再来一次。' }

Write-Host ''
Write-Host '安装完成,正在启动服务…' -ForegroundColor Green
Write-Host ''
