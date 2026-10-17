"""QQ频道运营台 的安装向导（tkinter，由 `tools/make_installer.py` 打成单文件 exe）。

为什么自己做安装包，而不是装一套 Inno Setup / NSIS：
  这台机器上两者都没有，而"要装的东西"其实只有三样 ——
  运营台 exe、配置（`.env` / `config/`）、数据库（`data/`）。
  标准库 + tkinter 完全做得下来，还避开第三方工具的许可、体积和下载。

三条设计纪律（都是踩过坑换来的）：

  · **装到用户目录**（`%LOCALAPPDATA%\\QQ频道运营台`），不碰 Program Files。
    写 Program Files 要 UAC 提升，而我们的 exe 没有带 requireAdministrator 清单 ——
    那会变成"双击没反应"。绿色软件本来也不该要管理员权限。
  · **覆盖安装不动用户数据**：只有勾了「导入现有数据」才解压 `.env`/`config`/`data`，
    否则只替换 exe。否则升级一次就把发帖记录和号池清空。
  · **快捷方式用 PowerShell 建**（`WScript.Shell`）。路径里有中文，
    直接把中文塞进 `-Command` 参数会被命令行编码搞坏，所以先落一个
    UTF-8 BOM 的 .ps1 再 `-File` 执行 —— BOM 是让 PowerShell 5.1 正确读中文的关键。
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import traceback
import zipfile
from pathlib import Path
from typing import Any

APP_NAME = "QQ频道运营台"
APP_EXE = "QQ频道运营台.exe"
VERSION = "2026.10.17"
PUBLISHER = "zhou031208n"
#: 注册表里卸载项的键名（ASCII，别用中文 —— 免得 reg 命令在某些代码页下出问题）
UNINSTALL_KEY = "QQChannelConsole"

#: 数据部分的说明（勾选框下面那行小字）
DATA_HINT = ("含：3 个发帖号的登录凭据、84 个投放频道、历史发帖与存活记录、网盘 cookie。\n"
             "只给自己换机器 / 备份时勾着；这份安装包如果要发给别人，务必取消勾选。")


# ---------- 资源定位 ----------

def res(rel: str) -> Path:
    """打包后的资源路径（onefile 解包在 `sys._MEIPASS`）。"""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return Path(base) / rel
    return Path(__file__).resolve().parent / rel


def default_target() -> Path:
    """默认装到用户目录 —— 不需要管理员权限。"""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / APP_NAME


# ---------- 快捷方式（PowerShell 落脚本再执行） ----------

_PS_SHORTCUT = """\
$ErrorActionPreference = 'Stop'
$sh = New-Object -ComObject WScript.Shell
$s = $sh.CreateShortcut({lnk})
$s.TargetPath = {target}
$s.WorkingDirectory = {workdir}
$s.Description = {desc}
$s.IconLocation = {icon}
$s.Save()
"""


def make_shortcut(lnk: Path, target: Path, workdir: Path, desc: str,
                  icon: Path | None = None) -> None:
    """在 `lnk` 建一个指向 `target` 的快捷方式。

    ⚠️ 不能把中文路径塞进 `powershell -Command "..."`：Windows 命令行在
    ANSI 代码页与 UTF-8 之间来回转，中文会被拆坏。落一个 UTF-8 **BOM** 的
    临时 .ps1 再 `-File` 跑，PowerShell 5.1 才会按 UTF-8 读。
    """
    lnk.parent.mkdir(parents=True, exist_ok=True)

    def q(p: Path | str) -> str:
        return "'" + str(p).replace("'", "''") + "'"

    body = _PS_SHORTCUT.format(lnk=q(lnk), target=q(target), workdir=q(workdir),
                               desc=q(desc), icon=q(f"{icon or target},0"))
    fd, tmp = tempfile.mkstemp(suffix=".ps1")
    os.close(fd)
    p = Path(tmp)
    try:
        p.write_bytes(b"\xef\xbb\xbf" + body.encode("utf-8"))
        cmd = ["powershell", "-NoProfile", "-NonInteractive",
               "-ExecutionPolicy", "Bypass", "-File", str(p)]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60,
                           creationflags=flags)
        if r.returncode != 0 or not lnk.exists():
            raise RuntimeError((r.stderr or r.stdout or "powershell 退出码非 0").strip()[:300])
    finally:
        p.unlink(missing_ok=True)


# ---------- 卸载器 ----------

_UNINSTALL_PS = r"""#Requires -Version 5.1
$ErrorActionPreference = 'Continue'
$root = $PSScriptRoot
$exe = Join-Path $root 'QQ频道运营台.exe'

