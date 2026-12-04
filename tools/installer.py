# -*- coding: utf-8 -*-
"""网盘资源矩阵系统 —— 安装器(把主程序装成"软件",不是扔个 exe 在桌面)。

★★ 2026-12-03 起【已废弃,勿再用于客户包】
   本安装器装的是 desktop_launcher.py 那层"薄壳",它写死开发机路径
   D:\\code\\zidongfatieyanghao;客户机没有这个目录,装完双击就是
   「找不到项目目录」。客户安装包改用 tools/build_pc_installer.py
   (portable_installer.py + 整包 payload,自包含、不依赖任何开发机路径)。

## 装什么、装到哪

- 主程序本体(**启动器 exe**) → `%LOCALAPPDATA%\\Programs\\矩阵控制台\\`
- 桌面快捷方式 + 开始菜单快捷方式
- 卸载项(HKCU 的 Uninstall 键,设置→应用 里能看到)+ 装目录里的 `卸载.cmd`

装到用户目录而不是 `Program Files`:不需要管理员权限、不弹 UAC,
装和卸都不提权。

## 主程序本体是"薄壳"

真正干活的是项目目录 `D:\\code\\zidongfatieyanghao` 里的服务(venv 里跑)。
装出来的快捷方式只是把这层壳放到固定位置 —— **项目目录不能删、不能挪**,
挪了要重新打包(见 `tools/build_installer.cmd` 顶部说明)。

## 怎么打包这个安装器

`tools/build_installer.cmd`(会先打主程序,再把主程序作为 payload 打进本文件)。

## 命令行

- `安装包.exe`            → 图形界面
- `安装包.exe --silent`   → 静默安装(给自动化/验证用),成功 exit 0
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import winreg
from pathlib import Path

APP_NAME = "矩阵控制台"
APP_DISPLAY = "网盘资源矩阵系统"
EXE_NAME = f"{APP_NAME}.exe"
#: 注册表卸载项(和开始菜单同名,设置→应用 里显示的就是 APP_DISPLAY)
UNINSTALL_KEY = rf"Software\Microsoft\Windows\CurrentVersion\Uninstall\{APP_NAME}"
#: 安装/卸载时要先关掉的进程(就是这个 exe 的进程名)
IMAGE_NAME = EXE_NAME


def install_dir() -> Path:
    return Path(os.environ["LOCALAPPDATA"]) / "Programs" / APP_NAME


def payload_exe() -> Path:
    """安装器里带的主程序。PyInstaller onefile 会把 --add-data 解到 _MEIPASS。"""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / "payload" / EXE_NAME


def desktop_dir() -> Path:
    """真实桌面。★ 本机桌面被重定向到 D:\\Desktop(注册表 User Shell Folders),
    `%USERPROFILE%\\Desktop` 是个没人看的旧目录 —— 写死必错。"""
    try:
        with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer"
                r"\User Shell Folders") as k:
            raw, _ = winreg.QueryValueEx(k, "Desktop")
        p = Path(os.path.expandvars(raw))
        if p.is_dir():
            return p
    except OSError:
        pass
    home = Path.home() / "Desktop"
    return home if home.is_dir() else Path(os.environ.get("USERPROFILE", "."))


def start_menu_dir() -> Path:
    return (Path(os.environ["APPDATA"]) / "Microsoft" / "Windows"
            / "Start Menu" / "Programs")


def _ps_quote(p: Path | str) -> str:
    """PowerShell 单引号字面量里的转义(单引号写两遍)。"""
    return str(p).replace("'", "''")


def make_shortcut(lnk: Path, target: Path, workdir: Path) -> None:
    """建一个 .lnk。用 WScript.Shell —— 不依赖 pywin32。

    ★ .ps1 必须写 **utf-8-sig**(带 BOM):PowerShell 5.1 读无 BOM 的脚本按
    系统 ANSI(cp936)解,中文路径会乱码。
    """
    script = (
        "$W = New-Object -ComObject WScript.Shell\n"
        f"$s = $W.CreateShortcut('{_ps_quote(lnk)}')\n"
        f"$s.TargetPath = '{_ps_quote(target)}'\n"
        f"$s.WorkingDirectory = '{_ps_quote(workdir)}'\n"
        f"$s.IconLocation = '{_ps_quote(target)},0'\n"
        f"$s.Description = '{_ps_quote(APP_DISPLAY)}'\n"
        "$s.Save()\n"
    )
    with tempfile.NamedTemporaryFile("w", suffix=".ps1", delete=False,
                                     encoding="utf-8-sig") as f:
        f.write(script)
        ps1 = f.name
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", ps1],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if r.returncode != 0:
            raise OSError(f"建快捷方式失败({lnk.name}):{r.stderr.strip()[:200]}")
    finally:
        try:
            os.unlink(ps1)
        except OSError:
            pass


def app_running() -> bool:
    """主程序是否在跑(要装就得先关 —— 强杀会留下孤儿服务进程)。"""
    try:
        r = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {IMAGE_NAME}", "/NH"],
                           capture_output=True, text=True, encoding="gbk",
                           errors="replace",
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError:
        return False
    return IMAGE_NAME.lower() in (r.stdout or "").lower()


def _write_uninstall_cmd(target: Path) -> Path:
    """卸载脚本:删快捷方式 + 删注册表 + 自删目录。

    ★ 快捷方式的实际落地路径在**安装时**才知道(桌面可能被重定向),
      所以这里把路径写死在脚本里,不在卸载时再猜。
    """
    lnks = [desktop_dir() / f"{APP_NAME}.lnk",
            start_menu_dir() / f"{APP_NAME}.lnk"]
    lines = [
        "@echo off",
        "chcp 65001 >nul",
        f'taskkill /IM "{IMAGE_NAME}" /F >nul 2>&1',
        *[f'del "{p}" >nul 2>&1' for p in lnks],
        f'reg delete "HKCU\\{UNINSTALL_KEY}" /f >nul 2>&1',
        # 自删:cmd 正在占用自己的目录,延迟 1 秒在后台删
        'start "" /b cmd /c "timeout /t 1 >nul & rmdir /s /q \\"%~dp0\\""',
    ]
    path = target / "卸载.cmd"
    path.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
    return path


def _write_registry(target: Path, uninstall_cmd: Path) -> None:
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY) as k:
        vals = {
            "DisplayName": APP_DISPLAY,
            "DisplayVersion": "1.0.0",
            "Publisher": "本机自用",
            "InstallLocation": str(target),
            "DisplayIcon": str(target / EXE_NAME),
            "UninstallString": str(uninstall_cmd),
            "NoModify": 1,
            "NoRepair": 1,
        }
        for name, v in vals.items():
            winreg.SetValueEx(k, name, 0,
                              winreg.REG_DWORD if isinstance(v, int)
                              else winreg.REG_SZ, v)


def install(log=print) -> Path:
    """装。返回安装目录。抛 OSError 表示装不了(给的是人话)。"""
    src = payload_exe()
    if not src.exists():
        raise OSError(f"安装包损坏:找不到主程序({src})")
    if app_running():
        raise OSError(f"{APP_NAME} 正在运行,请先关闭它的窗口再安装"
                      "(直接强杀会留下没人管的后台服务)")
    target = install_dir()
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise OSError(f"建不了安装目录:{exc}") from exc
    log(f"安装到:{target}")
    dst = target / EXE_NAME
    try:
        shutil.copy2(src, dst)
    except OSError as exc:
        raise OSError(f"复制主程序失败:{exc}(是不是程序还在运行?)") from exc
    log("主程序已就位")
    uninstall_cmd = _write_uninstall_cmd(target)
    _write_registry(target, uninstall_cmd)
    log("卸载信息已登记(设置→应用)")
    for lnk in (desktop_dir() / f"{APP_NAME}.lnk",
                start_menu_dir() / f"{APP_NAME}.lnk"):
        try:
            lnk.parent.mkdir(parents=True, exist_ok=True)
            make_shortcut(lnk, dst, target)
            log(f"快捷方式:{lnk}")
        except OSError as exc:
            # 快捷方式失败不影响"程序已经装好":说清楚人能自己建
            log(f"⚠ 快捷方式没建成({lnk}):{exc} —— 直接双击 {dst} 也能用")
    return dst


# ---------------------------------------------------------------- 图形界面
def gui() -> int:
    """一个能看懂的安装窗口:说清装到哪、装完能立刻打开。"""
    import threading
    import tkinter as tk
    from tkinter import messagebox, ttk

    target = install_dir()
    root = tk.Tk()
    root.title(f"{APP_DISPLAY} 安装程序")
    root.geometry("560x360")
    root.minsize(520, 340)
    root.configure(bg="#f5f7fa")

    tk.Label(root, text=APP_DISPLAY, font=("Microsoft YaHei UI", 15, "bold"),
             bg="#f5f7fa", fg="#111827").pack(anchor="w", padx=24, pady=(22, 2))
    tk.Label(root, text="网盘资源矩阵系统 · 桌面控制台",
             font=("Microsoft YaHei UI", 9), bg="#f5f7fa",
             fg="#6b7280").pack(anchor="w", padx=24)
    tk.Label(root, text="安装位置", font=("Microsoft YaHei UI", 9),
             bg="#f5f7fa", fg="#6b7280").pack(anchor="w", padx=24, pady=(16, 0))
    tk.Label(root, text=str(target), font=("Consolas", 9), bg="#eef2ff",
             fg="#3730a3", anchor="w", justify="left", wraplength=500,
             padx=8, pady=6).pack(fill="x", padx=24, pady=(2, 0))

    box = tk.Text(root, height=7, font=("Consolas", 9), bg="#ffffff",
                  fg="#374151", bd=1, relief="solid", wrap="word")
    box.pack(fill="both", expand=True, padx=24, pady=(14, 0))
    box.insert("end", "点「开始安装」。装完桌面上就有快捷方式了。\n")
    box.configure(state="disabled")

    bar = ttk.Progressbar(root, mode="indeterminate")
    bar.pack(fill="x", padx=24, pady=(10, 0))

    row = tk.Frame(root, bg="#f5f7fa")
    row.pack(fill="x", padx=24, pady=12)

    def log(msg: str) -> None:
        def _put() -> None:
            box.configure(state="normal")
            box.insert("end", msg + "\n")
            box.see("end")
            box.configure(state="disabled")
        root.after(0, _put)

    state = {"done": False, "exe": None}

    def worker() -> None:
        try:
            exe = install(log=log)
        except OSError as exc:
            # ★ 先把消息取出来:Python 3 在 except 块结束时**删掉 exc**,
            #   而 _fail 是 root.after 稍后才跑的 —— 直接用 exc 会 NameError,
            #   安装失败时连提示都弹不出来(只会静默卡在"安装中…")。
            msg = str(exc)
            log(f"✗ 安装失败:{msg}")

            def _fail() -> None:
                bar.stop()
                btn.configure(state="normal", text="重试")
                messagebox.showerror("安装失败", msg, parent=root)
            root.after(0, _fail)
            return
        state.update(done=True, exe=exe)
        log("✓ 安装完成")

        def _ok() -> None:
            bar.stop()
            btn.configure(state="normal", text="打开程序")
            if messagebox.askyesno("安装完成",
                                   f"已装到:\n{exe.parent}\n\n现在打开它吗?",
                                   parent=root):
                launch(exe)
        root.after(0, _ok)

    def on_click() -> None:
        if state["done"]:
            launch(state["exe"])
            return
        btn.configure(state="disabled", text="安装中…")
        bar.start(12)
        threading.Thread(target=worker, daemon=True).start()

    btn = tk.Button(row, text="开始安装", font=("Microsoft YaHei UI", 10, "bold"),
                    bg="#2563eb", fg="#ffffff", activebackground="#1d4ed8",
                    activeforeground="#ffffff", bd=0, padx=22, pady=8,
                    cursor="hand2", command=on_click)
    btn.pack(side="right")
    tk.Button(row, text="取消", font=("Microsoft YaHei UI", 9), bd=0,
              bg="#f5f7fa", fg="#6b7280", cursor="hand2",
              command=root.destroy).pack(side="right", padx=10)
    root.mainloop()
    return 0


def launch(exe: Path) -> None:
    """打开装好的程序(独立进程,安装器随后退出也不受影响)。"""
    try:
        subprocess.Popen([str(exe)], cwd=str(exe.parent), close_fds=True)
    except OSError as exc:
        print(f"打不开:{exc}")


def main() -> int:
    # ★ --silent 要往控制台打日志,而 Windows 控制台默认 cp936:
    #   写 "✓/✗" 这种字符会 UnicodeEncodeError 把安装器整个炸掉
    #   (2026-10-21 实测:装箱失败的消息本身又把安装器崩了一次)。
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - 老 Python / 被重定向
            pass
    if "--silent" in sys.argv:
        try:
            exe = install(log=lambda m: print(m, flush=True))
        except OSError as exc:
            print(f"安装失败:{exc}", flush=True)
            return 1
        print(f"已安装:{exe}", flush=True)
        return 0
    return gui()


if __name__ == "__main__":
    sys.exit(main())
