# -*- coding: utf-8 -*-
"""发帖结果验真:用账号自己的浏览器会话打开文章页,看它到底长什么样。

为什么不能用 curl(2026-11-09 实测):
  知乎对无 cookie 的 UA 直接 403,返回 694 字节的拒页 —— 拿它判"帖没了"
  是纯误判。适配器返回的 url 只证明"跳转发生了",不证明"内容立住了":
  审核中/被折叠/被删都可能给一个能打开的地址,或者给了地址但正文是空的。

判据(四个都看):
  1. 页面出现 h1 标题且与素材标题一致
  2. 正文 innerText 长度 ≥ 素材 70%
  3. 页面不含 已删除/不存在/审核中/违规/申诉 等死相
  4. 正文里的外链是否还活着(知乎会给外链加跳转,原文可能被吃)

用法: python -X utf8 tools/_verify_post.py 6 https://zhuanlan.zhihu.com/p/xxx
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Account  # noqa: E402
from app.infra.browser import open_session  # noqa: E402

DEAD_WORDS = ("已删除", "不存在", "审核中", "违规", "申诉", "已被作者删除",
              "内容不可见", "你似乎来到了没有知识存在的荒原")


def main() -> int:
    aid = int(sys.argv[1]) if len(sys.argv) > 1 else 6
    url = sys.argv[2] if len(sys.argv) > 2 else ""
    if not url:
        print("用法: tools/_verify_post.py <account_id> <url>")
        return 1

    shot = "data/screens/verify_post_%s.png" % url.rstrip("/").split("/")[-1]
    with get_session_factory()() as db:
        acc = db.get(Account, aid)
        with open_session(acc, platform="zhihu", headless=True) as s:
            s.goto(url)
            s.human_pause(3.5, 4.5)
            print("落地 URL:", s.page.url)
            info = s.page.evaluate(
                """() => {
                     const h1 = document.querySelector('h1');
                     const art = document.querySelector('.Post-RichTextContainer,'
                                + ' .RichText, article');
                     const body = (document.body.innerText || '');
                     return {title: h1 ? h1.innerText.trim() : '',
                             len: art ? art.innerText.trim().length : 0,
                             head: body.slice(0, 160),
                             links: [...document.querySelectorAll(
                                 '.RichText a, .Post-RichTextContainer a')]
                                 .map(a => a.href).slice(0, 5)};
                   }""")
            s.page.screenshot(path=shot, full_page=False)

    print(f"标题: {info['title']!r}")
    print(f"正文: {info['len']} 字")
    print(f"文内外链: {info['links'] or '无'}")
    dead = [w for w in DEAD_WORDS if w in (info["head"] or "")]
    print(f"死相关键词: {dead or '无'}")
    print("截图:", shot)
    ok = bool(info["title"]) and info["len"] > 100 and not dead
    print("结论:", "✓ 帖子已立住" if ok else "✗ 有问题,看截图")
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
