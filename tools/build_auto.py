# -*- coding: utf-8 -*-
"""从加密 release 组装「一键版」交付包 matrix-auto.zip。

     python tools/build_auto.py --release dist/release-20261201-124635

原理:一键版本质 = release 内容 + 顶层目录改名 + 一键安装脚本。
  与完整版(build_full,自带 runtime)不同,一键版首启自动装依赖,
  所以体积小(~9MB)。模板取自 tools/auto_templates/。

★ 完整性清单 release.integrity 只校验清单内文件,新增的模板文件不在
  清单里(多出的不报),因此直接加文件不会破坏启动自检。
"""
from __future__ import annotations

import argparse
import shutil
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TPL = ROOT / "tools" / "auto_templates"
TOP = "矩阵控制台-v0.2.4-一键安装版"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--release", default="")
    ap.add_argument("--out", default="")
    a = ap.parse_args()

    if a.release:
        rel = Path(a.release)
    else:
        cands = sorted((ROOT / "dist").glob("release-*"))
        if not cands:
            raise SystemExit("dist 下没有 release-*")
        rel = cands[-1]
    if not rel.is_dir():
        raise SystemExit(f"release 目录不存在: {rel}")
    out = Path(a.out) if a.out else ROOT / "dist" / f"matrix-auto-{rel.name}.zip"

    work = ROOT / "build_cache" / "auto_build"
    if work.exists():
        shutil.rmtree(work)
    dst = work / TOP
    # ★ 必须排除 _q:make_release 把自测产生的 data/license.json(含本机卡密+
    # 机器码)隔离在那里。完整版(build_green)的复制逻辑本来就跳过 _q,
    # 一键版漏了 —— 2026-12-03 上传网站前扫出来,不然卡密就随包泄露了。
    shutil.copytree(rel, dst, ignore=shutil.ignore_patterns("_q"))

    # 覆盖/补入一键安装模板(模板内容永远用仓库里的最新版)
    for f in TPL.iterdir():
        if f.is_file():
            shutil.copy2(f, dst / f.name)

    out.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for p in sorted(dst.rglob("*")):
            if p.is_file() and "_q" not in p.relative_to(dst).parts:
                z.write(p, str(Path(TOP) / p.relative_to(dst)))
                n += 1
    print(f"一键版: {out} ({n} 文件, {out.stat().st_size/1024/1024:.1f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
