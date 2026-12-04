# -*- coding: utf-8 -*-
"""诊断 #6 资料编辑页结构(只读,不改任何东西)。

为什么需要:set_nickname 报「没找到昵称输入框」,而 #5 同一工具是通的。
差别只可能来自账号资料完善度(新号走引导态)或页面弹层。先截图+结构化 dump。
"""
from __future__ import annotations

import json
import sys

sys.path.insert(0, ".")

from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Account  # noqa: E402

OUT = "data/screens/zh4_edit_probe.png"

with get_session_factory()() as db:
    acc = db.get(Account, 6)
    from app.infra.browser import open_session

    with open_session(acc, platform="zhihu", headless=True) as s:
        s.goto("https://www.zhihu.com/people/edit")
        s.human_pause(2.5, 3.5)
        print("URL:", s.page.url)
        s.page.screenshot(path=OUT, full_page=False)

        info = s.page.evaluate(
            """() => {
                 const z = /[\\u200b\\u200c\\u200d\\ufeff]/g;
                 const btns = [...document.querySelectorAll('button')]
                   .filter(e => e.offsetParent !== null)
                   .map(e => (e.textContent || '').replace(z, '').trim())
                   .filter(t => t && t.length < 12);
                 const ins = [...document.querySelectorAll('input,textarea')]
                   .filter(e => e.offsetParent !== null)
                   .map(e => ({tag: e.tagName, max: e.maxLength,
                               ph: e.placeholder || '',
                               val: (e.value || '').slice(0, 20)}));
                 const heads = [...document.querySelectorAll('h1,h2,h3,.Modal-content')]
                   .filter(e => e.offsetParent !== null)
                   .map(e => (e.textContent || '').replace(z, '').trim().slice(0, 40));
                 return {btns: [...new Set(btns)], ins, heads: [...new Set(heads)].slice(0, 8),
                         body: (document.body.innerText || '').replace(z, '').slice(0, 400)};
               }""")
        print(json.dumps(info, ensure_ascii=False, indent=1))
        print("截图:", OUT)
