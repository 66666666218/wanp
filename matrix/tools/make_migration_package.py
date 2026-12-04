# -*- coding: utf-8 -*-
r"""生成迁移包（新机器部署用）。

在**旧机器**上执行：

    python tools/make_migration_package.py
    python tools/make_migration_package.py --out D:\Desktop

产物：`zidongfatieyanghao-migrate-<时间>.zip` + 同名 `.sha256`。
包内包含代码、`.env`（SECRET_KEY）与用 SQLite backup API 导出的
`data/matrix.db`，并附带 `restore.ps1` —— 新机解压后一条命令还原。

★ 包里带凭据（账号 cookie / 网盘 cookie / LLM key / 代理），只能走
  U 盘或内网传输，不要放公有云/聊天工具。
"""
from __future__ import annotations

import argparse
import hashlib
import shutil
import sqlite3
import sys
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path

try:                      # Windows 控制台默认 GBK，中文输出会炸
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:         # noqa: BLE001
    pass

ROOT = Path(__file__).resolve().parent.parent
CODE_DIRS = ("app", "config", "vendor", "web", "tools", "tests", "docs")
CODE_FILES = ("requirements.txt", ".env.example", "CHANGELOG")
ARC_ROOT = "zidongfatieyanghao-migrate"
PKG_ONLY = ("restore.ps1", "MIGRATION_INFO.txt", "MANIFEST.txt")


def _ignore(_dir: str, names: list[str]) -> set[str]:
    skip = set()
    for n in names:
        if n in ("__pycache__", ".git", ".venv", "venv", "node_modules",
                 ".idea", ".vscode", ".pytest_cache"):
            skip.add(n)
        elif n.endswith((".pyc", ".pyo", ".log")):
            skip.add(n)
    return skip


def _default_out() -> Path:
    # ★ 真实桌面是 D:\Desktop(C:\Users\...\Desktop 是废弃空目录)
    d = Path(r"D:\Desktop")
    return d if d.exists() else (Path.home() / "Desktop")


