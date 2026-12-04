# -*- coding: utf-8 -*-
"""桌面启动器 —— 打成 exe 后**双击即用**:原生桌面窗口,不开浏览器。

## 为什么不是浏览器 tab(2026-10-21 用户明确要求"不要在网页端打开")

上一版用 `webbrowser.open()` 调系统浏览器 —— 用户看到的是一个浏览器
标签页,不像"软件",而且浏览器一关服务还在后台跑(孤儿)。
现在改用 **pywebview + Edge WebView2** 开原生窗口:服务照旧在本地跑
(127.0.0.1:9006),窗口只是"外壳",**窗口关闭 = 服务停止**(自己起的才停)。

## 架构(薄启动器,业务全留给 venv 里的真身)

exe(系统 Python:pywebview/WebView2 画窗口,tkinter 兜底)
  ├─ 起服务子进程 `python -m app.main --all`(venv,隐藏窗口)
  │    └─ 子进程输出**二进制追加**进 logs/matrix.log,launcher 不接管道
  │       (2026-10-21 实测:python 的 stdout 在 Windows 上是 GBK,
  #        用 utf-8 读管道中文全乱码;日志本就该由 setup_logging 落盘)
  ├─ 原生窗口:加载中页 → http://127.0.0.1:9006/(失败 → 错误页)
  │    └─ 错误页带「重试」「打开日志」按钮,走 JS→Python 桥
  │    └─ ★ load_url 不抛异常 ≠ 加载成功:浏览器进程死掉时它是**静默**
  │       失败(窗口永远停在"正在启动服务…")。用 `events.loaded`
  │       (NavigationCompleted 才亮)等一个超时来识破,见 show_console
  └─ 看门狗:服务运行中死了 → 错误页(不让窗口停在 Chromium 连不上页)

## 这台机器上 WebView2 会间歇性崩(2026-10-21 实测)

三块显示适配器(GameViewer/OrayIdd 虚拟屏 + AMD 780M + NVIDIA 4060),
WebView2 的浏览器进程会崩,加了 `--disable-gpu` 也只是"崩得少一些",不是
不崩。所以启动器有三层应对:
1. `--disable-gpu`(见 `_tune_webview2`);
2. 窗口死了 → **同进程直接开 Edge 应用窗口**(见 `_window_dead` / main);
   ★ 曾经试过"换配置目录 + 换进程重启",2026-10-22 实测在打包版里那个新进程
     会**静默死掉**(日志停在"配置目录",import webview 那段无任何记录),
     所以整条换进程的路已删除 —— 换了也没人知道它活了没有;
3. 找不到 Edge → **tkinter 说明 + 浏览器这个最后手段**(`_fallback_tk`)。
**任何一层都不假装成功**:全部失败才弹 tkinter 说明 + 日志路径。

## 端口已被占用怎么办

说明服务已经在跑(上次没退干净 / 另一个实例)。**不重复起**,
直接加载控制台;关窗口时**不动**那个服务(不是自己起的)。

## 依赖与打包

- pywebview 装在**系统 Python 的用户目录**(`pip install --user pywebview`):
  venv 是 managed Python,没带 tkinter,也不该塞 GUI 依赖;
- WebView2 运行时是 Windows 组件(Win10/Win11 自带),**不打进包**;
  真没有时走 tkinter 兜底(说清原因 + 给浏览器这个最后手段);
- WebView2 配置放在 `data/.webview`(**独占**,不跟 IDE 预览面板 /
  SearchHost 共用 —— 共用会 "browser process crashed");上次崩着退过
  就自动换新配置再起(自愈,见 `STATE_FILE`);
- 重新打包:`tools/build_desktop.cmd`。

## 怎么排查"窗口没出来"

launcher 自己写 `logs/launcher.log`(utf-8)—— exe 是 `--windowed`,
stderr 无处可去,那是唯一的线索。
"""
from __future__ import annotations

import html
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

