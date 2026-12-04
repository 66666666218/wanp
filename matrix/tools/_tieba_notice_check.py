#!/usr/bin/env python3
"""读贴吧通知(铃铛)里的封禁消息,找封禁天数。只读。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.adapters.tieba import _slider_hit
from app.db.database import get_session_factory
from app.db.models import Account
from app.infra.browser import open_session


def main() -> int:
    db = get_session_factory()()
    acc = db.get(Account, 4)
    db.close()
    s = open_session(acc, platform="tieba", headless=False)
    with s:
        ok = s.goto("https://tieba.baidu.com/")
        print("首页打开:", ok)
        s.human_pause(2.0, 3.0)
        if _slider_hit(s):
            print("!! 滑块墙")
            return 1
        # 点铃铛(通知)
        for sel in ("a[data-reactid] .Notification_icon", ".notification",
                    "a[href*='notification']", ".tb_header_notification"):
            try:
                s.page.click(sel, timeout=3000)
                print("点了铃铛:", sel)
                break
            except Exception:  # noqa: BLE001
                continue
        s.human_pause(2.0, 3.0)
        print("当前URL:", s.page.url)
        # dump 通知面板里的文本
        js = """() => {
          const texts = [];
          document.querySelectorAll('div,span,li,p,a').forEach(e => {
            if (e.childElementCount === 0) {
              const t = (e.textContent || '').trim();
              if (t && t.length > 4 && t.length < 150
                  && /封|禁|违规|申诉|异环/.test(t)) texts.push(t);
            }
          });
          return [...new Set(texts)].slice(0, 12);
        }"""
        hits = s.page.evaluate(js)
        print("--- 通知里封禁相关 ---")
        for h in hits:
            print(" ", h)
        if not hits:
            # 整页兜底
            body = s.page.evaluate("() => document.body.innerText.slice(0, 1500)")
            print("--- 页面文本兜底 ---")
            print(body[:800])
        shot = s.screenshot("tieba-notice")
        print("截图:", shot)
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
