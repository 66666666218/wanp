# -*- coding: utf-8 -*-
"""探微博登录弹层(第二步):点「登录/注册」之后二维码长什么样。

第一步看到的是游客首页(cookie 已失效),没有 canvas、没有二维码容器 ——
说明微博的登录入口是**弹层**,不是独立登录页。那就要先点开再找。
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
        if not s.goto("https://weibo.com/"):
            print("✗ 首页打不开")
            return 2
        s.human_pause(3.0, 4.0)
        clicked = s.page.evaluate("""() => {
          const want = ['登录/注册', '登录', '注册'];
          for (const w of want) {
            for (const el of document.querySelectorAll('a,button,div,span')) {
              const t = (el.textContent || '').trim();
              if (t === w) {
                const r = el.getBoundingClientRect();
                if (r.width > 10 && r.height > 10) {
                  el.click();
                  return w + '@' + Math.round(r.x) + ',' + Math.round(r.y);
                }
              }
            }
          }
          return '';
        }""")
        print(f"[1] 点击:{clicked or '(没找到登录入口)'}")
        s.human_pause(3.5, 4.5)

        info = s.page.evaluate("""() => {
          const out = {url: location.href, canvas: [], img: [], iframe: [], qr: []};
          document.querySelectorAll('canvas').forEach(e => {
            const r = e.getBoundingClientRect();
            if (r.width > 40) out.canvas.push({w: Math.round(r.width),
              h: Math.round(r.height), cls: (e.className || '').slice(0, 40)});
          });
          document.querySelectorAll('img').forEach(e => {
            const r = e.getBoundingClientRect();
            const src = (e.src || '').slice(0, 60);
            if (r.width > 100 && r.height > 100)
              out.img.push({w: Math.round(r.width), h: Math.round(r.height), src});
          });
          document.querySelectorAll('iframe').forEach(e => {
            const r = e.getBoundingClientRect();
            out.iframe.push({src: (e.src || '').slice(0, 80),
                             w: Math.round(r.width), h: Math.round(r.height)});
          });
          ['[class*=qrcode i]', '[class*=qr i]', '[class*=scan i]',
           '[class*=login i]'].forEach(sel => {
            document.querySelectorAll(sel).forEach(e => {
              const r = e.getBoundingClientRect();
              if (r.width > 60 && r.height > 60) out.qr.push({
                sel, cls: (e.className || '').toString().slice(0, 50),
                w: Math.round(r.width), h: Math.round(r.height)});
            });
          });
          return out;
        }""")
        for k, v in info.items():
            print(f"[{k}] {v}")
        s.page.screenshot(path="data/screens/weibo_login_layer.png", full_page=False)
        print("[截图] data/screens/weibo_login_layer.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
