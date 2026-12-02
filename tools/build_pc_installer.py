# -*- coding: utf-8 -*-
"""把 build_green 整包打成一个自包含的 Windows 安装包 exe。

产物：dist/矩阵控制台-安装包.exe
双击即安装到 %LOCALAPPDATA%\\Programs\\矩阵控制台，建桌面/开始菜单快捷方式和卸载项。
"""
from __future__ import annotations

import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "build_green"
WORK = ROOT / "build_cache" / "pc_installer"
DIST = ROOT / "dist"
PAYLOAD = WORK / "payload.zip"
OUT = DIST / "矩阵控制台-安装包.exe"


def make_payload() -> None:
    if not SRC.is_dir():
        raise SystemExit(f"找不到绿色版目录：{SRC}")
    WORK.mkdir(parents=True, exist_ok=True)
    print(f"正在压缩程序本体：{SRC} -> {PAYLOAD}", flush=True)
    with zipfile.ZipFile(PAYLOAD, "w", zipfile.ZIP_DEFLATED,
                         compresslevel=6) as z:
        for p in sorted(SRC.rglob("*")):
            if p.is_file():
                z.write(p, p.relative_to(SRC).as_posix())
    print(f"payload 完成：{PAYLOAD.stat().st_size / 1024 / 1024:.1f} MB",
          flush=True)


def build() -> None:
    DIST.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--onefile", "--windowed", "--noconfirm", "--clean",
        "--name", "矩阵控制台-安装包",
        "--distpath", str(DIST),
        "--workpath", str(WORK / "build"),
        "--specpath", str(WORK / "spec"),
        "--add-data", f"{PAYLOAD};payload",
        str(ROOT / "tools" / "portable_installer.py"),
    ]
    print("正在打安装包 exe（约 1-3 分钟）...", flush=True)
    subprocess.run(cmd, check=True, cwd=str(ROOT))
    if not OUT.exists():
        raise SystemExit(f"打包结束但没找到产物：{OUT}")
    print(f"完成：{OUT}  {OUT.stat().st_size / 1024 / 1024:.1f} MB",
          flush=True)


if __name__ == "__main__":
    make_payload()
    build()
