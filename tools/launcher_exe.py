# -*- coding: utf-8 -*-
"""客户版「矩阵控制台.exe」的构建与复用——两条完整版构建链共用。

调用方:
  - tools/build_green.py  从零组装绿色包
  - tools/build_full.py   复用 build_green/ 只换程序本体

★ 2026-12-03 事故(两条链各踩一次,别再犯):
  1. build_green.py 从不打 exe —— 客户解压后找不到《安装教程》里写的
     「矩阵控制台.exe」,只有 启动.bat;
  2. build_full.py 打的是 dist/launcher/matrix_launcher.exe —— 那是
     desktop_launcher.py 打的**开发机专用壳**,写死
     D:\\code\\zidongfatieyanghao,客户解压到 D:\\matrix 会报
     「找不到项目目录」。
  两条链都必须用 green_templates/launcher.py:按 exe 所在目录自适应,
  并带首次卡密激活向导。源码更新(mtime 变新)时会自动重打包。
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
#: 唯一的正解来源(不是 desktop_launcher.py!)
SRC = ROOT / "tools" / "green_templates" / "launcher.py"
#: 构建产物也留一份在这里,两条链共享,避免每次都重新 PyInstaller
EXE = ROOT / "dist" / "launcher" / "矩阵控制台.exe"
EXE_NAME = EXE.name


def ensure() -> Path:
    """返回可用的 exe;缺文件或源码更新时现场打包。"""
    stale = (not EXE.is_file()
             or (SRC.is_file() and EXE.stat().st_mtime < SRC.stat().st_mtime))
    if not stale:
        return EXE
    if not SRC.is_file():
        raise SystemExit(f"缺启动器源码 {SRC}")
    print(f"[exe] 打包客户版工作台 → {EXE}", flush=True)
    build = ROOT / "build_launcher_pyi"
    r = subprocess.run(
        [sys.executable, "-m", "PyInstaller", "--onefile", "--console",
         "--noconfirm", "--name", "矩阵控制台",
         "--distpath", str(build / "dist"),
         "--workpath", str(build / "work"),
         "--specpath", str(build / "work"), str(SRC)],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise SystemExit("工作台 exe 打包失败:\n" + (r.stdout + r.stderr)[-2000:])
    EXE.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(build / "dist" / EXE_NAME, EXE)
    print(f"[exe] 完成 {EXE.stat().st_size / 1e6:.1f} MB", flush=True)
    return EXE


def copy_into(work: Path) -> Path:
    """把 exe 放进待打包目录根,返回目标路径。"""
    dst = work / EXE_NAME
    shutil.copy2(ensure(), dst)
    return dst
