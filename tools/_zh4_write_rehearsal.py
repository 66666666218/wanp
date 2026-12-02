# -*- coding: utf-8 -*-
"""写作通道彩排:新号到底能不能把字写进知乎编辑器(不点发布)。

为什么要这一步(2026-11-09):
  两个知乎老号的死法都是"编辑器静默不挂载"(验证墙的静默形态) ——
  点发布之前没有任何报错,发帖链路要到最后一秒才知道完了。
  新号 #6 今天刚接入,必须先回答一个问题:**这个号能写吗**。
  能写,后面的 warm 分只是时间问题;不能写,现在就该知道。

本脚本**只填不发布**:
  1. 进 zhuanlan.zhihu.com/write
  2. 等编辑器挂载(复用适配器校准过的选择器)
  3. 填标题 + 正文前若干字
  4. 回读校验(标题框值 / 正文 innerText 长度)
  5. 截图取证 → 退出(不点发布,草稿由人手删或留着当素材)

用法:
  python -X utf8 tools/_zh4_write_rehearsal.py 6
  python -X utf8 tools/_zh4_write_rehearsal.py 6 --text "自定义正文"
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.adapters.zhihu import (  # noqa: E402
    _ZH_BODY_SELECTORS,
    _ZH_EDITOR_SELECTORS,
    _ZH_TITLE_SELECTORS,
    _ZH_WRITE_URL,
)
from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Account  # noqa: E402
from app.infra.browser import first_hit, open_session  # noqa: E402

TITLE = "跨考第一年的资料清单(彩排草稿)"
BODY = ("这篇是写作通道彩排用的草稿,不发布。\n\n"
        "跨考最麻烦的是不知道从哪开始:专业课零基础,公共课又要跟进度。"
        "我把自己这一年的资料清单整理了一下,从真题到笔记到思维导图,"
        "按科目分开,先解决有没有,再解决怎么用。")
SHOT = "data/screens/zh4_rehearsal.png"


def main() -> int:
    aid = int(sys.argv[1]) if len(sys.argv) > 1 else 6
    body = BODY
    if "--text" in sys.argv:
        body = sys.argv[sys.argv.index("--text") + 1]

    with get_session_factory()() as db:
        acc = db.get(Account, aid)
        print(f"账号 #{acc.id}「{acc.nickname or acc.label}」"
              f"state={acc.state} warm={acc.warm_level}")

        with open_session(acc, platform="zhihu", headless=True) as s:
            s.goto(_ZH_WRITE_URL)
            s.human_pause(3.0, 4.0)
            print("落地 URL:", s.page.url)
            if "signin" in s.page.url:
                print("✗ 被踢到登录页 —— 凭据不可用")
                s.page.screenshot(path=SHOT)
                return 1

            ed = first_hit(s, _ZH_EDITOR_SELECTORS, timeout=20000)
            print("编辑器:", ed or "✗ 没挂载")
            if not ed:
                s.page.screenshot(path=SHOT)
                print("截图:", SHOT, "(这就是墙的样子)")
                return 1

            # 标题
            tsel = first_hit(s, _ZH_TITLE_SELECTORS, timeout=8000)
            print("标题框:", tsel or "✗ 无")
            if not tsel:
                return 1
            ok_t = s.human_type(tsel, TITLE)
            s.human_pause(1.0, 1.6)

            # 正文(先点一下,焦点才会进 Draft.js)
            bsel = first_hit(s, _ZH_BODY_SELECTORS, timeout=8000)
            print("正文框:", bsel or "✗ 无")
            if not bsel:
                return 1
            try:
                s.page.locator(bsel).first.click()
            except Exception:  # noqa: BLE001
                pass
            s.human_pause(0.5, 1.0)
            ok_b = s.human_type(bsel, body)
            s.human_pause(1.5, 2.0)

            # 回读:不信返回值,看 DOM 真实内容
            got = s.page.evaluate(
                """([tsel, bsel]) => {
                     const t = document.querySelector(tsel);
                     const b = document.querySelector(bsel);
                     return {title: t ? (t.value || '') : '',
                             body: b ? (b.innerText || '').trim() : ''};
                   }""", [tsel, bsel])
            print(f"回读标题({len(got['title'])}字): {got['title']!r}")
            print(f"回读正文({len(got['body'])}字): {got['body'][:40]!r}…")
            s.page.screenshot(path=SHOT)
            print("截图:", SHOT)

            good = (got["title"].strip() == TITLE
                    and len(got["body"]) >= len(body) * 0.8)
            print("结论:", "✓ 能写(通道可用)" if good else "✗ 写入不完整")
            print("未点发布 —— 本次不产生任何公开内容")
            return 0 if good else 2


if __name__ == "__main__":
    raise SystemExit(main())
