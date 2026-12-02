"""PyInstaller 的入口脚本（打包时当 `main` 用）。

单独放一个文件而不是直接打 `qqdrive.webui.server`：
  · PyInstaller 对 `-m pkg.module` 形式支持不稳，直接给脚本最省事；
  · 这里能放 Windows 打包必需的 `freeze_support()`（哪怕现在用不上，
    以后谁加了多进程也不会炸出一个看不懂的 WindowsError）。
"""

from __future__ import annotations

import multiprocessing
import sys


def main() -> int:
    from qqdrive.webui.server import main as run

    return run(sys.argv[1:])


if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())
