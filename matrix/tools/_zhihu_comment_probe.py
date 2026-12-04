#!/usr/bin/env python3
"""摸知乎专栏页的评论框 DOM(校准 Auto-Bump 选择器)。只读。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db.database import get_session_factory
from app.db.models import Account
from app.infra.browser import open_session

URL = "https://zhuanlan.zhihu.com/p/2101292780794406287"


def main() -> int:
    db = get_session_factory()()
    acc = db.get(Account, 2)
    db.close()
    s = open_session(acc, platform="zhihu", headless=False)
    with s:
        ok = s.goto(URL)
        print("打开:", ok, s.page.url[:60])
        s.human_pause(3.0, 4.5)
        # 1) 找现有选择器
        cur = s.page.locator(".CommentEditor div[contenteditable='true']")
        print("旧选择器命中:", cur.count())
        # 2) dump 页面上所有 contenteditable / 评论区相关元素
        js = """() => {
          const out = [];
          document.querySelectorAll("[contenteditable='true'],textarea,"
              + "[class*='omment']").forEach(e => {
            const r = e.getBoundingClientRect();
            out.push(e.tagName + '.' + String(e.className).slice(0, 60)
              + ' ph="' + (e.getAttribute('placeholder')
                 || e.getAttribute('data-placeholder') || '') + '"'
              + ' vis=' + (r.width > 0 && r.height > 0)
              + ' txt="' + (e.textContent || '').trim().slice(0, 20) + '"');
          });
          return out.slice(0, 15);
        }"""
        for line in s.page.evaluate(js):
            print("  ", line)
        # 3) 评论入口按钮
        js2 = """() => [...document.querySelectorAll('button,div,span,a')]
          .filter(e => e.childElementCount === 0
                 && /评论/.test((e.textContent || '').trim())
                 && (e.textContent || '').trim().length <= 8)
          .slice(0, 8)
          .map(e => e.tagName + '.' + String(e.className).slice(0, 40)
               + '|"' + (e.textContent || '').trim() + '"')
          .join('\\n')"""
        print("--- 评论入口按钮 ---")
        print(s.page.evaluate(js2))
        shot = s.screenshot("zhihu-comment-dom")
        print("截图:", shot)
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
