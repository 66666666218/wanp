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


# ---------- `--daily`：计划任务入口 ----------
#
# A 方案（2026-10-17）：计划任务不再跑仓库里的 `tools/daily.bat`，而是跑
# **安装目录的 exe** `--daily`。为什么：以前自动发帖写仓库的 `data/`、
# 界面读安装目录的 `data/`，同一台机器两套数据，窗口里的记录永远停在
# "装软件那一刻"。


def test_daily_dispatches_before_any_ui(modes, monkeypatch):
    """`--daily` 必须在 `_setup_stdio` / argparse 之前分出去。

    否则 stdout 会被接到 `data/ui.log`，而这一轮的日志必须进
    `data/daily/run.log`（界面的轮次表读的是后者）。
    """
    seen: dict = {}
    monkeypatch.setattr(S, "_run_daily", lambda extra: seen.setdefault("extra", extra) or 0)
    monkeypatch.setattr(S, "_setup_stdio", lambda: seen.setdefault("stdio", True))

    assert S.main(["--daily"]) == 0
    assert seen.get("extra") == []
    assert "stdio" not in seen          # 没走界面那条路
    assert "ui" not in modes            # 也没起 HTTP 服务


def test_daily_passes_extra_args(modes, monkeypatch):
    """`--daily --stages alive` 要能把后面的参数原样转给 CLI。"""
    seen: dict = {}
    monkeypatch.setattr(S, "_run_daily", lambda extra: seen.setdefault("extra", extra) or 0)
    S.main(["--daily", "--stages", "alive"])
    assert seen["extra"] == ["--stages", "alive"]


def test_daily_flag_position_does_not_matter(modes, monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(S, "_run_daily", lambda extra: seen.setdefault("extra", extra) or 0)
    S.main(["--stages", "sync", "--daily"])
    assert seen["extra"] == ["--stages", "sync"]


@pytest.fixture
def daily_env(tmp_path, monkeypatch):
    """把一轮的数据根/日志路径都指到 tmp，别碰仓库的 `data/`。"""
    log = tmp_path / "data" / "daily" / "run.log"
    monkeypatch.setattr(S.D, "app_root", lambda: str(tmp_path))
    monkeypatch.setattr(S.os, "chdir", lambda _p: None)
    monkeypatch.setattr(S.P, "log_path", lambda: log)

    from qqdrive.core import config as CC

    monkeypatch.setattr(CC, "load_dotenv", lambda _p: None, raising=False)
    return log


def test_daily_writes_header_and_exit_code(daily_env, monkeypatch):
    """一轮的骨架：开头 `===== run at ... =====`、结尾 `exit=N`，全在同一个文件。

    这两行少一行，界面就会把跑完的轮次显示成"没跑"或"中断"。
    """
    import qqdrive.cli as C

    monkeypatch.setattr(C, "main", lambda argv: 0)
    assert S._run_daily([]) == 0

    text = daily_env.read_text(encoding="utf-8")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    assert lines[0].startswith("===== run at ")
    assert lines[-1] == "exit=0"


def test_daily_propagates_failure_code(daily_env, monkeypatch):
    import qqdrive.cli as C

    monkeypatch.setattr(C, "main", lambda argv: 1)
    assert S._run_daily([]) == 1
    assert daily_env.read_text(encoding="utf-8").rstrip().endswith("exit=1")


def test_daily_survives_crash_and_still_closes_the_round(daily_env, monkeypatch):
    """崩了也必须留下 `exit=1` 和栈 —— 否则 run.log 缺尾巴，
    界面把这一轮判成"中断"，而真正的原因（异常）一个字都看不到。"""
    import qqdrive.cli as C

    def boom(_argv):
        raise RuntimeError("素材源炸了")

    monkeypatch.setattr(C, "main", boom)
    assert S._run_daily([]) == 1

    text = daily_env.read_text(encoding="utf-8")
    assert "RuntimeError: 素材源炸了" in text
    assert text.rstrip().endswith("exit=1")


def test_daily_restores_streams(daily_env, monkeypatch):
    """跑完要把 stdout/stderr 还回去 —— 不还，后面所有 print 都进了日志文件。"""
    import qqdrive.cli as C

    out, err = sys.stdout, sys.stderr
    monkeypatch.setattr(C, "main", lambda argv: 0)
    S._run_daily([])
    assert sys.stdout is out
    assert sys.stderr is err


def test_daily_captures_cli_buffer_writes(daily_env, monkeypatch):
    """CLI 的 `_out()` / `_err()` 走的是 `sys.stdout.buffer.write(bytes)`。

    这些行必须也进 run.log —— 否则一轮跑完，日志里只剩自己写的头尾两行，
    看着像"跑了个空轮"（2026-10-17 实测发现 `_Tee.buffer` 只返回第一个流）。
    """
    import qqdrive.cli as C

    def fake(_argv):
        sys.stdout.buffer.write(b"=== [tui] ===\n")
        sys.stderr.buffer.write(b"   hello\n")
        return 0

    monkeypatch.setattr(C, "main", fake)
    assert S._run_daily([]) == 0

    text = daily_env.read_text(encoding="utf-8")
    assert "=== [tui] ===" in text
    assert "   hello" in text
    assert text.rstrip().endswith("exit=0")


def test_tee_buffer_fans_out():
    """`_Tee.buffer` 必须写进**每一个**流，不是只第一个。"""
    a, b = io.BytesIO(), io.BytesIO()
    s1 = io.TextIOWrapper(a, encoding="utf-8", write_through=True)
    s2 = io.TextIOWrapper(b, encoding="utf-8", write_through=True)
    S._Tee(s1, s2).buffer.write(b"x")
    assert a.getvalue() == b"x"
    assert b.getvalue() == b"x"