# ---------------------------------------------------------------- 常量
#: 项目根目录。**写死**是因为这个 exe 是给这台机器用的;换机器要改这里
#: 重打包。(用 `Path(__file__).parent` 不行 —— PyInstaller 单文件会把
#: __file__ 指向解压临时目录,那不是项目。)
PROJECT_DIR = Path(r"D:\code\zidongfatieyanghao")
#: venv 的 python。用 `%USERPROFILE%` 展开,避免把中文用户名写进源码
PYTHON_EXE = Path(r"C:\Program Files\Python313\python.exe")
#: Web 控制台地址(与 config/settings.py 的 web_host/web_port 对齐)
HOST, PORT = "127.0.0.1", 9006
URL = f"http://{HOST}:{PORT}/"
TITLE = "网盘资源矩阵系统"
WIN_W, WIN_H = 1280, 820
#: 等服务就绪的上限。服务要建表 + 起调度 + 起 uvicorn,冷启动约 3~10s
READY_TIMEOUT = 60.0
#: 等控制台页面加载完的上限。页面就在 127.0.0.1 本地、且等服务就绪之后
#: 才导航,正常 1~3s;12s 是留给机器卡顿的余量,不是正常耗时。
#: (★ 别调大:浏览器进程死了要靠这个超时才发现,20s 那版让"崩溃→重启"
#:  一次要多等 8 秒,用户体验是"窗口卡着不动")
NAV_TIMEOUT = 12.0
#: 错误页(失败路径)的等待可以短些 —— 本来就出事了,别让窗口再晾那么久。
ERR_NAV_TIMEOUT = 8.0
#: 启动器自己的诊断日志(★ --windowed 的 exe 没有 stderr,全靠它)
LAUNCHER_LOG = PROJECT_DIR / "logs" / "launcher.log"
#: WebView2 的配置目录(cookie / localStorage 等)的**基名**。★ 必须自己独一份:
#: pywebview 默认把配置放在共享位置,本机若有别的 WebView2 宿主(IDE 预览
#: 面板、Windows SearchHost)或自己留下僵尸浏览器进程,新窗口 attach 时会报
#: "browser process crashed"。放 data/ 下还顺带让控制台 localStorage 里的口令
#: 跨启动保留(data/ 已在 .gitignore 里)。
#: 实际用哪个目录由 `_pick_storage()` 决定(崩过一次就换下一个名字,见那里)。
STORAGE_BASE = ".webview"
#: 上次运行干不干净的标记:**"状态:配置目录名"**,如 `ok:.webview2`。
#: 老版本只写状态(running/ok/crashed),没有冒号,按"没记目录名"处理。
STATE_FILE = PROJECT_DIR / "data" / ".webview_state"
#: 最后手段:Edge 的"应用窗口"(没有标签栏/地址栏)。本机实测:WebView2 崩成
#: 什么样,Edge 打开同一个控制台都正常 —— 它不共享 pywebview 的内嵌路径。
EDGE_PROFILE = PROJECT_DIR / "data" / ".edge_app"
#: 记住"这台机器哪个窗口壳能用":写 "webview" / "edge"。
#: ★ 本机 WebView2 会偶发崩(加了 --disable-gpu 也还是 3 次里崩 2 次),第一次
#:   要白等 12 秒才降级,太难受。所以试出结果就记下来,以后直接走能用的那个。
#: ★ 一旦记成 "edge" 就**不再自动翻回** "webview"(见 show_console 里的判断):
#:   本机实测原生窗口是"偶发"崩 —— 一次侥幸成功就把结论翻回 webview,下次
#:   再崩 12 秒,来回横跳。想重新试原生:删掉本文件。
SHELL_PREF_FILE = PROJECT_DIR / "data" / ".shell_pref"
#: 本次运行用的配置目录(main 里定;写状态时要带上它的名字)
_CUR_STORAGE: Path | None = None
#: 单实例互斥体的句柄(必须留引用,否则被 GC 掉互斥体就释放了)
_MUTEX = None
#: 单实例互斥体名(加 Local\ 前缀:只在本登录会话内唯一,不污染全局命名空间)
MUTEX_NAME = "Local\\matrix_console_single_instance"
#: 塞给 WebView2 浏览器进程的启动参数。
#: ★ 必须带 `--disable-gpu`:本机有三块显示适配器(向日葵 GameViewer 虚拟屏 +
#:   OrayIddDriver 虚拟屏 + AMD 780M + NVIDIA 4060),WebView2 走 GPU 合成时
#:   浏览器进程**必崩**(2026-10-21 实测连崩 5 次,Crashpad 每次都有转储,
#:   窗口停在"正在启动服务…")。同一台机器用 Edge 单独打开同一个页面完全正常,
#:   在沙箱外启动照样崩 ⇒ 崩的是**内嵌 WebView2 的 GPU 路径**,不是页面、
#:   不是打包、不是沙箱。只加这一个参数(实测 LOADED: True),别再加
#:   `--disable-software-rasterizer` —— 把软件光栅也关了就没有渲染路径了。
WEBVIEW2_ARGS = "--disable-gpu"


def _log(msg: str) -> None:
    """追加一行到 launcher.log。写不进去也不许影响启动。"""
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n"
    try:
        LAUNCHER_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(LAUNCHER_LOG, "a", encoding="utf-8", errors="replace") as f:
            f.write(line)
    except OSError:
        pass


def _port_busy() -> bool:
    """9006 是否已被占用(服务已在跑)。"""
    import socket
    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex((HOST, PORT)) == 0


def _read_state() -> str:
    """上次的状态**原文**(形如 `ok:.webview2`;老版本是裸的 `ok`)。"""
    try:
        return STATE_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _write_state(state: str) -> None:
    """记状态 + 本次用的配置目录名。

    ★ 必须带上目录名:崩溃后要靠它判断"该换哪个目录"(删是删不干净的,
      见 `_pick_storage`)。
    """
    name = _CUR_STORAGE.name if _CUR_STORAGE is not None else ""
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(f"{state}:{name}" if name else state,
                              encoding="utf-8")
    except OSError:
        pass                    # 写不进去不影响启动,只是自愈会退化成"从头试"


