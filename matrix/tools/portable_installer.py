# -*- coding: utf-8 -*-
"""自包含安装包：把绿色版整包解压安装到用户目录，并建快捷方式/卸载项。

与旧的 tools/installer.py 不同：
- 旧版只装一个薄壳，运行时依赖开发机项目目录；
- 本版把 build_green 整包作为 payload 打进安装包，装完即可独立运行。

命令行：
  安装包.exe                 图形界面
  安装包.exe --silent        静默安装
  安装包.exe --silent --dir D:\\some\\path
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import winreg
import zipfile
from pathlib import Path

APP_NAME = "矩阵控制台"
APP_DISPLAY = "网盘资源矩阵系统"
EXE_NAME = "矩阵控制台.exe"
UNINSTALL_KEY = rf"Software\Microsoft\Windows\CurrentVersion\Uninstall\{APP_NAME}"
IMAGE_NAME = EXE_NAME


def payload_zip() -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    p = base / "payload" / "payload.zip"
    if p.exists():
        return p
    env = os.environ.get("MATRIX_PAYLOAD_ZIP")
    if env and Path(env).exists():
        return Path(env)
    return p


def default_install_dir() -> Path:
    return Path(os.environ["LOCALAPPDATA"]) / "Programs" / APP_NAME


def chosen_install_dir() -> Path:
    if "--dir" in sys.argv:
        i = sys.argv.index("--dir")
        if i + 1 < len(sys.argv):
            return Path(sys.argv[i + 1]).expanduser()
    return default_install_dir()


def desktop_dir() -> Path:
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
    return str(p).replace("'", "''")


def make_shortcut(lnk: Path, target: Path, workdir: Path) -> None:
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
    try:
        r = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {IMAGE_NAME}", "/NH"],
            capture_output=True, text=True, encoding="gbk", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError:
        return False
    return IMAGE_NAME.lower() in (r.stdout or "").lower()


def _write_uninstall_cmd(target: Path) -> Path:
    lnks = [desktop_dir() / f"{APP_NAME}.lnk",
            start_menu_dir() / f"{APP_NAME}.lnk"]
    lines = [
        "@echo off",
        "chcp 65001 >nul",
        f'taskkill /IM "{IMAGE_NAME}" /F >nul 2>&1',
        *[f'del "{p}" >nul 2>&1' for p in lnks],
        f'reg delete "HKCU\\{UNINSTALL_KEY}" /f >nul 2>&1',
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
            "Publisher": "网盘资源矩阵系统",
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
    src = payload_zip()
    if not src.exists():
        raise OSError(f"安装包损坏：找不到程序本体（{src}）")
    if app_running():
        raise OSError(f"{APP_NAME} 正在运行，请先关闭它的窗口再安装")
    target = chosen_install_dir()
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise OSError(f"建不了安装目录：{exc}") from exc
    log(f"安装到：{target}")
    tmp = target.parent / f".{APP_NAME}-extract-{os.getpid()}"
    if tmp.exists():
        shutil.rmtree(tmp, ignore_errors=True)
    try:
        tmp.mkdir(parents=True)
        log("正在释放程序文件，约需十几秒...")
        with zipfile.ZipFile(src) as z:
            for info in z.infolist():
                dest = (tmp / info.filename).resolve()
                if not str(dest).startswith(str(tmp.resolve())):
                    raise OSError(f"安装包内有非法路径：{info.filename}")
            z.extractall(tmp)
        for item in tmp.iterdir():
            dst = target / item.name
            if dst.exists():
                if dst.is_dir():
                    shutil.rmtree(dst, ignore_errors=True)
                else:
                    dst.unlink()
            shutil.move(str(item), str(dst))
    except OSError as exc:
        raise OSError(f"释放文件失败：{exc}") from exc
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    exe = target / EXE_NAME
    if not exe.exists():
        raise OSError(f"安装不完整：没找到 {EXE_NAME}，请重新下载安装包")
    log("程序文件已就位")

    if "--no-shortcut" in sys.argv:
        log("测试模式：跳过快捷方式和卸载项")
    else:
        uninstall_cmd = _write_uninstall_cmd(target)
        _write_registry(target, uninstall_cmd)
        log("卸载信息已登记（设置 → 应用）")

    for lnk in (() if "--no-shortcut" in sys.argv else
                (desktop_dir() / f"{APP_NAME}.lnk",
                 start_menu_dir() / f"{APP_NAME}.lnk")):
        try:
            lnk.parent.mkdir(parents=True, exist_ok=True)
            make_shortcut(lnk, exe, target)
            log(f"快捷方式：{lnk}")
        except OSError as exc:
            log(f"警告：快捷方式没建成（{lnk.name}）：{exc}")
    return exe


def launch(exe: Path) -> None:
    try:
        subprocess.Popen([str(exe)], cwd=str(exe.parent), close_fds=True)
    except OSError as exc:
        print(f"打不开：{exc}")


def gui() -> int:
    import tkinter as tk
    from tkinter import messagebox, ttk

    target = chosen_install_dir()
    root = tk.Tk()
    root.title(f"{APP_DISPLAY} 安装程序")
    root.geometry("580x380")
    root.minsize(540, 350)
    root.configure(bg="#f5f7fa")

    tk.Label(root, text=APP_DISPLAY, font=("Microsoft YaHei UI", 15, "bold"),
             bg="#f5f7fa", fg="#111827").pack(anchor="w", padx=24, pady=(20, 2))
    tk.Label(root, text="网盘资源矩阵系统 · 桌面控制台",
             font=("Microsoft YaHei UI", 9), bg="#f5f7fa",
             fg="#6b7280").pack(anchor="w", padx=24)
    tk.Label(root, text="安装位置", font=("Microsoft YaHei UI", 9),
             bg="#f5f7fa", fg="#6b7280").pack(anchor="w", padx=24, pady=(14, 0))
    tk.Label(root, text=str(target), font=("Consolas", 9), bg="#eef2ff",
             fg="#3730a3", anchor="w", justify="left", wraplength=520,
             padx=8, pady=6).pack(fill="x", padx=24, pady=(2, 0))

    box = tk.Text(root, height=7, font=("Consolas", 9), bg="#ffffff",
                  fg="#374151", bd=1, relief="solid", wrap="word")
    box.pack(fill="both", expand=True, padx=24, pady=(12, 0))
    box.insert("end", "点「开始安装」，装完桌面上就有快捷方式。\n")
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
            msg = str(exc)
            log(f"安装失败：{msg}")

            def _fail() -> None:
                bar.stop()
                btn.configure(state="normal", text="重试")
                messagebox.showerror("安装失败", msg, parent=root)
            root.after(0, _fail)
            return
        state.update(done=True, exe=exe)
        log("安装完成")

        def _ok() -> None:
            bar.stop()
            btn.configure(state="normal", text="打开程序")
            if messagebox.askyesno("安装完成",
                                   f"已装到：\n{exe.parent}\n\n现在打开它吗？",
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


def main() -> int:
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if "--silent" in sys.argv:
        try:
            exe = install(log=lambda m: print(m, flush=True))
        except OSError as exc:
            print(f"安装失败：{exc}", flush=True)
            return 1
        print(f"已安装：{exe}", flush=True)
        return 0
    return gui()


if __name__ == "__main__":
    sys.exit(main())
