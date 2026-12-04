# -*- coding: utf-8 -*-
"""绿色版启动器（打包成「启动.exe」，客户双击就用，不碰命令行）。

★ 为什么要有它：客户是「手残党」，双击 .bat 会看到一堆命令行输出、
   还可能因为双击方式不对（比如从压缩软件里直接双击）而 cd 不到目录。
   做成 exe 后，图标、窗口标题、错误提示都是可控的。

★ 它是**壳**：真正干活的还是包内 runtime\python.exe + _setup.py/_run.py。
   这样逻辑只有一份，bat 和 exe 走同一条路，不会哪天两边行为不一致。
"""
from __future__ import annotations

import os
import subprocess
import sys
import time

TITLE = "网盘资源矩阵系统 v0.2.4"
MUTEX_HINT = "== 网盘资源矩阵系统 已在本机运行 =="


def _root() -> str:
    """exe 所在目录。onefile 模式下 __file__ 在临时解压区，不能用。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def _msg(text: str, title: str = TITLE) -> None:
    """没装 tkinter 也能弹的系统消息框（Win32 直调）。"""
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, text, title, 0x10)
    except Exception:
        print(text)


def main() -> int:
    root = _root()
    py = os.path.join(root, "runtime", "python.exe")

    if "--selftest" in sys.argv:
        # 给构建机用：不弹窗、不起服务，只验证壳和包结构对不对
        print("root:", root)
        print("python:", os.path.isfile(py))
        print("browsers:", os.path.isdir(os.path.join(root, "browsers")))
        for n in ("_setup.py", "_run.py", "_open_console.py",
                  "release.integrity"):
            print(f"{n}:", os.path.isfile(os.path.join(root, n)))
        return 0 if os.path.isfile(py) else 1

    os.chdir(root)
    if not os.path.isfile(py):
        _msg(
            "找不到运行环境：runtime\\python.exe\n\n"
            "原因通常是压缩包没有完整解压，或者被杀毒软件删了文件。\n"
            "请把整个压缩包重新解压到一个纯英文路径（例如 D:\\matrix），"
            "不要直接在压缩软件里双击运行。",
        )
        return 1

    env = dict(os.environ)
    env["PLAYWRIGHT_BROWSERS_PATH"] = os.path.join(root, "browsers")
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("PYTHONPATH", None)

    os.system("chcp 65001 >nul 2>&1")
    os.system(f"title {TITLE}")
    print("=" * 60)
    print(f"   {TITLE}   一键版")
    print("   第一次启动会自动生成配置并引导激活卡密")
    print("=" * 60)
    print()

    # 1) 初始化（幂等：已有 .env 就跳过；未激活会弹设置页）
    rc = subprocess.call([py, os.path.join(root, "_setup.py")], cwd=root,
                         env=env)
    if rc != 0:
        print()
        print("设置没有完成。重新双击「启动.exe」可以再来一次。")
        _input()
        return rc

    # 2) 后台把控制台页面打开（服务还没起来，脚本内部会重试）
    subprocess.Popen([py, os.path.join(root, "_open_console.py")], cwd=root,
                     env=env, close_fds=True)
    time.sleep(1)

    print("服务启动中，浏览器会自动打开控制台。")
    print("★ 这个窗口不要关，关掉窗口服务就停了。")
    print()
    rc = subprocess.call([py, os.path.join(root, "_run.py"), "--all"],
                         cwd=root, env=env)
    print()
    print("服务已停止。按回车关闭窗口。")
    _input()
    return rc


def _input() -> None:
    try:
        input()
    except Exception:
        pass


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