def _pick_storage() -> Path:
    """选这次用的 WebView2 配置目录。**只换不删。**

    ## 为什么不是"崩了就删掉重建"

    2026-10-21 实测 5 次崩溃,**每一次都发生在刚刚重置过配置的那次启动上**:
    上一个浏览器进程还没退干净就把目录删了,新实例拿到的是一份删了一半的
    配置 —— 一 attach 就崩。所以改成"换一个没用过的名字",旧目录原样留着
    (里面的僵尸/句柄不影响新目录),等干净退出时再顺手清(锁着的跳过)。

    正常情况(上次干净退出 / 第一次跑)复用上次那个目录,口令不丢。
    """
    base = PROJECT_DIR / "data"
    status, _, name = _read_state().partition(":")
    if name and status in ("ok", "running"):
        d = base / name
        d.mkdir(parents=True, exist_ok=True)
        return d
    for i in range(1, 9):
        d = base / (STORAGE_BASE if i == 1 else f"{STORAGE_BASE}{i}")
        if not d.exists():
            return d
    # 8 个都用过(说明崩了很多次还没清):复用最后一个,别再无限加
    return base / f"{STORAGE_BASE}8"


def _cleanup_storage(keep: Path) -> None:
    """干净退出时清掉不用的配置目录。清不掉(被占着)就算了,不许外抛。"""
    import shutil
    base = PROJECT_DIR / "data"
    try:
        for d in base.glob(f"{STORAGE_BASE}*"):
            if d.is_dir() and d != keep and d.name != ".webview_probe":
                shutil.rmtree(d, ignore_errors=True)
    except OSError:
        pass


def _shell_pref() -> str:
    try:
        return SHELL_PREF_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _set_shell_pref(which: str) -> None:
    """记下哪种窗口壳能用。写不进去不影响启动。"""
    try:
        SHELL_PREF_FILE.parent.mkdir(parents=True, exist_ok=True)
        SHELL_PREF_FILE.write_text(which, encoding="utf-8")
    except OSError:
        pass


def _acquire_single_instance() -> bool:
    """只允许一个实例。已经在跑就返回 False。

    ## 为什么必须做(2026-10-22 用户实测报的问题)

    程序开着的时候再双击一次图标,第二个进程会:发现 9006 已占用(复用服务)
    → 用**同一个** Edge 配置目录开 `--app=` → Edge 把它"交接"给已经在跑的
    那个浏览器进程后**自己立刻退出** → 启动器的 `proc.wait()` 马上返回,以为
    窗口关了 → 进程静默结束。**用户看到的:双击没反应,像是报错/闪退。**

    所以第二次双击应该是"把已有窗口顶到前面",不是再开一个。

    ★ 失败时不拦:拿不到互斥体(权限/平台问题)就照常启动 —— 单实例是体验
      优化,不能因为判重把自己挡在门外。
    """
    global _MUTEX
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL,
                                          wintypes.LPCWSTR]
        _MUTEX = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        already = ctypes.get_last_error() == 183      # ERROR_ALREADY_EXISTS
        return not (already and _MUTEX)
    except Exception as exc:  # noqa: BLE001
        _log(f"单实例检查跳过:{exc!r}")
        return True


def _find_app_windows() -> list[int]:
    """找标题里带系统名的可见顶层窗口(原生窗口和 Edge 应用窗口都算)。"""
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        hits: list[int] = []
        proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def cb(hwnd, _lparam):
            buf = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(hwnd, buf, 512)
            if buf.value and TITLE in buf.value and user32.IsWindowVisible(hwnd):
                hits.append(hwnd)
            return True

        user32.EnumWindows(proc(cb), 0)
        return hits
    except Exception as exc:  # noqa: BLE001
        _log(f"枚举窗口失败:{exc!r}")
        return []


def _focus_existing() -> bool:
    """把已经在跑的那个窗口顶到最前面(两种壳都认:按标题找)。"""
    try:
        import ctypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        hits = _find_app_windows()
        if not hits:
            return False
        hwnd = hits[0]
        user32.ShowWindow(hwnd, 9)              # SW_RESTORE(最小化了也还原)
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception as exc:  # noqa: BLE001
        _log(f"唤起已有窗口失败:{exc!r}")
        return False


def _final_error(msg: str) -> None:
    """实在开不出窗口时,用 tkinter 弹一句人话(有 tkinter 才弹,没有就只记日志)。"""
    _log(f"最终失败:{msg}")
    try:
        import tkinter as tk
        from tkinter import messagebox

        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(TITLE, msg)
        root.destroy()
    except Exception as exc:  # noqa: BLE001
        _log(f"连 tkinter 提示都弹不出来:{exc!r}")


