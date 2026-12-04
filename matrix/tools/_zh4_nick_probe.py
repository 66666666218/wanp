# -*- coding: utf-8 -*-
"""点开昵称行的「修改」,看它到底弹出什么(只读)。"""
from __future__ import annotations

import json
import sys

sys.path.insert(0, ".")

from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Account  # noqa: E402

OUT = "data/screens/zh4_nick_click.png"

with get_session_factory()() as db:
    acc = db.get(Account, 6)
    from app.infra.browser import open_session

    with open_session(acc, platform="zhihu", headless=True) as s:
        s.goto("https://www.zhihu.com/people/edit")
        s.human_pause(2.5, 3.0)

        hits = s.page.evaluate(
            """() => {
                 const z = /[\\u200b\\u200c\\u200d\\ufeff]/g;
                 return [...document.querySelectorAll('button')]
                   .filter(e => (e.textContent || '').replace(z, '').trim() === '修改'
                                && e.offsetParent !== null)
                   .map((e, i) => {
                     const r = e.getBoundingClientRect();
                     const row = e.closest('div');
                     return {i, x: r.x + r.width / 2, y: r.y + r.height / 2,
                             rowText: (row?.parentElement?.innerText || '').replace(z, '').slice(0, 40)};
                   });
               }""")
        print(json.dumps(hits, ensure_ascii=False, indent=1))

        # 昵称那个 = rowText 里含当前昵称
        target = next((h for h in hits if "小看山" in h["rowText"]), hits[0] if hits else None)
        if not target:
            print("✗ 无修改按钮")
            raise SystemExit(1)
        print("点击:", target)
        s.page.mouse.click(target["x"], target["y"])
        s.human_pause(3.0, 3.5)
        s.page.screenshot(path=OUT)

        after = s.page.evaluate(
            """() => {
                 const z = /[\\u200b\\u200c\\u200d\\ufeff]/g;
                 return {
                   ins: [...document.querySelectorAll('input,textarea')]
                     .filter(e => e.offsetParent !== null)
                     .map(e => ({tag: e.tagName, max: e.maxLength,
                                 ph: e.placeholder || '', val: (e.value || '').slice(0, 24)})),
                   modals: [...document.querySelectorAll('.Modal-content,.Modal-inner,[role=dialog]')]
                     .filter(e => e.offsetParent !== null)
                     .map(e => (e.innerText || '').replace(z, '').slice(0, 160)),
                   btns: [...new Set([...document.querySelectorAll('button')]
                     .filter(e => e.offsetParent !== null)
                     .map(e => (e.textContent || '').replace(z, '').trim())
                     .filter(t => t && t.length < 8))]
                 };
               }""")
        print(json.dumps(after, ensure_ascii=False, indent=1))
        print("截图:", OUT)
