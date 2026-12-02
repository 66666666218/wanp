"""本地 Web 控制台（绿色版 exe 的界面层）。

    python -m qqdrive.webui            # 起服务并自动开浏览器
    python -m qqdrive.webui --port 9000 --no-browser
"""

from __future__ import annotations

from qqdrive.webui.server import main, serve

__all__ = ["main", "serve"]