def _tune_webview2() -> None:
    """把 `WEBVIEW2_ARGS` 塞进 pywebview 创建 WebView2 的参数里。

    ## 为什么不能简单点

    - **环境变量没用**:`WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS` 会被 pywebview
      覆盖 —— 它在 `EdgeChrome.__init__` 里写死了
      `props.AdditionalBrowserArguments = '--disable-features=ElasticOverscroll'`,
      而 WebView2 的规则是"属性一旦设了,环境变量就不看了"(实测:设了环境变量
      照样崩)。
    - **事后追加也没用**:同一次 `__init__` 末尾就 `EnsureCoreWebView2Async()`
      了,属性在那之前已被读取;等 `__init__` 返回再加,浏览器进程已经在用
      旧参数了。
    - **pythonnet 不允许改 .NET 类型的属性描述符**:`setattr(类型, 属性, ...)`
      会被当成"给静态 String 属性赋值"而报 TypeError(实测)。

    所以只剩两条路:改它的源码副本(本函数),或者自己写 WinForms 宿主。
    这里选前者:**替换点找不到就明确告警然后照常启动** —— pywebview 升级后
    要回来看这条日志(它会变成"WebView2 调参跳过")。
    """
    try:
        import inspect
        import textwrap

        import webview.platforms.edgechromium as _ec
    except Exception as exc:  # noqa: BLE001
        _log(f"WebView2 调参跳过(后端不可用):{exc!r}")
        return
    anchor = ("props.AdditionalBrowserArguments = "
              "'--disable-features=ElasticOverscroll'")
    try:
        src = inspect.getsource(_ec.EdgeChrome.__init__)
    except OSError as exc:
        _log(f"WebView2 调参跳过(取不到源码):{exc!r}")
        return
    if anchor not in src:
        _log("WebView2 调参跳过:pywebview 源码里找不到替换点(升级过?),"
             "GPU 崩溃可能复现 —— 需复核 EdgeChrome.__init__")
        return
    patched = textwrap.dedent(src.replace(anchor, anchor[:-1] + f" {WEBVIEW2_ARGS}'"))
    ns = dict(vars(_ec))
    try:
        exec(compile(patched, "<desktop_launcher:EdgeChrome.__init__>", "exec"), ns)
        _ec.EdgeChrome.__init__ = ns["__init__"]
    except Exception as exc:  # noqa: BLE001
        _log(f"WebView2 调参失败(照常启动,可能崩):{exc!r}")
        return
    _log(f"WebView2 已加参数:{WEBVIEW2_ARGS}")


# ---------------------------------------------------------------- 页面
_CSS = """
*{box-sizing:border-box}
body{font-family:"Microsoft YaHei UI",system-ui,sans-serif;background:#f5f7fa;
     color:#1f2937;margin:0;display:flex;align-items:center;justify-content:center;
     height:100vh}
.box{background:#fff;border:1px solid #e5e7eb;border-radius:12px;padding:26px 30px;
     max-width:560px;width:92%;box-shadow:0 6px 24px #0f172a14}
h1{font-size:17px;margin:0 0 14px;font-weight:600}
p{font-size:13px;line-height:1.75;margin:6px 0;color:#4b5563}
p.dim{color:#9ca3af;font-size:12px;margin-top:14px}
code{background:#eef2ff;color:#3730a3;padding:1px 5px;border-radius:4px;
     font-size:12px;word-break:break-all}
.row{margin-top:18px;display:flex;gap:8px}
button{font-family:inherit;font-size:13px;padding:7px 16px;border-radius:8px;
       border:1px solid #d1d5db;background:#fff;cursor:pointer;color:#1f2937}
button:hover{background:#f9fafb}
button.main{background:#2563eb;border-color:#2563eb;color:#fff}
button.main:hover{background:#1d4ed8}
button:disabled{opacity:.6;cursor:default}
.spin{width:15px;height:15px;border:2px solid #dbeafe;border-top-color:#2563eb;
      border-radius:50%;display:inline-block;vertical-align:-2px;margin-right:8px;
      animation:r .8s linear infinite}
@keyframes r{to{transform:rotate(360deg)}}
"""


def _page(title: str, body: str) -> str:
    return ("<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            f"<title>{html.escape(title)}</title><style>{_CSS}</style></head>"
            f"<body><div class=\"box\">{body}</div></body></html>")


def _loading_page() -> str:
    return _page(
        f"{TITLE} - 启动中",
        "<h1><span class=\"spin\"></span>正在启动服务…</h1>"
        f"<p>项目目录:<code>{html.escape(str(PROJECT_DIR))}</code></p>"
        "<p>首次启动要建表、起调度、开 Web,大约 3~10 秒。</p>"
        "<p class=\"dim\">提示:关闭本窗口会同时停止服务(只有自己起的才停,"
        "复用别人在跑的服务时不动它)。</p>")


def _error_page(reason: str) -> str:
    """错误页:说清原因 + 给「重试」「打开日志」两个真能用的按钮。"""
    return _page(
        f"{TITLE} - 启动失败",
        "<h1>服务没起来</h1>"
        f"<p>原因:<code>{html.escape(reason)}</code></p>"
        f"<p>完整日志:<code>{html.escape(str(PROJECT_DIR / 'logs' / 'matrix.log'))}</code></p>"
        "<div class=\"row\">"
        "<button class=\"main\" id=\"btn-retry\">重试</button>"
        "<button id=\"btn-log\">打开日志</button>"
        "</div>"
        "<p class=\"dim\">还不行就把 matrix.log 最后几行发出来。</p>"
        "<script>window.addEventListener('pywebviewready',function(){"
        "var r=document.getElementById('btn-retry');"
        "r.onclick=function(){r.disabled=true;r.textContent='重试中…';"
        "window.pywebview.api.retry();};"
        "document.getElementById('btn-log').onclick=function(){"
        "window.pywebview.api.open_log();};});</script>")


