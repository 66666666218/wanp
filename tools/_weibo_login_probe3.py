# -*- coding: utf-8 -*-
"""探微博登录弹层(第三步):真实点击 + passport 登录域兜底。

前两步的教训:
  · `weibo.com/login.php` 会重定向到游客首页(newlogin),没有二维码容器;
  · DOM `.click()` 点了「登录/注册」也没反应 —— 与知乎同一个坑:
    React 合成事件不认 DOM click,必须真实鼠标事件。
所以这里用 Playwright 原生 click(它发真实事件),并直接试 passport 登录域。
"""
from __future__ import annotations

import sys

from app.db.database import get_session_factory
from app.db.models import Account
from app.infra.browser import open_session

_DUMP = """() => {
  const out = {url: location.href, canvas: [], img: [], qr: [], texts: []};
  document.querySelectorAll('canvas').forEach(e => {
    const r = e.getBoundingClientRect();
    if (r.width > 40) out.canvas.push({w: Math.round(r.width),
      h: Math.round(r.height), cls: (e.className || '').toString().slice(0, 40)});
  });
  document.querySelectorAll('img').forEach(e => {
    const r = e.getBoundingClientRect();
    const src = (e.src || '').slice(0, 70);
    if (r.width > 80 && r.height > 80 && r.width < 320 && r.height < 320)
      out.img.push({w: Math.round(r.width), h: Math.round(r.height), src});
  });
  ['[class*=qrcode i]', '[class*=qr i]', '[class*=scan i]'].forEach(sel => {
    document.querySelectorAll(sel).forEach(e => {
      const r = e.getBoundingClientRect();
      if (r.width > 60) out.qr.push({sel,
        cls: (e.className || '').toString().slice(0, 44),
        w: Math.round(r.width), h: Math.round(r.height)});
    });
  });
  document.querySelectorAll('div,span,a,button').forEach(e => {
    const t = (e.textContent || '').trim();
    if (t && t.length < 14 && /扫码|二维码|APP 扫码|密码登录|短信登录/.test(t))
      out.texts.push(t);
  });
  out.texts = [...new Set(out.texts)].slice(0, 10);
  return out;
}"""


def dump(s, tag: str) -> None:
    info = s.page.evaluate(_DUMP)
    for k, v in info.items():
        print(f"  [{k}] {v}")


def main() -> int:
    with get_session_factory()() as db:
        acc = db.get(Account, 3)
    with open_session(acc, platform="weibo", headless=False) as s:
        # A. 直接进 passport 登录域(微博扫码的"正门")
        for url in ("https://passport.weibo.com/sso/signin?entry=miniblog&source=miniblog",
                    "https://weibo.com/"):
            print(f"[A] 打开 {url}")
            if not s.goto(url):
                print("    打不开")
                continue
            s.human_pause(3.0, 4.0)
            if "weibo.com/" in s.page.url and "passport" not in s.page.url:
                # 游客首页:用 Playwright 原生点击「登录/注册」(真实事件)
                try:
                    loc = s.page.get_by_text("登录/注册", exact=True).first
                    loc.click(timeout=8000)
                    print("    已原生点击「登录/注册」")
                    s.human_pause(3.0, 4.0)
                except Exception as exc:  # noqa: BLE001
                    print(f"    点击失败:{type(exc).__name__} {str(exc)[:80]}")
            print(f"[B] 当前页 {s.page.url}")
            dump(s, "B")
            n_canvas = s.page.locator("canvas").count()
            n_qr = s.page.locator("[class*=qrcode i], [class*=qr i]").count()
            print(f"    canvas={n_canvas} qr容器={n_qr}")
            if n_canvas or n_qr:
                s.page.screenshot(path="data/screens/weibo_login_ok.png")
                print("    ✓ 找到二维码容器,截图 data/screens/weibo_login_ok.png")
                break
        else:
            s.page.screenshot(path="data/screens/weibo_login_fail.png")
            print("✗ 两种入口都没拿到二维码容器,截图 data/screens/weibo_login_fail.png")
            return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
