"""打「QQ频道运营台」的**安装包**（一个 setup.exe）。

    python tools/make_installer.py [--no-data] [--desktop]
    python tools/make_installer.py --data-from "D:\\qq频道\\QQ频道运营台" --desktop   # 用安装目录的真实数据

产物：`dist/QQ频道运营台-安装包.exe`
  双击 → 选目录（默认 `%LOCALAPPDATA%\\QQ频道运营台`）→ 装 → 桌面/开始菜单快捷方式
  → 控制面板「应用和功能」里能卸载。**不需要管理员权限**。

装进去的三样东西：
  · `QQ频道运营台.exe`（来自 `dist/`，就是 `tools/build_app.py` 打的那个）
  · 配置与数据（`--no-data` 时不含）：`.env` · `config/*.json` ·
    `data/qqdrive.db`（VACUUM 快照）· `data/daily/*.md`（历史日报）·
    `~/.qqdrive/token*`（发帖号凭据）
  · `app.ico`（快捷方式用；运营台 exe 里没嵌图标）

⚠️ 默认**连数据一起打**，所以这个包里有网盘 cookie 和发帖号 token ——
   只该给自己换机器/备份用。要发给别人请加 `--no-data`。
⚠️ **数据源默认是仓库，但 A 方案（2026-10-17）之后真相在安装目录**
   （计划任务跑安装目录的 exe，仓库的 `data/` 只用于开发、会停在某个时间点）。
   备份/换机器请务必带 `--data-from <安装目录>`，否则装出来是旧库 ——
   那比空库更糟：看着有数据，实际少了几天的发帖记录和投放池状态。

⚠️ 打包用 `.venv-setup`（Py3.14 + PyInstaller + tkinter），不是 `.venv-clean`：
   后者是给运营台 exe 用的，里面**没有 tkinter**（安装向导要）。
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
BUILD = ROOT / "build" / "installer"
APP_EXE = "QQ频道运营台.exe"
SETUP_NAME = "QQ频道运营台-安装包"
PYI = ROOT / ".venv-setup" / "Scripts" / "pyinstaller.exe"

#: 打进数据包的配置文件（不带 *.example.json —— 那些是模板，装过去没用）
CONFIG_FILES = ("accounts.json", "accounts.state.json",
                "qq_accounts.json", "qq_accounts.state.json")


def log(msg: str) -> None:
    try:
        print(msg, flush=True)
    except Exception:  # noqa: BLE001
        print(msg.encode("ascii", "replace").decode("ascii"), flush=True)


# ---------- 图标 ----------

def make_icon(path: Path) -> None:
    """画一个 256px 的圆角方块 + QQ 字样，多尺寸存成 .ico。

    没有专业设计资源，用代色块比"白板图标"强；关键是多尺寸 ——
    Windows 会把 16px 的用在任务栏/标题栏，只给一张 256 的会糊。
    """
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception as exc:  # noqa: BLE001
        log(f"⚠️ 没有 Pillow，跳过图标（{exc}）")
        return

    size = 256
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([6, 6, size - 6, size - 6], radius=54, fill=(60, 120, 230, 255))
    # 上半部一层浅色高光，别让纯色块看起来像"没加载完"
    d.rounded_rectangle([6, 6, size - 6, 118], radius=54, fill=(76, 141, 255, 255))
    d.rectangle([6, 70, size - 6, 118], fill=(76, 141, 255, 255))

    text = "QQ"
    font = None
    for name in ("arialbd.ttf", "arial.ttf", "segoeuib.ttf"):
        try:
            font = ImageFont.truetype(name, 118)
            break
        except Exception:  # noqa: BLE001
            continue
    if font is None:
        font = ImageFont.load_default()
    box = d.textbbox((0, 0), text, font=font)
    d.text(((size - (box[2] - box[0])) / 2 - box[0],
            (size - (box[3] - box[1])) / 2 - box[1] + 6),
           text, font=font, fill=(255, 255, 255, 255))

    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, format="ICO",
             sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    log(f"   图标 {path.name}（{path.stat().st_size // 1024} KB，7 个尺寸）")


# ---------- 数据快照 ----------

def snapshot_db(src: Path, dst: Path) -> tuple[int, int]:
    """一致性快照 + 顺手瘦身，返回 (原大小, 快照大小)。

    ⚠️ **不能直接复制 `.db`**：服务在跑的时候（WAL / 回滚日志还没落盘）复制出来的
    文件可能少几个事务，甚至打不开。`VACUUM INTO` 走的是读事务，拿到的一定自洽，
    而且顺带把碎片收拾了 —— 51 MB 的库通常能瘦掉一截。
    ⚠️ 目标文件**必须不存在**，`VACUUM INTO` 不会覆盖已有的。
    """
    dst.unlink(missing_ok=True)
    uri = f"file:{src.as_posix()}?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=30)
    try:
        con.execute("VACUUM INTO ?", (str(dst),))
    finally:
        con.close()
    return src.stat().st_size, dst.stat().st_size


def build_payload(*, with_data: bool, src: Path = ROOT) -> Path | None:
    """组 `payload.zip`（装的时候原样解到安装目录）。

    `src` = 从哪儿取数据。**默认仓库，但 A 方案之后真相在安装目录**
    （计划任务跑的是安装目录的 exe，仓库的 `data/` 只用于开发）——
    所以换机器要备份时请显式给 `--data-from <安装目录>`，否则打出来的是
    一份冻在某个时间点的旧库，装上去比没有更糟。
    """
    if not with_data:
        log("· 跳过数据（--no-data）：这次只带程序")
        return None

    stage = BUILD / "payload"
    if stage.exists():
        shutil.rmtree(stage)
    (stage / "config").mkdir(parents=True, exist_ok=True)
    (stage / "data").mkdir(parents=True, exist_ok=True)
    (stage / "tokens").mkdir(parents=True, exist_ok=True)

    env = src / ".env"
    if not env.is_file():
        raise SystemExit(f"⛔ 找不到 {env} —— 没有配置的安装包装出来是空壳，先确认 .env 在")
    shutil.copy2(env, stage / ".env")
    log(f"   .env            {env.stat().st_size // 1024} KB")

    got = 0
    for name in CONFIG_FILES:
        f = src / "config" / name
        if f.is_file():
            shutil.copy2(f, stage / "config" / name)
            got += 1
    log(f"   config/*.json   {got}/{len(CONFIG_FILES)} 个")

    db = src / "data" / "qqdrive.db"
    if db.is_file():
        old, new = snapshot_db(db, stage / "data" / "qqdrive.db")
        log(f"   data/qqdrive.db {old // 1024 // 1024} MB → 快照 {new // 1024 // 1024} MB")
    else:
        log("   ⚠️ 没有 data/qqdrive.db —— 安装后是空库")

    # 历史日报（`DAILY_REPORT_DIR`，界面「轮次表」读的就是它）。
    # ⚠️ 真正喂「轮次表」的是 `run.log`（几十万字），日报 `.md` 只有几百字节
    #    —— 只带 .md 会让轮次表显示 0 行（已验证踩过）。
    # ⚠️ `data/` 下别的东西**不要带**：那些是调试产物（`_preview_full.png`、
    #    `_qq_login_qr.png`、`platform.db`、各种 csv），装了只是垃圾。
    #    程序真正用到的只有 `data/qqdrive.db` 和 `data/daily/`。
    daily_src = src / "data" / "daily"
    reports = sorted(daily_src.rglob("*.md"))
    run_log = daily_src / "run.log"
    if run_log.is_file():
        reports.append(run_log)
    rbytes = sum(p.stat().st_size for p in reports)
    for p in reports:
        dst = stage / "data" / "daily" / p.relative_to(daily_src)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, dst)
    log(f"   data/daily/     {len(reports)} 个文件（含 run.log），{rbytes // 1024} KB")

    # token 是发帖号的凭据，动它之前先数一数；只复制，绝不读内容
    tokens = sorted(Path.home().glob(".qqdrive/token*"))
    for t in tokens:
        if t.is_file():
            shutil.copy2(t, stage / "tokens" / t.name)
    log(f"   tokens/         {len(tokens)} 个凭据文件")

    out = BUILD / "payload.zip"
    out.unlink(missing_ok=True)
    files = sorted(p for p in stage.rglob("*") if p.is_file())
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for p in files:
            z.write(p, p.relative_to(stage).as_posix())
    log(f"   数据包 {out.name}：{len(files)} 个文件，{out.stat().st_size // 1024 // 1024} MB")
    shutil.rmtree(stage, ignore_errors=True)
    return out


# ---------- 打包 ----------

def build_setup(*, with_data: bool, src: Path = ROOT) -> Path:
    if not PYI.exists():
        raise SystemExit(f"⛔ 找不到 {PYI}\n   先建环境：python -m venv .venv-setup && "
                         f".venv-setup/Scripts/pip install pyinstaller pillow")
    src_exe = DIST / APP_EXE
    if not src_exe.is_file():
        raise SystemExit(f"⛔ 找不到 {src_exe} —— 先跑 tools/build_app.py")

    BUILD.mkdir(parents=True, exist_ok=True)
    app_dir = BUILD / "app"
    if app_dir.exists():
        shutil.rmtree(app_dir)
    app_dir.mkdir(parents=True)
    shutil.copy2(src_exe, app_dir / APP_EXE)
    log(f"· 程序 {APP_EXE}（{src_exe.stat().st_size // 1024 // 1024} MB）")

    ico = BUILD / "app.ico"
    # 仓库里已经有正式图标（`assets/app.ico`，build_app 打运营台时也用它）——
    # 直接用，保证 exe 图标和快捷方式图标是同一个；没有才临时画一个。
    preset = ROOT / "assets" / "app.ico"
    if preset.is_file():
        ico.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(preset, ico)
        log(f"   图标 {ico.name}（沿用 assets/app.ico，{ico.stat().st_size // 1024} KB）")
    else:
        make_icon(ico)
    if ico.is_file():
        shutil.copy2(ico, app_dir / "app.ico")

    log("· 组数据包")
    payload = build_payload(with_data=with_data, src=src)

    # ⚠️ 不加 `--clean`：它会去批量删 `build/installer/work` 里的临时文件，
    #    文件一多就被沙箱的"批量删除闸"拦下来，报成"PyInstaller 失败"（其实没开始打包）。
    #    `--noconfirm` 已经够用：每次都会重写 spec 并按需重分析。
    cmd = [str(PYI), "--noconfirm", "--onefile", "--windowed",
           "--name", SETUP_NAME,
           "--add-data", f"{app_dir}{os.pathsep}app"]
    if payload is not None:
        cmd += ["--add-data", f"{payload}{os.pathsep}."]
    if ico.is_file():
        cmd += ["--icon", str(ico)]
    cmd += ["--distpath", str(DIST),
            "--workpath", str(BUILD / "work"),
            "--specpath", str(BUILD),
            str(ROOT / "tools" / "installer_setup.py")]

    log("· PyInstaller 打包中（约 40 秒）…")
    t0 = time.time()
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        tail = "\n".join((r.stdout or "").splitlines()[-15:]
                         + (r.stderr or "").splitlines()[-15:])
        raise SystemExit(f"⛔ PyInstaller 失败：\n{tail}")

    out = DIST / f"{SETUP_NAME}.exe"
    if not out.is_file():
        raise SystemExit("⛔ 打包成功但没找到产物")
    log(f"· 完成，用时 {time.time() - t0:.0f}s")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="打 QQ频道运营台 的安装包")
    ap.add_argument("--no-data", action="store_true",
                    help="不含数据/凭据（发给别人用这个）")
    ap.add_argument("--desktop", action="store_true", help="顺手复制到桌面")
    ap.add_argument("--data-from", default="", metavar="DIR",
                    help="从哪个目录取 .env/config/data（默认仓库；"
                         "A 方案之后真相在安装目录，备份请指定它）")
    args = ap.parse_args()

    src = Path(args.data_from).expanduser().resolve() if args.data_from else ROOT
    if args.data_from:
        if not src.is_dir():
            raise SystemExit(f"⛔ --data-from 指向的目录不存在：{src}")
        log(f"· 数据源 {src}")

    out = build_setup(with_data=not args.no_data, src=src)
    size = out.stat().st_size
    sha = hashlib.sha256(out.read_bytes()).hexdigest()

    log("")
    log(f"✅ {out}")
    log(f"   {size / 1024 / 1024:.1f} MB · sha256 {sha[:16]}")
    if args.no_data:
        log("   不含数据：装出来是空库，首次运行自己生成 .env / data/")
    else:
        log("   ⚠️ 含个人数据（网盘 cookie / 发帖号 token）—— 只给自己换机器或备份用")

    if args.desktop:
        desk = Path(os.environ.get("USERPROFILE", "")) / "Desktop"
        try:
            desk = Path(subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "[Environment]::GetFolderPath('Desktop')"],
                capture_output=True, text=True, timeout=30).stdout.strip() or desk)
        except Exception:  # noqa: BLE001
            pass
        dst = desk / out.name
        shutil.copy2(out, dst)
        log(f"   已复制到桌面：{dst}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
