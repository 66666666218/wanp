"""桌面窗口外壳（`qqdrive.webui.window`）与无控制台 stdio 的回归测试。

钉三类事：

  ① **开不了窗口时必须能降级**：没装 pywebview、或者机器上没有 WebView2 运行时，
     不能直接崩 —— 要给出人话原因，并退回"用系统浏览器打开"。
  ② **`target="_blank"` 的外链只能走 http/https**：这个接口挂在页面上，
     别让它变成任意协议的启动器（`file:` / `cmd:` / `javascript:` 一律拒）。
  ③ **`--windowed` 下没有 stdout**：`_setup_stdio()` 必须把流接进 `data/ui.log`，
     否则采集/发帖线程里随便一个 `print()` 就抛 `AttributeError`（表现是"跑到一半停了"）。
"""

from __future__ import annotations

import io
import sys
import types

import pytest

from qqdrive.webui import server as S
from qqdrive.webui import window as W

# ---------- 可用性探测 ----------


def test_not_available_gives_reason(monkeypatch):
    """没装 pywebview：返回 (False, 人话)，不抛异常。"""

    def boom() -> object:
        raise W.WindowError("没有 pywebview：No module named 'webview'")

    monkeypatch.setattr(W, "_import", boom)
    ok, why = W.available()
    assert ok is False
    assert "pywebview" in why


@pytest.mark.skipif(sys.platform != "win32", reason="WebView2 只在 Windows")
def test_webview2_version_shape():
    """装了 WebView2 的机器上要能读出 `x.y.z` 形式的版本号。

    没装也允许（老 Win10）：此时返回空串，由 `available()` 给出安装提示。
    """
    v = W.webview2_version()
    assert v == "" or all(p.isdigit() for p in v.split(".")[:3])


def test_webview2_absent_is_reported(monkeypatch):
    """Windows 上没有 WebView2 时，`available()` 要说清缺什么。"""
    monkeypatch.setitem(sys.modules, "webview", types.ModuleType("webview"))
    monkeypatch.setattr(W, "webview2_version", lambda: "")
    if sys.platform != "win32":
        pytest.skip("只在 Windows 上校验 WebView2 缺失分支")
    ok, why = W.available()
    assert ok is False
    assert "WebView2" in why


# ---------- 外链桥 ----------


@pytest.mark.parametrize("url", [
    "file:///C:/Windows/System32/cmd.exe",
    "javascript:alert(1)",
    "cmd:C:\\Windows\\System32\\calc.exe",
    "not-a-url",
    "",
])
def test_bridge_rejects_dangerous_schemes(url, monkeypatch):
    """只放行 http/https，其它协议一律拒（这个接口是页面能直接调的）。"""
    called = []
    monkeypatch.setattr("webbrowser.open", lambda u: called.append(u) or True)
    assert W._Bridge().open_external(url) is False
    assert called == []


@pytest.mark.parametrize("url", ["https://q.qq.com/x", "http://127.0.0.1:8765/static/reward.jpg"])
def test_bridge_opens_http(url, monkeypatch):
    called = []
    monkeypatch.setattr("webbrowser.open", lambda u: called.append(u) or True)
    assert W._Bridge().open_external(url) is True
    assert called == [url]


def test_bridge_swallows_browser_errors(monkeypatch):
    """系统里没有默认浏览器时，不能把异常抛回页面（点一下链接就炸）。"""

    def boom(_u: str) -> bool:
        raise OSError("no browser")

    monkeypatch.setattr("webbrowser.open", boom)
    assert W._Bridge().open_external("https://example.com") is False


# ---------- 无控制台的 stdio ----------


def test_setup_stdio_redirects_to_log(tmp_path, monkeypatch):
    """`sys.stdout is None`（--windowed）时要接进 `data/ui.log`。"""
    monkeypatch.setattr(S.D, "app_root", lambda: str(tmp_path))
    old_out, old_err = sys.stdout, sys.stderr
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    try:
        S._setup_stdio()
        assert sys.stdout is not None
        assert sys.stderr is not None
        print("窗口模式照样能打印 ✅", flush=True)
    finally:
        monkeypatch.setattr(sys, "stdout", old_out)
        monkeypatch.setattr(sys, "stderr", old_err)

    log = tmp_path / "data" / "ui.log"
    assert log.is_file()
    assert "窗口模式照样能打印" in log.read_text(encoding="utf-8")


