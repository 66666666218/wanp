# -*- coding: utf-8 -*-
"""构建「绿色版」交付包:自带 Python 运行时 + Playwright 浏览器,解压双击即用。

    python tools/build_green.py                       # 用 dist/ 下最新 release
    python tools/build_green.py --release dist/release-20261125-154653
    python tools/build_green.py --skip-zip             # 只出目录

产物:dist/matrix-full-<release时间>.zip(~520 MB,解压约 1.2 GB)

## 它解决什么

精简包(matrix.zip,9 MB)要求客户自己装 Python、装依赖、配 .env —— 手残党
死在第一步。绿色包把这些全带上:runtime\\python.exe + Lib\\site-packages +
browsers\\chromium,配一个 启动.bat 和 首次设置向导。

## 三个必须记住的坑(都实测踩过)

1. **embeddable 是 isolated 模式**:目录里有 python313._pth 时,cwd 和
   PYTHONPATH 都不进 sys.path —— `python -m app.main` 报 No module named
   'app',`python tools/license_activate.py` 报找不到 pyarmor_runtime。
   所以入口统一走 `_run.py`(手工插路径 + runpy),激活走 import 而不是
   子进程跑 tools 脚本。
2. **playwright 版本必须和浏览器目录对得上**:pip 装最新会拿到 1.65.x,
   它要 chromium-1255,而本机缓存是 1248 → 启动就报 "Executable doesn't
   exist"。这里锁 PW_VER,并用 --no-deps 之外的常规安装后校验 browsers.json。
3. **不能真删旧目录**:本机安全钩子拦单轮 ≥50 文件的删除,旧 work 目录
   一律改名到 _trash 隔离区。

## 面客模板

tools/green_templates/ 下的 启动.bat / _setup.py / _run.py /
_open_console.py / 使用说明.txt / 安装教程.md 原样拷进包根目录。
改客户体验只改这些模板,不用动本脚本。
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import launcher_exe  # noqa: E402  客户版 exe 构建(与 build_full.py 共用)

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / "build_cache"
TPL = ROOT / "tools" / "green_templates"

PY_VER = "3.13.16"          # embeddable 版本;和交付包 .pyd 的 cp313 对齐
PW_VER = "1.64.1"           # ★ 必须与下面 BROWSERS 的 chromium revision 匹配
BROWSERS = ["chromium-1248", "chromium_headless_shell-1248",
            "ffmpeg-1013", "winldd-1007"]
PTH = """python313.zip
.
Lib\\site-packages