Write-Host ''
Write-Host '正在清理快捷方式与注册表项…' -ForegroundColor Cyan
$sh = New-Object -ComObject WScript.Shell
foreach ($dir in @([Environment]::GetFolderPath('Desktop'),
                   (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs'))) {
    if (-not (Test-Path $dir)) { continue }
    Get-ChildItem $dir -Filter *.lnk -Recurse -ErrorAction SilentlyContinue | ForEach-Object {
        try {
            if ($sh.CreateShortcut($_.FullName).TargetPath -eq $exe) {
                Remove-Item $_.FullName -Force -ErrorAction SilentlyContinue
                Write-Host ('  已删快捷方式 ' + $_.Name)
            }
        } catch { }
    }
}
$key = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\QQChannelConsole'
if (Test-Path $key) { Remove-Item $key -Recurse -Force -ErrorAction SilentlyContinue }

Write-Host ''
Write-Host ('程序目录：' + $root)
$ans = Read-Host '数据（发帖记录 / 投放池 / 配置 / 号池）也一起删掉吗？[y/N]'
if ($ans -match '^[Yy]') {
    Write-Host '2 秒后删除整个目录…' -ForegroundColor Yellow
    Start-Process -WindowStyle Hidden -FilePath 'cmd.exe' -ArgumentList @(
        '/c', ('timeout /t 2 >nul & rmdir /s /q "' + $root + '"'))
    exit
}
# 只删程序，留下 data / config / .env
Get-ChildItem $root -Force | Where-Object {
    $_.Name -notin @('data', 'config', '.env', '.env.bak', 'uninstall.bat', 'uninstall.ps1')
} | ForEach-Object {
    Remove-Item $_.FullName -Recurse -Force -ErrorAction SilentlyContinue
}
Write-Host ''
Write-Host '已卸载程序，数据保留在：' -ForegroundColor Green
Write-Host ('  ' + $root)
Write-Host '（想彻底清掉就手动删掉这个目录）'
Start-Sleep -Seconds 2
"""

_UNINSTALL_BAT = """@echo off
rem Keep this file pure ASCII: cmd reads .bat with the OEM code page.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0uninstall.ps1"
"""


def write_uninstaller(root: Path, target_exe: Path) -> None:
    """落卸载脚本 + 注册表项（控制面板「应用和功能」里能看到）。"""
    ps = root / "uninstall.ps1"
    ps.write_bytes(b"\xef\xbb\xbf" + _UNINSTALL_PS.replace("\r\n", "\n")
                   .replace("\n", "\r\n").encode("utf-8"))
    bat = root / "uninstall.bat"
    bat.write_bytes(_UNINSTALL_BAT.replace("\r\n", "\n").replace("\n", "\r\n").encode("ascii"))

    try:
        import winreg

        key = rf"Software\Microsoft\Windows\CurrentVersion\Uninstall\{UNINSTALL_KEY}"
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key) as k:
            def put(name: str, val: str) -> None:
                winreg.SetValueEx(k, name, 0, winreg.REG_SZ, val)

            put("DisplayName", f"{APP_NAME}")
            put("DisplayVersion", VERSION)
            put("Publisher", PUBLISHER)
            put("InstallLocation", str(root))
            put("DisplayIcon", f"{target_exe},0")
            put("UninstallString", f'"{root / "uninstall.bat"}"')
            put("QuietUninstallString", f'"{root / "uninstall.bat"}"')
            winreg.SetValueEx(k, "NoModify", 0, winreg.REG_DWORD, 1)
            winreg.SetValueEx(k, "NoRepair", 0, winreg.REG_DWORD, 1)
            size_kb = int(sum(f.stat().st_size for f in root.rglob("*") if f.is_file()) / 1024)
            winreg.SetValueEx(k, "EstimatedSize", 0, winreg.REG_DWORD, max(size_kb, 1))
    except Exception:  # noqa: BLE001 —— 注册表写不进去不影响卸载脚本本身可用
        pass


# ---------- 安装本体 ----------

def _copy_exe(src: Path, dst: Path) -> None:
    """复制 exe；正被占用时给一句人话，而不是 WinError 32。

    ⚠️ 不预先查 `tasklist`：exe 名是中文，`/FI IMAGENAME eq …` 在命令行编码
    来回转的过程中经常匹配不上，结果"以为没在跑"。直接复制、接住
    PermissionError 更可靠 —— 正在运行的 exe 是**文件本身被锁**。
    """
    try:
        shutil.copy2(src, dst)
    except PermissionError as exc:
        raise RuntimeError(
            "运营台正在运行 —— 先关掉那个黑色控制台窗口（关窗口＝停服务），再点一次安装") from exc
    except OSError as exc:
        raise RuntimeError(f"复制程序失败：{exc}") from exc


def install(target: Path, *, with_data: bool, desktop: bool, startmenu: bool,
            report) -> dict[str, Any]:
    """把程序（可选地连数据）装到 `target`，返回一句话摘要。

    `report(pct, text)` 会被后台线程高频调用，实现方要保证它能安全地切回 UI 线程。
    """
    src_exe = res(f"app/{APP_EXE}")
    if not src_exe.is_file():
        raise RuntimeError(f"安装包不完整：找不到 {APP_EXE}")

    target = target.expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)
    dst_exe = target / APP_EXE

    report(3, "复制程序…")
    _copy_exe(src_exe, dst_exe)
    # 图标单独带一份：运营台 exe 里没嵌图标，快捷方式要好看就指到这个 .ico
    icon_src = res("app/app.ico")
    icon_dst = target / "app.ico"
    if icon_src.is_file():
        try:
            shutil.copy2(icon_src, icon_dst)
        except OSError:
            icon_dst = None
    else:
        icon_dst = None

    info: dict[str, Any] = {"target": str(target), "data": False, "tokens": 0}
    if with_data:
        payload = res("payload.zip")
        if not payload.is_file():
            raise RuntimeError("安装包不完整：找不到数据包 payload.zip")
        # ⚠️ 覆盖安装时 `.env` 必须能覆盖旧的（否则改了配置却装不进去），
        #    所以这里一律同名覆盖；但**只碰这三个固定的东西**
        #    （.env / config/ / data/），用户自己往里放的文件不动。
        with zipfile.ZipFile(payload) as z:
            names = [n for n in z.namelist() if not n.endswith("/")]
            bad = [n for n in names if ".." in n.replace("\\", "/").split("/")]
            if bad:
                raise RuntimeError(f"数据包里有非法路径：{bad[0]}")
            tokens = [n for n in names if n.startswith("tokens/")]
            others = [n for n in names if not n.startswith("tokens/")]
            for i, n in enumerate(others, 1):
                report(3 + int(70 * i / max(len(others), 1)), f"导入数据… {n}")
                z.extract(n, target)
            # token 落到 ~/.qqdrive/：号池文件里写的是这个绝对路径，
            # 换机器时不用改任何配置；已存在的不覆盖（可能比包里的新）。
            home = Path.home() / ".qqdrive"
            home.mkdir(parents=True, exist_ok=True)
            for n in tokens:
                dst = home / Path(n).name
                if not dst.exists():
                    report(76, f"导入凭据… {dst.name}")
                    with z.open(n) as f, dst.open("wb") as out:
                        shutil.copyfileobj(f, out)
                    info["tokens"] += 1
        info["data"] = True

    report(80, "写卸载信息…")
    write_uninstaller(target, dst_exe)

    shorts = []
    if desktop:
        report(86, "创建桌面快捷方式…")
        try:
            desk = Path(subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "[Environment]::GetFolderPath('Desktop')"],
                capture_output=True, text=True, timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
            ).stdout.strip() or (Path.home() / "Desktop"))
            make_shortcut(desk / f"{APP_NAME}.lnk", dst_exe, target, APP_NAME, icon=icon_dst)
            shorts.append(str(desk / f"{APP_NAME}.lnk"))
        except Exception as exc:  # noqa: BLE001 —— 快捷方式失败不该毁掉整个安装
            info["shortcut_error"] = f"{type(exc).__name__}: {exc}"

    if startmenu:
        report(92, "创建开始菜单项…")
        try:
            sm = (Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows"
                  / "Start Menu" / "Programs" / APP_NAME)
            make_shortcut(sm / f"{APP_NAME}.lnk", dst_exe, target, APP_NAME, icon=icon_dst)
            shorts.append(str(sm / f"{APP_NAME}.lnk"))
            try:
                make_shortcut(sm / "卸载.lnk", target / "uninstall.bat", target, "卸载")
            except Exception:  # noqa: BLE001
                pass
        except Exception as exc:  # noqa: BLE001
            info["startmenu_error"] = f"{type(exc).__name__}: {exc}"

    info["shortcuts"] = shorts
    report(100, "完成")
    return info


def launch(target: Path) -> None:
    """装完直接打开（不等待它退出）。"""
    exe = target / APP_EXE
    subprocess.Popen([str(exe)], cwd=str(target), close_fds=True)


# ---------- 界面 ----------

def run_gui() -> int:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title(f"{APP_NAME} 安装")
    root.geometry("620x480")
    root.minsize(560, 440)
    root.configure(bg="#0e1116")
    try:  # 标题栏/任务栏图标；.ico 缺失不该影响安装
        ico = res("app/app.ico")
        if ico.is_file():
            root.iconbitmap(default=str(ico))
    except Exception:  # noqa: BLE001
        pass

    fg, dim, acc = "#e6e9ef", "#8b95a5", "#4c8dff"
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except Exception:  # noqa: BLE001
        pass
    style.configure("TProgressbar", background=acc, troughcolor="#1c212a", borderwidth=0)

    tk.Label(root, text=APP_NAME, bg="#0e1116", fg=fg,
             font=("Microsoft YaHei", 15, "bold")).pack(anchor="w", padx=22, pady=(18, 2))
    tk.Label(root, text=f"版本 {VERSION} · 本地运行，只绑 127.0.0.1 · 不需要管理员权限",
             bg="#0e1116", fg=dim, font=("Microsoft YaHei", 9)).pack(anchor="w", padx=22)

    box = tk.Frame(root, bg="#161a21", highlightbackground="#262d38", highlightthickness=1)
    box.pack(fill="both", expand=True, padx=22, pady=14)

    tk.Label(box, text="安装到", bg="#161a21", fg=dim,
             font=("Microsoft YaHei", 9)).pack(anchor="w", padx=14, pady=(12, 3))
    row = tk.Frame(box, bg="#161a21")
    row.pack(fill="x", padx=14)
    var_dir = tk.StringVar(value=str(default_target()))
    ent = tk.Entry(row, textvariable=var_dir, bg="#12161d", fg=fg, insertbackground=fg,
                   relief="flat", highlightbackground="#262d38", highlightcolor=acc,
                   highlightthickness=1, font=("Consolas", 9))
    ent.pack(side="left", fill="x", expand=True, ipady=5)

    def browse() -> None:
        d = filedialog.askdirectory(title="选择安装目录", initialdir=str(default_target().parent))
        if d:
            var_dir.set(str(Path(d) / APP_NAME) if Path(d).name != APP_NAME else d)

    tk.Button(row, text="浏览…", command=browse, bg="#1c212a", fg=fg, relief="flat",
              activebackground="#222834", activeforeground=fg, padx=10,
              font=("Microsoft YaHei", 9)).pack(side="left", padx=(8, 0))

    var_data = tk.BooleanVar(value=True)
    var_desk = tk.BooleanVar(value=True)
    var_menu = tk.BooleanVar(value=True)

    tk.Checkbutton(box, text="导入我现有的数据（号池 / 投放池 / 发帖记录 / 配置）",
                   variable=var_data, bg="#161a21", fg=fg, selectcolor="#12161d",
                   activebackground="#161a21", activeforeground=acc,
                   font=("Microsoft YaHei", 9), anchor="w",
                   relief="flat", highlightthickness=0).pack(anchor="w", padx=12, pady=(14, 0))
    tk.Label(box, text=DATA_HINT, bg="#161a21", fg="#f2b544",
             font=("Microsoft YaHei", 8), justify="left").pack(anchor="w", padx=32)

    for var, text in ((var_desk, "在桌面创建快捷方式"),
                      (var_menu, "在开始菜单创建项（含「卸载」）")):
        tk.Checkbutton(box, text=text, variable=var, bg="#161a21", fg=fg,
                       selectcolor="#12161d", activebackground="#161a21",
                       activeforeground=acc, font=("Microsoft YaHei", 9), anchor="w",
                       relief="flat", highlightthickness=0).pack(anchor="w", padx=12, pady=(8, 0))

    bar = ttk.Progressbar(root, mode="determinate", maximum=100)
    bar.pack(fill="x", padx=22, pady=(0, 4))
    lbl = tk.Label(root, text="", bg="#0e1116", fg=dim, anchor="w",
                   font=("Microsoft YaHei", 9))
    lbl.pack(fill="x", padx=22)

    btns = tk.Frame(root, bg="#0e1116")
    btns.pack(fill="x", padx=22, pady=(10, 16))
    btn_install = tk.Button(btns, text="安装", bg=acc, fg="white", relief="flat",
                            activebackground="#3c78e6", activeforeground="white",
                            font=("Microsoft YaHei", 10, "bold"), padx=22, pady=5)
    btn_install.pack(side="right")
    btn_quit = tk.Button(btns, text="退出", bg="#1c212a", fg=fg, relief="flat",
                         activebackground="#222834", activeforeground=fg,
                         font=("Microsoft YaHei", 9), padx=14, pady=5,
                         command=root.destroy)
    btn_quit.pack(side="right", padx=(0, 8))

    q: queue.Queue = queue.Queue()
    state = {"busy": False}

    def report(pct: int, text: str) -> None:
        q.put(("progress", (pct, text)))

    def pump() -> None:
        try:
            while True:
                kind, payload = q.get_nowait()
                if kind == "progress":
                    pct, text = payload
                    bar["value"] = pct
                    lbl.config(text=text)
                elif kind == "done":
                    _finish(payload)
                elif kind == "error":
                    _fail(payload)
        except queue.Empty:
            pass
        except Exception:  # noqa: BLE001 —— 窗口已销毁时别再抛
            return
        root.after(80, pump)

    def _finish(info: dict) -> None:
        state["busy"] = False
        btn_install.config(state="normal", text="安装")
        target = Path(info["target"])
        lines = [f"已安装到：{info['target']}"]
        if info.get("data"):
            lines.append("已导入现有数据（号池 / 投放池 / 发帖记录 / 配置）")
            if info.get("tokens"):
                lines.append(f"已导入 {info['tokens']} 个凭据文件到 ~/.qqdrive/（已存在的不覆盖）")
        else:
            lines.append("未导入数据：首次运行会自动生成 .env 与 data/，界面是空库")
        if info.get("shortcut_error"):
            lines.append(f"⚠️ 桌面快捷方式没建成：{info['shortcut_error']}")
        if info.get("startmenu_error"):
            lines.append(f"⚠️ 开始菜单项没建成：{info['startmenu_error']}")
        lines.append("")
        lines.append("现在打开吗？")
        if messagebox.askyesno("安装完成", "\n".join(lines)):
            try:
                launch(target)
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("打不开", f"{type(exc).__name__}: {exc}")
        root.destroy()

    def _fail(msg: str) -> None:
        state["busy"] = False
        btn_install.config(state="normal", text="重试")
        bar["value"] = 0
        lbl.config(text="")
        messagebox.showerror("安装失败", msg)

    def on_install() -> None:
        raw = var_dir.get().strip().strip('"')
        if not raw:
            messagebox.showwarning("请填目录", "安装目录不能为空")
            return
        target = Path(raw)
        if var_data.get():
            ok = messagebox.askokcancel(
                "确认导入个人数据",
                "这份安装包里带着你本机的真实数据：\n"
                "  · 3 个发帖号的登录凭据（token）\n"
                "  · 网盘 cookie、频道白名单、84 个投放频道\n"
                "  · 历史发帖与存活记录\n\n"
                "只应该给自己换机器或备份时用。\n"
                "如果这份安装包要发给别人，请点「取消」，\n"
                "然后取消勾选「导入我现有的数据」再装。")
            if not ok:
                return
        state["busy"] = True
        btn_install.config(state="disabled", text="安装中…")
        lbl.config(text="准备中…")
        bar["value"] = 0

        def work() -> None:
            try:
                info = install(target, with_data=bool(var_data.get()),
                               desktop=bool(var_desk.get()),
                               startmenu=bool(var_menu.get()), report=report)
                q.put(("done", info))
            except Exception as exc:  # noqa: BLE001
                q.put(("error", f"{type(exc).__name__}: {exc}\n\n{traceback.format_exc(limit=4)}"))

        threading.Thread(target=work, name="installer", daemon=True).start()

    btn_install.config(command=on_install)
    pump()
    root.mainloop()
    return 0


def _emit(obj: dict) -> None:
    """静默模式的回执：打印 + 落一个 JSON 文件。

    ⚠️ `--windowed` 打包后 **`sys.stdout` 是 `None`**，`print()` 会抛
    `AttributeError: 'NoneType' object has no attribute 'write'` —— 静默安装
    跑完却没有回执。所以打印要包起来，真正的回执走文件（`--json` 指定，
    默认落到临时目录）。
    """
    txt = json.dumps(obj, ensure_ascii=False)
    try:
        print(txt, flush=True)
    except Exception:  # noqa: BLE001
        pass
    try:
        out = _json_out()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(txt, encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _json_out() -> Path:
    try:
        i = sys.argv.index("--json")
        return Path(sys.argv[i + 1]).expanduser()
    except (ValueError, IndexError):
        return Path(tempfile.gettempdir()) / f"{APP_NAME}-install.json"


def main() -> int:
    if "--install" in sys.argv:
        # 静默装（给自动化/测试用）：--install <dir> [--no-data] [--quiet] [--json <path>]
        i = sys.argv.index("--install")
        target = Path(sys.argv[i + 1]) if len(sys.argv) > i + 1 else default_target()
        with_data = "--no-data" not in sys.argv
        silent = "--quiet" in sys.argv
        try:
            info = install(target, with_data=with_data, desktop=not silent,
                           startmenu=False, report=lambda p, t: None)
        except Exception as exc:  # noqa: BLE001 —— 静默模式必须留痕，不能悄悄退出
            _emit({"error": f"{type(exc).__name__}: {exc}",
                   "traceback": traceback.format_exc(limit=6)})
            return 1
        _emit(info)
        return 0
    try:
        return run_gui()
    except Exception:  # noqa: BLE001 —— --windowed 下没有控制台，异常必须弹出来
        detail = traceback.format_exc(limit=8)
        try:
            import tkinter.messagebox as mb
            mb.showerror("安装程序启动失败", detail)
        except Exception:  # noqa: BLE001
            pass
        return 1


if __name__ == "__main__":
    sys.exit(main())