def test_setup_stdio_tees_console_and_file(tmp_path, monkeypatch):
    """冻结（exe）后要**双写**：控制台照旧，同时必须落 `data/ui.log`。

    只写文件会丢掉源码调试时的即时输出；只写控制台则窗口模式下什么都留不下。
    """
    monkeypatch.setattr(S.D, "app_root", lambda: str(tmp_path))
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)
    monkeypatch.setattr(sys, "stderr", buf)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    S._setup_stdio()
    print("两个地方都要有这行")
    sys.stdout.flush()

    assert "两个地方都要有这行" in buf.getvalue()
    log = tmp_path / "data" / "ui.log"
    assert "两个地方都要有这行" in log.read_text(encoding="utf-8")


def test_tee_survives_broken_stream(tmp_path, monkeypatch):
    """控制台流坏掉（写就抛）时，日志文件仍然要拿到完整内容。"""

    class Broken:
        def write(self, _d):
            raise OSError("控制台没了")

        def flush(self):
            raise OSError("控制台没了")

    monkeypatch.setattr(S.D, "app_root", lambda: str(tmp_path))
    monkeypatch.setattr(sys, "stdout", Broken())
    monkeypatch.setattr(sys, "stderr", Broken())
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    S._setup_stdio()
    print("坏流也不许丢这行")
    sys.stdout.flush()

    assert "坏流也不许丢这行" in (tmp_path / "data" / "ui.log").read_text(encoding="utf-8")


def test_log_stream_rotates_when_huge(tmp_path, monkeypatch):
    """`ui.log` 超过 8 MB 只留一份旧的（别让日志无限长下去）。"""
    monkeypatch.setattr(S.D, "app_root", lambda: str(tmp_path))
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    big = tmp_path / "data" / "ui.log"
    big.write_bytes(b"x" * (8 * 1024 * 1024 + 1))

    stream = S._log_stream()
    assert stream is not None
    stream.close()
    assert (tmp_path / "data" / "ui1.log").is_file() or (tmp_path / "data" / "ui.1.log").is_file()
    assert big.stat().st_size == 0


# ---------- 启动模式选择 ----------


@pytest.fixture
def modes(monkeypatch, tmp_path):
    """把 `main()` 里那些"真要动手"的东西全部换成记录器。"""
    seen: dict = {}
    monkeypatch.setattr(S.D, "app_root", lambda: str(tmp_path))
    monkeypatch.setattr(S.D, "bootstrap", list)
    monkeypatch.setattr(S.os, "chdir", lambda _p: None)
    monkeypatch.setattr(S, "serve", lambda **kw: seen.update(kw))
    monkeypatch.setattr(S, "_say", lambda _m: None)

    # `main()` 会在函数内 `from qqdrive.core.config import load_dotenv`：
    # 真跑会把仓库根目录的 `.env` 读进来（污染整场测试的环境变量），必须换掉。
    from qqdrive.core import config as CC

    monkeypatch.setattr(CC, "load_dotenv", lambda _p: None, raising=False)
    return seen


def test_default_is_window(modes, monkeypatch):
    monkeypatch.setattr(W, "available", lambda: (True, ""))
    assert S.main([]) == 0
    assert modes["ui"] == "window"


def test_window_unavailable_falls_back_to_browser(modes, monkeypatch):
    monkeypatch.setattr(W, "available", lambda: (False, "没装 WebView2 运行时"))
    assert S.main([]) == 0
    assert modes["ui"] == "browser"


def test_flags(modes, monkeypatch):
    monkeypatch.setattr(W, "available", lambda: (True, ""))
    assert S.main(["--browser"]) == 0
    assert modes["ui"] == "browser"
    assert S.main(["--no-browser"]) == 0
    assert modes["ui"] == "none"