# ---------------------------------------------------------------- 服务
class _Service:
    """服务子进程的一生:起 → 等就绪 → 停(**只停自己起的**)。"""

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.owns = False
        self._logf = None

    def start(self) -> str:
        """起服务。返回 "" = 成功(或复用现有服务),否则是人能看懂的原因。"""
        if self.proc is not None and self.proc.poll() is None:
            return ""                      # 已经有一个活着的了(重试竞态)
        if self.proc is not None:
            self._close_logf()             # 上一次的残留(已死)
            self.proc = None
        if _port_busy():
            self.owns = False
            _log("9006 已被占用 —— 复用现有服务")
            return ""
        if not PYTHON_EXE.exists():
            return f"找不到 Python:{PYTHON_EXE}"
        if not PROJECT_DIR.exists():
            return f"找不到项目目录:{PROJECT_DIR}"
        log_path = PROJECT_DIR / "logs" / "matrix.log"
        if not log_path.parent.exists():
            return f"找不到日志目录:{log_path.parent}"
        # ★ 子进程输出**二进制追加**进 matrix.log,launcher 不接管道:
        #   Windows 上 python 的 stdout 是 GBK,用 utf-8 读管道中文全乱码。
        try:
            self._logf = open(log_path, "ab")
        except OSError as exc:
            return f"打不开日志文件:{exc}"
        try:
            self.proc = subprocess.Popen(
                [str(PYTHON_EXE), "-m", "app.main", "--all"],
                cwd=str(PROJECT_DIR),
                stdout=self._logf, stderr=subprocess.STDOUT,
                # ★ 强制子进程输出 utf-8:Windows 上 python 的 stdout 默认是
                #   GBK,而我们的日志文件是 UTF-8(二进制追加)—— 不设这个,
                #   matrix.log 会变成"UTF-8 + GBK 混着"的夹生文件,任何按
                #   UTF-8 读它的地方(冒烟自检、外部工具)都会 UnicodeDecodeError
                #   (2026-10-21 冒烟实测炸在这儿)。
                env={**os.environ, "PYTHONIOENCODING": "utf-8",
                     "PYTHONUTF8": "1"},
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            self._close_logf()
            return f"服务起不来:{exc}"
        self.owns = True
        _log(f"服务进程已启动(PID {self.proc.pid})")
        return ""

    def wait_ready(self, timeout: float = READY_TIMEOUT) -> tuple[bool, str]:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                return False, (f"服务进程自己退出了(退出码 {self.proc.returncode})。"
                               "最常见原因:端口被别的程序占用,或数据库被锁住")
            if _port_busy():
                return True, ""
            time.sleep(0.4)
        return False, f"等服务就绪超时({timeout:.0f} 秒)"

    def died(self) -> bool:
        return self.proc is not None and self.proc.poll() is not None

    def stop(self) -> None:
        if not self.owns:
            self._close_logf()
            return
        if self.proc is not None and self.proc.poll() is None:
            _log("正在停止服务…")
            self.proc.terminate()
            try:
                self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                try:
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            _log("服务已停止")
        self._close_logf()

    def _close_logf(self) -> None:
        if self._logf is not None:
            try:
                self._logf.close()
            except OSError:
                pass
            self._logf = None


# ---------------------------------------------------------------- 应用
class _Api:
    """错误页按钮的 JS→Python 桥(pywebview 暴露成 `window.pywebview.api`)。"""

    def __init__(self, app: "_App") -> None:
        self._app = app

    def open_log(self) -> None:
        path = PROJECT_DIR / "logs" / "matrix.log"
        _log(f"打开日志:{path}")
        try:
            os.startfile(str(path))      # noqa: S606 - 用系统默认程序打开
        except OSError as exc:
            _log(f"打不开日志:{exc}")

    def retry(self) -> None:
        _log("用户点了「重试」")
        threading.Thread(target=self._app.bootstrap, daemon=True).start()


class _App:
    """原生窗口 + 服务的一生。"""

    def __init__(self) -> None:
        self.svc = _Service()
        self.api = _Api(self)
        self.win = None
        self._start_returned = False
        #: 正在收摊(窗口已关)。★ 看门狗必须看这个标志 —— 否则"关窗口 →
        #   停服务"会被它误解成"服务崩了",在已销毁的窗口上弹错误页
        #   (2026-10-21 实测到的竞态)。
        self._closing = False
        #: WebView2 崩过(不是用户正常关窗)。下次启动要换新配置。
        self._crashed = False

    # ---- 窗口显示 ----
    def show_console(self) -> None:
        if self.win is None:
            return
        try:
            self.win.load_url(URL)
        except Exception as exc:  # noqa: BLE001
            _log(f"load_url 失败:{exc!r}")
            self.show_error(f"控制台加载失败:{exc}")
            return
        # ★ load_url 成功返回 ≠ 页面真的加载出来了。
        #   WebView2 的浏览器进程死掉时,load_url **不抛异常、也什么都不做**
        #   (2026-10-21 实测两次:launcher.log 写着"已加载",可 WebView2 的
        #   History 库是空的、matrix.log 里没有窗口的任何请求 —— 导航从未
        #   发生,窗口永远停在"正在启动服务…",用户无感知)。
        #   链路:NavigationCompleted → inject_pywebview → events.loaded.set()
        #   浏览器进程死了导航就不完成 ⇒ loaded 永远不亮 ⇒ 等它来识破。
        #   (load_url 内部会先把 loaded 清掉,所以等的正是这一次新导航。)
        if not self.win.events.loaded.wait(NAV_TIMEOUT):
            _log(f"控制台 {NAV_TIMEOUT:.0f}s 没加载完"
                 "(NavigationCompleted 未触发,浏览器进程可能已崩溃)")
            self.show_error(f"控制台页面 {NAV_TIMEOUT:.0f} 秒没加载出来"
                            "(浏览器进程可能已崩溃)。点「重试」再试一次;"
                            "不行就重启本程序")
            return
        _log(f"窗口已加载控制台:{URL}")
        # 真加载出来了 ⇒ 记住"这台机器上 WebView2 能用"(下次直接用原生窗口)。
        # ★ 但**不许把已经记下的 "edge" 翻回 "webview"**:本机原生窗口是"偶发"
        #   崩(3 次里崩 2 次),一次侥幸成功就翻回去 ⇒ 下次再崩 12 秒,来回
        #   横跳,用户感知就是"时好时坏"。想重新试原生:删 data/.shell_pref。
        if _shell_pref() != "edge":
            _set_shell_pref("webview")

    def show_error(self, reason: str) -> None:
        if self.win is None:
            return
        try:
            self.win.load_html(_error_page(reason))
        except Exception as exc:  # noqa: BLE001
            self._window_dead(f"错误页也加载失败:{exc!r}")
            return
        # ★ 同上:浏览器进程已死时 load_html 也会静默失败(窗口停在原地)。
        #   错误页都亮不起来 ⇒ 窗口已经没治了,走退出流程 + 下次换新配置。
        if not self.win.events.loaded.wait(ERR_NAV_TIMEOUT):
            self._window_dead("错误页也没加载出来(NavigationCompleted 未触发)")
            return
        _log(f"窗口显示错误页:{reason[:80]}")

    def _window_dead(self, why: str) -> None:
        """窗口已经死了(加载什么都是静默失败):记崩溃、关窗,交给 main 收尾。

        2026-10-21 实测:WebView2 浏览器进程崩了之后,load_html 抛
        InvalidOperationException("browser process crashed");也可能什么都不
        抛。两种都当没治 —— **进程内的 CoreWebView2 已经永久失效**。
        所以:
        - 关窗让 start() 返回(挂着一个死窗口比直接退出糟得多);
        - 把状态写成 "crashed:<目录>" —— 下次启动换一份**没用过**的配置;
        - main 停完服务后**直接开 Edge 应用窗口**(见 main 里的说明:
          "换进程重来"那条路在打包版里跑不通,会静默死在 import webview)。
        """
        _log(f"{why} —— 关窗走 Edge 兜底")
        self._crashed = True
        _write_state("crashed")
        self._force_exit_soon()
        try:
            self.win.destroy()
        except Exception:  # noqa: BLE001
            pass

    def _force_exit_soon(self, delay: float = 5.0) -> None:
        """保险丝:错误页都加载不了(窗口已死)时,到点还没退出就退。"""
        def _guard() -> None:
            time.sleep(delay)
            if not self._start_returned:
                _log("start() 超过 5s 没返回,强制退出")
                os._exit(1)          # noqa: SLF001 - 唯一能可靠收摊的办法
        threading.Thread(target=_guard, daemon=True).start()

    # ---- 启动流程(start(func) 调一次;「重试」可再调) ----
    def bootstrap(self) -> None:
        try:
            self._bootstrap()
        except Exception as exc:  # noqa: BLE001
            _log(f"启动流程异常:{exc!r}")
            self.show_error(f"启动器内部错误:{exc}")

    def _bootstrap(self) -> None:
        err = self.svc.start()
        if err:
            self.show_error(err)
            return
        ok, why = self.svc.wait_ready()
        if not ok:
            self.svc.stop()
            self.show_error(why)
            return
        self.show_console()
        if self.svc.owns:
            self._watch()

    def _watch(self) -> None:
        """看门狗:服务活着别烦它;它死了就换错误页 ——
        不让窗口停在 Chromium 自己的"连不上此页"(那页没有重试按钮)。

        ★ `self._closing` 为真时立刻退:那是我们自己停的服务(关窗口),
        不是崩溃(2026-10-21 实测:不查这个标志,收摊后 2 秒看门狗会在
        已销毁的窗口上弹错误页)。
        """
        while not self._closing:
            time.sleep(2)
            if self._closing:
                return
            if self.svc.died():
                self.show_error("服务在运行中停止了(退出码 "
                                f"{self.svc.proc.returncode}),看日志找原因")
                return


# ---------------------------------------------------------------- 兜底
def _find_edge() -> Path | None:
    """找 Edge(Windows 10/11 自带)。"""
    roots = [os.environ.get("ProgramFiles(x86)"),
             os.environ.get("ProgramFiles"),
             os.environ.get("LOCALAPPDATA")]
    for root in roots:
        if not root:
            continue
        p = Path(root) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
        if p.exists():
            return p
    return None


def _fallback_edge(reason: str) -> int:
    """最后手段:用 Edge 的**应用窗口**开控制台(不是浏览器标签页)。

    ★ 为什么这条能当底:`--app=` 打开的是独立窗口(没有标签栏、没有地址栏、
      没有菜单),关掉窗口 = 关掉程序;而 2026-10-21 实测:这台机器上
      WebView2 内嵌窗口反复崩(三块显示适配器 + 向日葵虚拟屏),同一台机器
      Edge 打开同一个控制台**完全正常**(服务器收到 /api/dashboard 200)。

    启动器在这里**不退出**:它守着 Edge 进程,窗口关掉就停服务
    (不然又变成"关了窗口后台还在跑"的老问题)。
    """
    _log(f"尝试 Edge 应用窗口兜底:{reason}")
    _set_shell_pref("edge")         # 记住:这台机器上原生窗口不行,下次直接走这条
    svc = _Service()
    err = svc.start()
    if err:
        svc.stop()
        _final_error(f"连服务都起不来:{err}\n日志:{LAUNCHER_LOG}")
        return 1
    ok, why = svc.wait_ready()
    if not ok:
        svc.stop()
        _final_error(f"服务没就绪:{why}\n日志:{LAUNCHER_LOG}")
        return 1
    edge = _find_edge()
    if edge is None:
        svc.stop()
        _final_error(f"找不到 Edge,原生窗口又打不开({reason})。\n"
                     f"日志:{LAUNCHER_LOG}")
        return 1
    try:
        EDGE_PROFILE.mkdir(parents=True, exist_ok=True)
        proc = subprocess.Popen(
            [str(edge), f"--app={URL}", f"--user-data-dir={EDGE_PROFILE}",
             "--no-first-run", "--no-default-browser-check",
             f"--window-size={WIN_W},{WIN_H}"],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError as exc:
        svc.stop()
        _final_error(f"Edge 也打不开:{exc}\n日志:{LAUNCHER_LOG}")
        return 1
    _log(f"Edge 应用窗口已打开(PID {proc.pid}),关窗口即停服务")
    # ★ 守窗口不能只 `proc.wait()`:Edge 会把 `--app=` 请求**交接**给已经在
    #   跑的同一个配置目录的浏览器进程,这时我们起的那个进程立刻退出、但窗口
    #   还开着 —— 只看 proc.wait() 就会在窗口还活着的时候把服务停掉,页面随即
    #   变成"连不上服务"(2026-10-22 用户看到的"一直错误"就是这个)。
    #   所以:进程活着 **或** 窗口还在,都继续守。
    while True:
        time.sleep(1.5)
        if proc.poll() is None or _find_app_windows():
            continue
        break
    _log("Edge 窗口已关闭")
    svc.stop()
    return 0


def _fallback_tk(reason: str) -> int:
    """原生窗口不可用时的兜底:tkinter 说清原因,浏览器是最后手段。

    ★ 不假装成功:窗口开不出来就是开不出来,告诉人为什么、日志在哪,
    要不要用浏览器凑一下由人决定。
    """
    _log(f"进入 tkinter 兜底:{reason}")
    svc = _Service()
    err = svc.start()
    ready = False
    if not err:
        ready, why = svc.wait_ready()
        if not ready:
            svc.stop()
            err = why
    try:
        import tkinter as tk
        from tkinter import messagebox

        root = tk.Tk()
        root.withdraw()
        msg = f"原生桌面窗口打不开:\n\n{reason}\n\n"
        if ready:
            msg += ("服务本身已经起来了。可以用浏览器打开 "
                    f"{URL} 凑一下(不推荐),或者重启本程序再试。")
        else:
            msg += f"服务也没起来:{err or '原因未知'}\n日志:{LAUNCHER_LOG}"
        go = messagebox.askyesno(TITLE, msg + "\n\n现在用浏览器打开吗?")
        root.destroy()
        if go and ready:
            import webbrowser
            webbrowser.open(URL)
            # 浏览器模式下服务没人管:留着跑,人自己关(任务管理器/关浏览器不管用)
            _log("兜底:已用浏览器打开,服务继续运行")
            return 0
        if not ready:
            return 1
        # 服务起着但人不想用浏览器:挂着等服务自然结束不如直接停
        svc.stop()
        return 0
    except Exception as exc:  # noqa: BLE001
        _log(f"tkinter 兜底也失败:{exc!r}")
        print(f"原生窗口不可用:{reason};请手动访问 {URL}")
        return 1


# ---------------------------------------------------------------- 入口
def main() -> int:
    global _CUR_STORAGE
    _log("=== 启动器启动 ===")
    # ★ 单实例:程序开着时再双击图标,应该是"把已有窗口顶到前面",
    #   不是再开一个(第二个会因 Edge 复用同一配置而静默退出,用户看到的
    #   是"双击没反应/像报错")。2026-10-22 用户实测反馈的就是这个。
    if not _acquire_single_instance():
        _log("已有一个实例在跑 —— 把它的窗口顶到前面,这次不开第二个")
        if not _focus_existing():
            _final_error("网盘资源矩阵系统已经在运行,但没找到它的窗口。\n\n"
                         "如果桌面上确实看不到它:按 Ctrl+Shift+Esc 打开任务"
                         "管理器,结束「矩阵控制台.exe」,然后重新双击图标。")
        return 0
    # ★ 选配置目录(**只换不删**):上次崩着退的就换一份没用过的 ——
    #   "删掉重建"才是崩溃的诱因(删的时候上个浏览器进程还没退干净,
    #   新实例拿到半删的配置,一 attach 就崩;2026-10-21 五次全中)。
    _CUR_STORAGE = _pick_storage()
    _write_state("running")
    _log(f"WebView2 配置目录:{_CUR_STORAGE}")
    # ★ 上次已经试出"这台机器的原生窗口不能用":直接走 Edge 应用窗口。
    #   不这么做的话,每次启动都要先卡 12 秒 × 3 次才降级 —— 用户看到的是
    #   "双击后一直没反应"。想重新试原生窗口:删掉 data/.shell_pref。
    if _shell_pref() == "edge":
        _log("按上次的结论:走 Edge 应用窗口(原生 WebView2 在本机会崩)")
        return _fallback_edge("原生窗口在本机不可用(上次已判定)")
    try:
        import webview
    except Exception as exc:  # noqa: BLE001
        return _fallback_tk(f"pywebview 不可用:{exc}")
    # ★ 必须在 create_window / start **之前**:参数要在 WebView2 环境创建前就位
    _tune_webview2()
    app = _App()
    try:
        app.win = webview.create_window(
            TITLE, html=_loading_page(), js_api=app.api,
            width=WIN_W, height=WIN_H, min_size=(960, 600))
    except Exception as exc:  # noqa: BLE001
        return _fallback_tk(f"创建原生窗口失败:{exc}")
    _log(f"窗口已创建({WIN_W}x{WIN_H}),开始启动流程")
    try:
        _CUR_STORAGE.mkdir(parents=True, exist_ok=True)
        # ★ func 跑在 pywebview 管理的线程里:GUI 初始化完之后才动窗口,
        #   比自己在外面起线程更稳(load_url 面对的是真窗口)。
        #   storage_path = 独占的 WebView2 配置目录(不跟别的宿主共用)。
        webview.start(app.bootstrap, storage_path=str(_CUR_STORAGE))
        app._start_returned = True
        app._closing = True          # 看门狗退场:下面停的是我们自己的服务
    except Exception as exc:  # noqa: BLE001
        _log(f"窗口运行失败:{exc!r}")
        app._closing = True
        app.svc.stop()
        return _fallback_tk(f"原生窗口运行失败:{exc}")
    _log("窗口已关闭")
    app.svc.stop()
    # ★ 浏览器内核崩了 ⇒ **就在这个进程里**开 Edge 应用窗口。
    #   为什么不再"换进程重来":2026-10-22 实测,打包版里 `_spawn_self()` 起
    #   的那个进程会**静默死掉** —— launcher.log 只写到"WebView2 配置目录"
    #   就没了(import webview 那一段没留下任何痕迹,--windowed 又没有 stderr),
    #   用户看到的是"双击后闪一下就没了"。而 Edge 兜底根本不用 WebView2,
    #   崩掉的控件也不影响它 ⇒ 同进程里继续走,既确定又更快(少一次冷启动)。
    if app._crashed:
        _log("浏览器内核崩溃 —— 同进程直接开 Edge 应用窗口(不再换进程重来)")
        return _fallback_edge("浏览器内核(WebView2)崩溃(本机 GPU 路径问题,"
                              "加 --disable-gpu 仍偶发)")
    _write_state("ok")               # 干净退出:下次沿用这份配置(口令不丢)
    _cleanup_storage(keep=_CUR_STORAGE)
    return 0


if __name__ == "__main__":
    # ★ --windowed 的 exe **没有 stderr**:main 里漏出来的异常会变成"双击后
    #   什么都没发生"(2026-10-22 实测过一次,查了很久)。这里兜住写进日志。
    try:
        _rc = main()
    except BaseException:                # noqa: BLE001 - 兜底就是要接住一切
        import traceback

        _log("启动器未捕获异常(这行出现就是 bug):\n" + traceback.format_exc())
        _rc = 1
    sys.exit(_rc)
