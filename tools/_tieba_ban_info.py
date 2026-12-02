#!/usr/bin/env python3
"""查贴吧吧务封禁详情:封几天、有没有网上申诉入口。

用账号 #4 的持久化登录档案开「异环内鬼」吧页,
抓封禁横幅文本(一般写"封禁 N 天")+ 截图存证。
只读不写,不做任何提交动作。
"""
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
        ok = s.goto("https://tieba.baidu.com/f?kw=异环内鬼")
        print("吧页打开:", ok)
        s.human_pause(2.0, 3.5)
        if _slider_hit(s):
            print("!! 滑块墙,出口又被风控,稍后重试")
            return 1
        # 抓页面上的封禁相关文本
        js = """() => {
          const hits = [];
          const walk = (node) => {
            if (!node) return;
            if (node.nodeType === 3) {
              const t = (node.textContent || '').trim();
              if (t && /封禁|违规|申诉|解封/.test(t) && t.length < 120) {
                hits.push(t);
              }
              return;
            }
            for (const c of node.childNodes) walk(c);
          };
          walk(document.body);
          return [...new Set(hits)].slice(0, 10);
        }"""
        hits = s.page.evaluate(js)
        print("--- 封禁相关文本 ---")
        for h in hits:
            print(" ", h)
        # 找申诉链接/按钮
        js2 = """() => [...document.querySelectorAll('a,button,div,span')]
          .filter(e => /申诉/.test((e.textContent || '').trim())
                   && (e.textContent || '').trim().length <= 12)
          .slice(0, 5)
          .map(e => e.tagName + '|' + String(e.className).slice(0, 40)
               + '|' + (e.getAttribute('href') || ''))
          .join('\\n')"""
        print("--- 申诉入口 ---")
        print(s.page.evaluate(js2) or "(页面上没有申诉入口)")
        shot = s.screenshot("tieba-ban-info")
        print("截图:", shot)
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
