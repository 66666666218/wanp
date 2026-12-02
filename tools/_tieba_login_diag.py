# -*- coding: utf-8 -*-
"""诊断:贴吧浏览器会话的登录态到底丢在哪一环。

链路:凭据解密 → cookies_for → context.add_cookies → 页面读取
每一步都留下证据,定位"BDUSS 协议路活着、网页却没登录"断在哪。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vendor._compat import _default_logging, get_logger

_default_logging()
log = get_logger("tieba_login_diag")


def main() -> int:
    from app.db.database import get_session_factory
    from app.db.models import Account
    from app.infra.browser import cookies_for, open_session
    from app.infra.credentials import credential_of

    db = get_session_factory()()
    try:
        acc = db.get(Account, 4)
        bduss = credential_of(acc, "bduss")
    finally:
        db.close()
    print(f"BDUSS len={len(bduss)}")

    cookies = cookies_for("tieba", bduss)
    print(f"cookies_for → {[(c['name'], c['domain']) for c in cookies]}")

    s = open_session(acc, platform="tieba")
    with s:
        # 1) 注入后立刻回读 context cookie
        ctx_cookies = s._ctx.cookies("https://tieba.baidu.com")
        names = [c["name"] for c in ctx_cookies]
        print(f"context 里 tieba 域 cookie: {names}")
        print(f"BDUSS 在 context 里: {'BDUSS' in names}")

        # 2) 打开吧页,看页面上的登录态
        from urllib.parse import quote

        url = f"https://tieba.baidu.com/f?kw={quote('考研')}"
        print(f"goto {url} → {s.goto(url)}")
        s.human_pause(2.0, 3.0)
        doc_cookie = s.page.evaluate("() => document.cookie") or ""
        print(f"document.cookie 含 BDUSS: {'BDUSS' in doc_cookie}")
        print(f"document.cookie 前 200: {doc_cookie[:200]}")
        # 页面判定:新 UI 右上角,登录后是头像/用户名,未登录是"登录"按钮
        has_login_btn = s.wait_for("text=登录", timeout=2000)
        print(f"页面有'登录'按钮: {has_login_btn}")
        # passport 判定(最权威):passport.baidu.com 的中心化接口
        try:
            js = ("() => fetch('https://passport.baidu.com/center/"
                  "login/api/check', {credentials:'include'})"
                  ".then(r=>r.text())")
            r = s.page.evaluate(js)
            print(f"passport check: {str(r)[:200]}")
        except Exception as exc:  # noqa: BLE001
            print(f"passport check 失败: {exc}")
        shot = s.screenshot("login-diag")
        print(f"截图: {shot}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
