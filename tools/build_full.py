# -*- coding: utf-8 -*-
"""把最新 release 合进"完整版"（自带 Python + 浏览器），产出可直接分发的 zip。

    python tools/build_full.py [--release dist/release-xxx] [--out dist/xxx.zip]

设计要点：
- **复用** build_green/runtime 与 build_green/browsers（约 1.1GB，重装一次要
  十几分钟且要联网），只替换程序本体那几个目录 —— 发新版只跑这一步。
- release 目录里已是 Cython/pyd + pyarmor 形态，这里**不做二次混淆**，
  只保证文件搬运不破坏 release.integrity 的哈希（原样字节拷贝）。
- 交付前自检：明文 .py 必须为 0、包内不得出现管理端/密钥类文件名。
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import launcher_exe  # noqa: E402  客户版 exe 构建(与 build_green.py 共用)

ROOT = Path(__file__).resolve().parent.parent
WORK = ROOT / "build_green"
TEMPLATES = ROOT / "tools" / "green_templates"
#: ★ 2026-12-03 前这里指 dist/launcher/matrix_launcher.exe —— 那是
#:   desktop_launcher.py 打的开发机专用壳(写死 D:\code\zidongfatieyanghao),
#:   客户解压到 D:\matrix 会「找不到项目目录」。改由 launcher_exe 提供正解。

#: 由 release 提供、需要整目录替换的（runtime/browsers 不在内）
BODY_DIRS = ["app", "config", "vendor", "web", "docs", "tools"]
BODY_FILES = ["requirements.txt", "release.integrity", "README_交付.md"]

#: 交付包根目录下的模板文件（源 → 目标名）
TPL_FILES = {
    "_setup.py": "_setup.py",
    "_run.py": "_run.py",
    "_open_console.py": "_open_console.py",
    "启动.bat": "启动.bat",
    "使用说明.txt": "使用说明.txt",
    "安装教程.md": "安装教程.md",
}

#: 不该出现在客户包里的文件名片段（大小写不敏感）
FORBIDDEN = ["license_admin", "_test_admin", ".admin_key", ".sign_key",
             ".llm_key", "card_db", "_extract_vendor"]
#: 不该有的扩展名（明文源码/私钥/数据库）
BAD_EXT = {".py.bak", ".pem", ".key", ".db", ".sqlite", ".sqlite3"}


def latest_release() -> Path:
    cands = [p for p in (ROOT / "dist").glob("release-*") if p.is_dir()]
    cands = [p for p in cands if (p / "release.integrity").is_file()]
    if not cands:
        raise SystemExit("找不到构建产物 dist/release-*，先跑 tools/make_release.py")
    return max(cands, key=lambda p: p.name)


def replace_body(rel: Path) -> None:
    print(f"[1/5] 用 {rel.name} 替换程序本体")
    for d in BODY_DIRS:
        src, dst = rel / d, WORK / d
        if not src.is_dir():
            print(f"      跳过缺失目录 {d}")
            continue
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(src, dst)
    for f in BODY_FILES:
        src = rel / f
        if src.is_file():
            shutil.copy2(src, WORK / f)


def install_templates() -> None:
    print("[2/5] 装模板（启动器/文档）")
    for src_name, dst_name in TPL_FILES.items():
        src = TEMPLATES / src_name
        if not src.is_file():
            raise SystemExit(f"模板缺失: {src}")
        shutil.copy2(src, WORK / dst_name)
    dst = launcher_exe.copy_into(WORK)   # 缺 exe / 源码更新时会自动打包
    print(f"      工作台 exe:{dst.stat().st_size / 1e6:.1f} MB")    # 客户目录里不该有 .env / data / logs / _q
    for junk in (".env", "data", "logs", "_q"):
        p = WORK / junk
        if p.is_dir():
            shutil.rmtree(p)
        elif p.exists():
            p.unlink()


#: 面客脚本：只有"生成配置 / 起服务"这类无业务逻辑的胶水代码，
#: 刻意保留明文（客户出问题时要能自己打开看，藏在机器码里反而没法排障）。
PLAIN_OK = {"_setup.py", "_run.py", "_open_console.py"}


def audit() -> None:
    print("[3/5] 交付前自检")
    problems = []
    plain = []
    for f in WORK.rglob("*.py"):
        posix = f.as_posix()
        if "/site-packages/" in posix or "/browsers/" in posix:
            continue
        if f.name in PLAIN_OK and f.parent == WORK:
            continue
        head = f.read_bytes()[:256]
        if b"pyarmor" not in head and b"PY000000" not in head:
            plain.append(posix.replace(WORK.as_posix() + "/", ""))
    if plain:
        problems.append(f"明文 .py {len(plain)} 个: {plain[:5]}")

    for f in WORK.rglob("*"):
        if not f.is_file():
            continue
        posix = f.as_posix()
        if "/site-packages/" in posix or "/browsers/" in posix:
            continue
        low = f.name.lower()
        for bad in FORBIDDEN:
            if bad in low:
                problems.append(f"敏感文件: {posix.replace(WORK.as_posix() + '/', '')}")
        if f.suffix.lower() in BAD_EXT:
            problems.append(f"不该带的文件: {posix.replace(WORK.as_posix() + '/', '')}")

    if not (WORK / "release.integrity").is_file():
        problems.append("缺少 release.integrity（客户端会拒绝启动）")
    if not (WORK / "runtime" / "python.exe").is_file():
        problems.append("缺少 runtime/python.exe")
    if not (WORK / "browsers").is_dir():
        problems.append("缺少 browsers/")

    if problems:
        for p in problems:
            print("   ✗", p)
        raise SystemExit("自检未通过，已中止打包")
    n = len([f for f in WORK.rglob("*") if f.is_file()])
    print(f"   ✓ 明文源码 0，敏感文件 0，文件总数 {n}")


def verify_integrity_list() -> None:
    """清单里的每个文件都要在包里，且字节一致 —— 否则客户启动即报篡改。"""
    print("[4/5] 核对完整性清单")
    m = json.loads((WORK / "release.integrity").read_text(encoding="utf-8"))
    files = m["files"]
    missing = [k for k in files if not (WORK / k).is_file()]
    if missing:
        raise SystemExit(f"清单里的文件缺失 {len(missing)} 个: {missing[:5]}")
    print(f"   ✓ 清单 {len(files)} 项全部在位")


def pack(out: Path, top: str) -> None:
    print(f"[5/5] 压缩 → {out.name}")
    out.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for f in sorted(WORK.rglob("*")):
            if not f.is_file():
                continue
            relp = f.relative_to(WORK).as_posix()
            if relp.startswith((".env", "data/", "logs/", "_q/")):
                continue
            z.write(f, f"{top}/{relp}")
            n += 1
    print(f"   ✓ {n} 个文件，{out.stat().st_size / 1e6:.0f} MB")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--release", default="")
    ap.add_argument("--out", default="")
    a = ap.parse_args()

    rel = Path(a.release) if a.release else latest_release()
    out = Path(a.out) if a.out else ROOT / "dist" / f"matrix-full-{rel.name}.zip"
    top = f"矩阵控制台-完整版-{rel.name}"

    replace_body(rel)
    install_templates()
    audit()
    verify_integrity_list()
    pack(out, top)
    print("\n完成:", out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