def _backup_db(dst: Path) -> dict:
    """用 SQLite backup API 导出（服务运行中也安全，不吃掉 WAL）。"""
    src_path = ROOT / "data" / "matrix.db"
    if not src_path.exists():
        raise SystemExit(f"[x] 找不到数据库: {src_path}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(str(src_path), timeout=10)
    out = sqlite3.connect(str(dst))
    try:
        with out:
            src.backup(out)
    finally:
        out.close()
        src.close()
    # 顺手给一份概况（不含任何凭据）
    c = sqlite3.connect(str(dst))
    try:
        def one(sql: str) -> int:
            try:
                return int(c.execute(sql).fetchone()[0] or 0)
            except sqlite3.Error:
                return 0

        return {
            "accounts": one("select count(*) from accounts"),
            "pan_links": one("select count(*) from pan_links"),
            "pan_done": one("select count(*) from pan_links where status='done'"),
            "published": one("select count(*) from published_posts"),
            "pan_accounts": one("select count(*) from pan_accounts"),
        }
    finally:
        c.close()


def _write_info(dst: Path, stats: dict, py_ver: str) -> None:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    text = rf"""网盘资源矩阵系统 · 迁移包
============================================================
生成时间 : {now}
来源目录 : {ROOT}
Python   : {py_ver}
数据库   : 账号 {stats['accounts']} / 盘链 {stats['pan_links']}（可用 {stats['pan_done']}）
           已发布 {stats['published']} / 网盘账号 {stats['pan_accounts']}

包内容
------------------------------------------------------------
app/ config/ vendor/ web/ tools/ tests/ docs/
requirements.txt  .env.example  CHANGELOG
.env                  ★ 含 SECRET_KEY，不能改、不能丢
data/matrix.db        SQLite backup API 导出的干净副本
restore.ps1           新机一键还原脚本

新机器步骤
------------------------------------------------------------
1. 安装 Python 3.13 64 位（加入 PATH）
2. 解压本包
3. PowerShell 进入解压目录后执行：
   powershell -NoProfile -ExecutionPolicy Bypass -File restore.ps1

   目标目录默认 D:\code\zidongfatieyanghao；要换路径就加
   -ProjectDir "D:\其他目录"。脚本会自动改写写死路径。

4. 体检通过后：
   Start-ScheduledTask -TaskName 'zidongfatieyanghao-daily'
   （或在 restore.ps1 上加 -Start）

硬约束
------------------------------------------------------------
- **同一个号不能两台机器同时跑**：迁移前先停旧机的计划任务。
- **SECRET_KEY 不能换**：换了库里所有加密凭据全部解不开。
- **代理不要换**：换了出口会触发“出口已变”门禁，只能重新登录 + 封印。
- 本包含账号/网盘凭据与代理，只走 U 盘或内网，用完删除。
"""
    (dst / "MIGRATION_INFO.txt").write_text(text, encoding="utf-8")


def _write_manifest(arc: Path) -> int:
    rows = []
    for p in sorted(arc.rglob("*")):
        if p.is_file() and p.name != "MANIFEST.txt":
            rows.append(f"{p.stat().st_size:>12}  {p.relative_to(arc).as_posix()}")
    (arc / "MANIFEST.txt").write_text("\n".join(rows) + "\n", encoding="utf-8")
    return len(rows)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="生成迁移包")
    ap.add_argument("--out", default="", help="输出目录（默认桌面）")
    ap.add_argument("--name", default="", help="zip 文件名（默认带时间戳）")
    args = ap.parse_args(argv)

    if not (ROOT / ".env").exists():
        raise SystemExit("[x] 缺少 .env —— 没有 SECRET_KEY 的包在新机等于废包")
    if not (ROOT / "tools" / "restore.ps1").exists():
        raise SystemExit("[x] 缺少 tools/restore.ps1")

    out_dir = Path(args.out) if args.out else _default_out()
    out_dir.mkdir(parents=True, exist_ok=True)
    name = args.name or f"zidongfatieyanghao-migrate-{datetime.now():%Y%m%d-%H%M}.zip"
    out_zip = out_dir / name

    staging = Path(tempfile.mkdtemp(prefix="zfmig-"))
    arc = staging / ARC_ROOT
    arc.mkdir(parents=True)
    try:
        print(f"[1/4] 收集代码 -> {arc}")
        for d in CODE_DIRS:
            src = ROOT / d
            if src.is_dir():
                shutil.copytree(src, arc / d, ignore=_ignore)
        for f in CODE_FILES:
            src = ROOT / f
            if src.exists():
                shutil.copy2(src, arc / f)

        print("[2/4] 备份数据库（SQLite backup API）")
        stats = _backup_db(arc / "data" / "matrix.db")
        shutil.copy2(ROOT / ".env", arc / ".env")
        shutil.copy2(ROOT / "tools" / "restore.ps1", arc / "restore.ps1")
        _write_info(arc, stats, sys.version.split()[0])

        n = _write_manifest(arc)
        print(f"[3/4] 打包 {n} 个文件 -> {out_zip}")
        with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED,
                             compresslevel=9) as z:
            for p in sorted(arc.rglob("*")):
                if p.is_file():
                    z.write(p, p.relative_to(staging).as_posix())

        print("[4/4] 计算校验和")
        h = hashlib.sha256()
        with out_zip.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        digest = h.hexdigest()
        (out_zip.with_suffix(out_zip.suffix + ".sha256")).write_text(
            f"{digest}  {out_zip.name}\n", encoding="utf-8")

        size_mb = out_zip.stat().st_size / 1024 / 1024
        print("")
        print("=" * 62)
        print(f"迁移包 : {out_zip}")
        print(f"大小   : {size_mb:.1f} MB")
        print(f"SHA256 : {digest}")
        print(f"内容   : 账号 {stats['accounts']} / 盘链 {stats['pan_links']}"
              f"（可用 {stats['pan_done']}）/ 网盘号 {stats['pan_accounts']}")
        print("=" * 62)
        print("新机: 解压后执行")
        print("  powershell -NoProfile -ExecutionPolicy Bypass -File restore.ps1")
        print("⚠ 包内含 .env（SECRET_KEY）与账号凭据，只走 U 盘/内网传输。")
        return 0
    finally:
        shutil.rmtree(staging, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
