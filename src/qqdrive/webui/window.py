"""桌面窗口外壳：把本地控制台装进一个真正的窗口（不是浏览器标签页）。

用 `pywebview` + 系统自带的 **Edge WebView2** 渲染 `index.html` ——
它就是个 WinForms 窗口，有自己的标题、图标、任务栏项，没有地址栏、没有标签页，
看起来和用起来都跟普通桌面软件一样。

为什么是"外壳"而不是重写界面：
  · 前端是一整页 HTML + 原生 JS（轮次表、实时日志、进度条、二维码拖拽），
    重写成 tkinter/Qt 等于把界面推倒重来，体验只会更差；
  · WebView2 在 Win10/11 上是系统组件（跟着 Edge 一起更新），不用随包发一个浏览器内核；
  · 代价只有一条：**页面还是要一个 http 源**（`127.0.0.1` 上的本地服务照旧跑），
    只是不再调浏览器打开它。

两个必须处理的差异（浏览器里不用管，窗口里必须管）：
  · `target="_blank"` 的链接（打赏码、QQ 登录授权链接）在 WebView2 里**不会自己弹窗**，
    得由我们接住、转给系统默认浏览器 —— 否则"扫不动？点这里"点下去毫无反应。
  · 关窗口要等于退程序。关之前如果采集/发帖/补入频道还在跑，先问一句，
    别让一次误点把跑到一半的一轮掐掉。

⚠️ `import webview` 放在函数里（延迟导入）：
   源码环境下没装 pywebview 也要能跑（`--no-browser` 起服务、跑测试、打 UI 测试）。
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

TITLE = "QQ频道运营台"

#: WebView2 的安装位置（机器上通常是 x86 那个）
_WEBVIEW2_DIRS = (
    r"C:\Program Files (x86)\Microsoft\EdgeWebView\Application",
    r"C:\Program Files\Microsoft\EdgeWebView\Application",
)


class WindowError(RuntimeError):
    """开不了窗口（没装 pywebview / 没有 WebView2 运行时）。"""


def _import() -> Any:
    try:
        import webview
    except Exception as exc:
        raise WindowError(f"没有 pywebview：{exc}") from exc
    return webview


def webview2_version() -> str:
    """系统 WebView2 运行时的版本号；没装返回空串。

    只看目录名（`155.0.4283.45` 这种）就够判断 —— 真去查注册表反而
    更容易在不同 Windows 版本上取不到值。`SetupMetrics` 这种非版本目录要排掉。
    """
    best = ""
    for d in _WEBVIEW2_DIRS:
        p = Path(d)
        if not p.is_dir():
            continue
        for sub in p.iterdir():
            name = sub.name
            if not sub.is_dir() or not name[:1].isdigit():
                continue
            parts = name.split(".")
            if (len(parts) >= 3 and all(x.isdigit() for x in parts[:3])
                    and tuple(int(x) for x in parts[:3]) > tuple(
                        int(x) for x in (best or "0.0.0").split(".")[:3])):
                best = name
    return best


def available() -> tuple[bool, str]:
    """能不能开窗口，以及原因（不能时给人话）。"""
    try:
        _import()
    except WindowError as exc:
        return False, str(exc)
    if sys.platform == "win32" and not webview2_version():
        return False, ("没装 Microsoft Edge WebView2 运行时 —— "
                       "Win10/11 一般自带，缺了到微软官网装一次「WebView2 Runtime」即可")
    return True, ""


class _Bridge:
    """页面上能直接调的少量本地能力（`window.pywebview.api.*`）。"""

    def open_external(self, url: str) -> bool:
        """把链接交给**系统默认浏览器**打开。

        窗口里 `target="_blank"` 不会自己弹东西，所以前端把所有外链都导到这里。
        只放行 http/https —— 这个接口挂在页面上，别让它变成任意协议的启动器。
        """
        try:
            u = urlparse(str(url))
        except Exception:  # noqa: BLE001
            return False
        if u.scheme not in ("http", "https") or not u.netloc:
            return False
        import webbrowser

        try:
            return bool(webbrowser.open(str(url)))
        except Exception:  # noqa: BLE001
            return False


def run(url: str, *, busy: Callable[[], bool] | None = None,
        icon: str | Path | None = None, storage: str | Path | None = None) -> None:
    """开窗口并阻塞到用户关掉它。

    `busy()` 用来判断"现在有没有活干"，有关窗口时先确认一次。
    `storage` 给 WebView2 的用户数据目录（缓存/偏好），放在程序自己的数据目录里，
    别写去 `%APPDATA%\\pywebview` —— 绿色版不该往系统里撒东西。
    """
    webview = _import()
    win = webview.create_window(
        TITLE, url,
        width=1340, height=900, min_size=(1040, 680),
        js_api=_Bridge(),
        text_select=True,
    )

    if busy is not None:
        def _on_closing() -> bool:
            try:
                if not busy():
                    return True
                return bool(win.create_confirmation_dialog(
                    "还在运行",
                    "采集 / 发帖 / 补入频道还在跑，关掉窗口会中断它。\n\n仍然退出吗？",
                ))
            except Exception:  # noqa: BLE001 —— 问不出来就别拦着人家关窗口
                return True

        win.events.closing += _on_closing

    kwargs: dict[str, Any] = {"gui": "edgechromium"}
    if icon:
        kwargs["icon"] = str(icon)
    # 持久化用户数据：二次启动更快，也免得每次重新建 WebView2 进程环境
    kwargs["private_mode"] = False
    if storage:
        Path(storage).mkdir(parents=True, exist_ok=True)
        kwargs["storage_path"] = str(storage)

    try:
        webview.start(**kwargs)
    except TypeError:
        # 老版本 pywebview 不认某个参数：退到最小可用的启动方式，
        # 别因为一个可选优化把整个窗口废掉。
        webview.start(gui=kwargs["gui"])
