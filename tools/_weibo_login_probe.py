# -*- coding: utf-8 -*-
"""探微博登录页的二维码元素(只读,不登录)。

`tools/scan_login.py` 的 `_QR_SEL` 只配了知乎。微博 PC 登录页有多个版本
(扫码/账密/短信),二维码容器不一定叫同一个名字 —— 所以先看真实 DOM,
再决定选择器,别凭印象写。
"""
from __future__ import annotations

import sys

from app.db.database import get_session_factory
from app.db.models import Account
from app.infra.browser import open_session


def main() -> int:
    with get_session_factory()() as db:
        acc = db.get(Account, 3)
    with open_session(acc, platform="weibo", headless=False) as s:
        if not s.goto("https://weibo.com/login.php"):
            print("✗ 登录页打不开")
            return 2
        s.human_pause(3.0, 4.0)
        info = s.page.evaluate("""() => {
          const out = {canvas: [], img: [], qrBox: [], texts: []};
          document.querySelectorAll('canvas').forEach((e, i) => {
            const r = e.getBoundingClientRect();
            out.canvas.push({i, w: Math.round(r.width), h: Math.round(r.height),
                             cls: (e.className || '').slice(0, 40)});
          });
          document.querySelectorAll('img').forEach((e, i) => {
            const r = e.getBoundingClientRect();
            const src = (e.src || '').slice(0, 80);
            if (r.width > 60 && r.height > 60)
              out.img.push({i, w: Math.round(r.width), h: Math.round(r.height), src});
          });
          ['[class*=qrcode i]', '[id*=qrcode i]', '[class*=qr i]',
           '[class*=scan i]'].forEach(sel => {
            document.querySelectorAll(sel).forEach(e => {
              const r = e.getBoundingClientRect();
              if (r.width > 40) out.qrBox.push({
                sel, cls: (e.className || '').toString().slice(0, 50),
                w: Math.round(r.width), h: Math.round(r.height)});
            });
          });
          document.querySelectorAll('div,span,a,li').forEach(e => {
            const t = (e.textContent || '').trim();
            if (t && t.length < 12 &&
                /扫码|二维码|APP|密码登录|短信|验证码/.test(t)) out.texts.push(t);
          });
          out.texts = [...new Set(out.texts)].slice(0, 12);
          out.url = location.href;
          return out;
        }""")
        for k, v in info.items():
            print(f"[{k}] {v}")
        shot = "data/screens/weibo_login_page.png"
        s.page.screenshot(path=shot, full_page=False)
        print(f"[截图] {shot}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
