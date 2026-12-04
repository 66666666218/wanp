#!/usr/bin/env python3
"""找贴吧封禁天数:系统消息页 + 移动版我的页。只读。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.adapters.tieba import _slider_hit
from app.db.database import get_session_factory
from app.db.models import Account
from app.infra.browser import open_session

URLS = [
    ("系统消息(旧版)", "https://tieba.baidu.com/i/i/message"),
    ("移动版我的", "https://tieba.baidu.com/mo/q/myForum"),
    ("移动版主页", "https://tieba.baidu.com/mo/"),
]


def dump(s, tag: str) -> None:
    js = """() => {
      const texts = [];
      document.querySelectorAll('div,span,li,p,a').forEach(e => {
        if (e.childElementCount === 0) {
          const t = (e.textContent || '').trim();
          if (t && t.length > 4 && t.length < 160
              && /封|禁|违规|申诉/.test(t)) texts.push(t);
        }
      });
      return [...new Set(texts)].slice(0, 12);
    }"""
    hits = s.page.evaluate(js)
    print(f"--- [{tag}] 封禁相关 ---")
    for h in hits:
        print(" ", h)
    if not hits:
        body = s.page.evaluate("() => document.body.innerText")
        idx = body.find("封")
        print(f"  (无关键词;页面文本 300 字)")
        print(" ", body[:300].replace("\n", " | ")[:300])


def main() -> int:
    db = get_session_factory()()
    acc = db.get(Account, 4)
    db.close()
    s = open_session(acc, platform="tieba", headless=False)
    with s:
        for tag, url in URLS:
            try:
                ok = s.goto(url)
                s.human_pause(2.0, 3.0)
                print(f"[{tag}] {url} -> {ok}  URL: {s.page.url[:70]}")
                if _slider_hit(s):
                    print("  !! 滑块墙,跳过")
                    continue
                dump(s, tag)
            except Exception as exc:  # noqa: BLE001
                print(f"[{tag}] 失败: {str(exc)[:80]}")
        shot = s.screenshot("tieba-ban-days")
        print("截图:", shot)
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