import site
"""
TOP_NAME = "矩阵控制台-绿色版"


def _run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", **kw)


def latest_release() -> Path:
    dirs = sorted(p for p in (ROOT / "dist").glob("release-*") if p.is_dir())
    if not dirs:
        raise SystemExit("dist/ 下没有 release-<时间> 目录,先跑 tools/make_release.py")
    return dirs[-1]


def embed_python() -> Path:
    CACHE.mkdir(exist_ok=True)
    z = CACHE / f"python-{PY_VER}-embed-amd64.zip"
    if not z.exists():
        url = (f"https://www.python.org/ftp/python/{PY_VER}/"
               f"python-{PY_VER}-embed-amd64.zip")
        print(f"[1/7] 下载 {url}")
        urllib.request.urlretrieve(url, z)
    else:
        print(f"[1/7] 用缓存 {z.name}")
    return z


def install_deps(site: Path) -> None:
    req = ROOT / "requirements.txt"
    tmp = CACHE / "req_runtime.txt"
    tmp.write_text("\n".join(ln for ln in req.read_text(encoding="utf-8").splitlines()
                             if not ln.strip().startswith("pyflakes")), encoding="utf-8")
    print(f"[3/7] 装依赖到 {site.relative_to(ROOT)}(约 450 MB,首次 5-8 分钟)")
    # 先用交付包同一版本,再锁 playwright:版本不一致时浏览器会"找不到可执行文件"
    r = _run([sys.executable, "-m", "pip", "install", "--no-compile", "--upgrade",
              "--target", str(site), "-r", str(tmp)])
    if r.returncode != 0:
        raise SystemExit("装依赖失败:\n" + (r.stdout + r.stderr)[-2000:])
    r = _run([sys.executable, "-m", "pip", "install", "--no-compile", "--upgrade",
              "--target", str(site), f"playwright=={PW_VER}"])
    if r.returncode != 0:
        raise SystemExit("锁 playwright 失败:\n" + (r.stdout + r.stderr)[-2000:])


def check_browser_match(site: Path) -> None:
    bj = site / "playwright" / "driver" / "package" / "browsers.json"
    want = {b["name"]: b["revision"] for b in
            json.loads(bj.read_text(encoding="utf-8"))["browsers"]}
    got = int(BROWSERS[0].split("-")[1])
    # ★ browsers.json 里的 revision 是字符串,got 是 int —— 直接比较永远
    # 不相等,明明版本一致也会 SystemExit(2026-12-03 重打包踩到)。统一转 int。
    want_rev = int(want.get("chromium", -1))
    if want_rev != got:
        raise SystemExit(f"浏览器版本不匹配:playwright 要 {want_rev},"
                         f"本地缓存是 {got}。改 PW_VER 或重下浏览器。")


def copy_release(rel: Path, work: Path) -> None:
    print(f"[5/7] 并入交付包 {rel.name}")
    # ★ 不按扩展名过滤:release.integrity 没有常见后缀,漏了它客户端会判
    #   "完整性清单丢失"直接拒绝启动。只排除 _q 隔离区。
    for f in rel.rglob("*"):
        if not f.is_file():
            continue
        relp = f.relative_to(rel)
        if relp.parts and relp.parts[0] == "_q":
            continue
        dst = work / relp
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, dst)


def copy_templates(work: Path) -> None:
    if not TPL.is_dir():
        raise SystemExit(f"缺模板目录 {TPL}")
    for f in TPL.iterdir():
        if f.is_file():
            shutil.copy2(f, work / f.name)


def ensure_launcher(work: Path) -> None:
    """把「矩阵控制台.exe」放进包根(与 build_full.py 共用同一份构建逻辑)。"""
    print("[6.5/7] 工作台 exe")
    dst = launcher_exe.copy_into(work)
    print(f"      {dst.stat().st_size / 1e6:.1f} MB")


def make_zip(work: Path, out: Path) -> None:
    print(f"[7/7] 压缩 → {out.name}")
    top = f"{TOP_NAME}-v{_ver()}"
    t0 = time.time()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for f in sorted(work.rglob("*")):
            if not f.is_file():
                continue
            rel = f.relative_to(work).as_posix()
            if rel == ".env" or rel.startswith("data/") or rel.startswith("logs/"):
                continue
            z.write(f, f"{top}/{rel}")
    print(f"      {out.stat().st_size / 1e6:.0f} MB,{time.time() - t0:.0f}s")


def _ver() -> str:
    """从 app/version.py 取版本号(读不到就 unknown)。"""
    try:
        for ln in (ROOT / "app" / "version.py").read_text(encoding="utf-8").splitlines():
            if ln.strip().startswith("APP_VERSION"):
                return ln.split("=")[1].strip().strip('"\'')
    except Exception:
        pass
    return "unknown"


def main() -> int:
    ap = argparse.ArgumentParser(description="构建绿色版交付包")
    ap.add_argument("--release", default="", help="dist/release-* 目录,默认最新")
    ap.add_argument("--out", default="", help="输出 zip 路径,默认 dist/matrix-full-<时间>.zip")
    ap.add_argument("--skip-zip", action="store_true")
    args = ap.parse_args()

    rel = Path(args.release) if args.release else latest_release()
    if not rel.is_absolute():
        rel = ROOT / rel
    if not rel.is_dir():
        raise SystemExit(f"release 目录不存在:{rel}")

    work = ROOT / "build_green"
    if work.exists():                     # 不真删(见文件头第 3 条)
        trash = ROOT / "_trash" / f"build_green_{time.strftime('%Y%m%d-%H%M%S')}"
        trash.parent.mkdir(exist_ok=True)
        shutil.move(str(work), str(trash))
        print(f"[0/7] 旧目录已移到 {trash.relative_to(ROOT)}")
    work.mkdir()

    zpy = embed_python()
    print("[2/7] 解压运行时")
    shutil.unpack_archive(str(zpy), str(work / "runtime"))
    (work / "runtime" / "python313._pth").write_text(PTH, encoding="utf-8")

    install_deps(work / "runtime" / "Lib" / "site-packages")
    check_browser_match(work / "runtime" / "Lib" / "site-packages")

    print("[4/7] 复制浏览器")
    src = Path.home() / "AppData" / "Local" / "ms-playwright"
    (work / "browsers").mkdir()
    for b in BROWSERS:
        if not (src / b).is_dir():
            raise SystemExit(f"缺浏览器目录 {src / b}(先跑 python -m playwright install chromium)")
        shutil.copytree(src / b, work / "browsers" / b)

    copy_release(rel, work)
    copy_templates(work)
    ensure_launcher(work)
    print("[6/7] 模板、工作台 exe 与交付包已就位")

    if not args.skip_zip:
        out = Path(args.out) if args.out else (
            ROOT / "dist" / f"matrix-full-{rel.name.split('-', 1)[1]}.zip")
        make_zip(work, out)
    print(f"目录:{work}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
