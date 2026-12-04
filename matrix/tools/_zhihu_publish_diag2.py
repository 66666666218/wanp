#!/usr/bin/env python3
"""精确发布实验:打开草稿 → dump 所有"发布"元素 → 只点右下角真按钮。"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db.database import get_session_factory
from app.db.models import Account
from app.infra.browser import open_session

DRAFT = "https://zhuanlan.zhihu.com/p/2101296614975477145/edit"


def main() -> int:
    db = get_session_factory()()
    acc = db.get(Account, 2)
    db.close()
    s = open_session(acc, platform="zhihu", headless=False)
    with s:
        s.goto(DRAFT)
        s.human_pause(3.5, 5.0)
        print("打开:", s.page.url[:70])
        # 1) dump 所有含"发布"的按钮
        js = """() => [...document.querySelectorAll('button')]
          .filter(b => /发布/.test((b.textContent || '').trim()))
          .map(b => {
            const r = b.getBoundingClientRect();
            return b.tagName + '.' + String(b.className).slice(0, 45)
              + ' |"' + b.textContent.trim().slice(0, 10) + '"'
              + ' vis=' + (r.width > 0 && r.height > 0)
              + ' pos=' + Math.round(r.x) + ',' + Math.round(r.y)
              + ' disabled=' + b.disabled;
          }).join('\\n')"""
        print("--- 含『发布』的按钮 ---")
        print(s.page.evaluate(js))
        # 2) 精确点击右下角蓝色发布按钮(排除 发布设置,要求可见)
        clicked = s.page.evaluate("""() => {
          const btns = [...document.querySelectorAll('button')]
            .filter(b => (b.textContent || '').trim() === '发布')
            .filter(b => { const r = b.getBoundingClientRect();
                           return r.width > 0 && r.height > 0; })
            .filter(b => !b.disabled);
          if (!btns.length) return 'NO-CLICKABLE-BUTTON';
          // 取最靠右下角的(发布按钮在页面右下)
          btns.sort((a, b) => {
            const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
            return (rb.x + rb.y) - (ra.x + ra.y);
          });
          const b = btns[0];
          b.click();
          return 'clicked ' + b.className + ' @'
            + Math.round(b.getBoundingClientRect().x) + ','
            + Math.round(b.getBoundingClientRect().y);
        }""")
        print("点击结果:", clicked)
        # 3) 观测 12 秒
        for i in range(12):
            time.sleep(1)
            u = s.page.url
            toast = s.page.evaluate("""() => {
              const out = [];
              document.querySelectorAll('.Toast, [class*=toast], '
                + '[class*=essage], .Modal').forEach(e => {
                const t = (e.textContent || '').trim().replace(/\\s+/g, ' ');
                if (t) out.push(t.slice(0, 60));
              });
              return out.slice(0, 3);
            }""")
            if i % 2 == 0 or '/edit' not in u:
                print(f"{i+1}s url={u[:70]} toast={toast}")
            if '/edit' not in u:
                break
        s.screenshot("diag2-final")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
