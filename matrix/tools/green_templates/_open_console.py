# -*- coding: utf-8 -*-
"""等主服务真的起来,再打开浏览器(避免客户先看到"无法访问")。

由 启动.bat / 启动.exe 拉起,开完自动退出,不占进程。

★ 免密登录:从同目录 .env 读出 WEB_PASSWORD,拼成 ?pwd=xxx 打开,
  前端接管后立刻从地址栏抹掉。客户从头到尾不需要知道口令长什么样。
  读不到 .env 就退回裸地址(前端会提示口令在哪),不让启动失败。
"""
import time
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

BASE = "http://127.0.0.1:9006/"
ROOT = Path(__file__).resolve().parent
DEADLINE = time.time() + 180


def _pwd() -> str:
    """读 .env 里的 WEB_PASSWORD。任何异常都当"没有口令",不阻塞启动。"""
    try:
        for ln in (ROOT / ".env").read_text(encoding="utf-8", errors="replace").splitlines():
            if ln.strip().startswith("WEB_PASSWORD="):
                return ln.split("=", 1)[1].strip()
    except Exception:
        pass
    return ""


def _url() -> str:
    p = _pwd()
    return BASE + ("?pwd=" + urllib.parse.quote(p) if p else "")


while time.time() < DEADLINE:
    try:
        with urllib.request.urlopen(BASE + "api/health", timeout=2) as r:
            if r.status < 500:
                webbrowser.open(_url())
                break
    except Exception:
        try:
            # 老包没有 /api/health 时退回根路径探测
            with urllib.request.urlopen(BASE, timeout=2) as r:
                if r.status < 500:
                    webbrowser.open(_url())
                    break
        except Exception:
            time.sleep(1.5)
