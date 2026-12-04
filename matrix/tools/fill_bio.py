# -*- coding: utf-8 -*-
"""给知乎号填「简介」（一个人也能跑,不依赖验证码）。

为什么单独写(2026-11-09):
  知乎编辑资料页有 **两个** 文字都是「填写」的按钮(简介 / 所在行业),
  `filter(has_text='填写')` 会点到行业选择器。必须按 textContent 精确匹配
  (且要吃掉零宽字符 —— 知乎按钮文本里塞了 \u200b)。
  点击也不能用 DOM .click():React 的合成事件不响应,得用真实鼠标坐标。

用法:
  python -X utf8 tools/fill_bio.py --account 5 --text "..." [--show]
"""
from __future__ import annotations

import argparse
import json
import sys

sys.path.insert(0, ".")

from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Account  # noqa: E402

_ZERO = r"\u200b\u200c\u200d\ufeff"


def _click_by_text(page, want: str, tag: str = "button") -> bool:
    """真实坐标点击 textContent 精确等于 want 的元素(忽略零宽字符)。"""
    box = page.evaluate(
        """([tag, want]) => {
             const zero = /[\\u200b\\u200c\\u200d\\ufeff]/g;
             const hits = [...document.querySelectorAll(tag)].filter(e => {
               const t = (e.textContent || '').replace(zero, '').trim();
               const r = e.getBoundingClientRect();
               return t === want && e.offsetParent !== null && r.width > 0;
             });
             if (!hits.length) return null;
             const r = hits[0].getBoundingClientRect();
             return {x: r.x + r.width / 2, y: r.y + r.height / 2, n: hits.length};
           }""", [tag, want])
    if not box:
        return False
    page.mouse.move(box["x"], box["y"])
    page.human_pause(0.3, 0.7) if hasattr(page, "human_pause") else None
    page.mouse.click(box["x"], box["y"])
    return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", type=int, required=True)
    ap.add_argument("--text", required=True)
    ap.add_argument("--show", action="store_true")
    ap.add_argument("--dry", action="store_true", help="只走到输入框,不保存")
    a = ap.parse_args()

    from app.infra.browser import open_session

    with get_session_factory()() as db:
        acc = db.get(Account, a.account)
        if not acc:
            print(f"✗ 没有账号 #{a.account}")
            return 1
        token = acc.platform_uid or ""
        if not token:
            print("✗ 账号没有 platform_uid(url_token),无法定位主页")
            return 1
        with open_session(acc, platform="zhihu", headless=not a.show) as s:
            s.goto(f"https://www.zhihu.com/people/{token}")
            s.human_pause(2.0, 3.0)

            # 编辑页:按钮真实点击(不是 DOM click)
            loc = s.page.locator("button:has-text('编辑个人资料')")
            if not loc.count():
                print("✗ 没找到「编辑个人资料」(可能被墙或未登录)")
                return 1
            loc.last.click(timeout=15000)
            s.human_pause(2.2, 3.0)
            print("编辑页:", s.page.url)

            if not _click_by_text(s.page, "填写"):
                print("✗ 没找到精确的「填写」按钮")
                print(json.dumps(s.page.evaluate(
                    "() => [...document.querySelectorAll('button')]"
                    ".map(e => (e.textContent||'').trim())"), ensure_ascii=False))
                return 1
            s.human_pause(1.5, 2.2)

            # 找输入框:textarea / contenteditable / input(排除搜索框)
            info = s.page.evaluate(
                """() => {
                     const ta = [...document.querySelectorAll('textarea')]
                       .filter(e => e.offsetParent !== null);
                     const ce = [...document.querySelectorAll('[contenteditable=true]')]
                       .filter(e => e.offsetParent !== null &&
                                    !/search/i.test(e.className || ''));
                     const inputs = [...document.querySelectorAll('input')]
                       .filter(e => e.offsetParent !== null && e.maxLength > 60);
                     return {ta: ta.length, ce: ce.length, inputs: inputs.length,
                             max: (ta[0] || {}).maxLength || (inputs[0] || {}).maxLength || 0};
                   }""")
            print("输入框:", info)
            if info["ta"]:
                target = s.page.locator("textarea:visible").last
            elif info["ce"]:
                target = s.page.locator("[contenteditable=true]:visible").last
            elif info["inputs"]:
                target = s.page.locator("input:visible").last
            else:
                print("✗ 没有可填的输入框")
                return 1

            target.click()
            s.human_pause(0.4, 0.9)
            # 先清空(可能是占位/旧值),再逐字输入 —— 逐字更像人,也能触发受控组件
            target.fill("")
            for ch in a.text:
                target.type(ch, delay=40)
            s.human_pause(0.8, 1.4)
            got = s.page.evaluate(
                """() => {
                     const e = document.activeElement;
                     return e ? (e.value !== undefined ? e.value : e.innerText) : '';
                   }""")
            print(f"输入框当前值({len(got or '')} 字):", (got or "")[:80])
            if not got or len(got.strip()) < 4:
                print("✗ 内容没写进去(受控组件没吃到 input 事件)")
                return 1

            if a.dry:
                print("--dry:不保存")
                return 0

            if not _click_by_text(s.page, "保存"):
                print("✗ 没找到「保存」按钮")
                return 1
            s.human_pause(2.0, 3.0)
            s.page.screenshot(path=f"data/screens/zh{a.account}_bio_saved.png")

            # 回读验证:必须从平台重新读,不能信本地变量
            s.goto(f"https://www.zhihu.com/people/{token}")
            s.human_pause(2.0, 3.0)
            body = s.page.evaluate("() => document.body.innerText")
            ok = a.text[:12] in body
            print("回读验证:", "✓ 简介已生效" if ok else "✗ 页面没看到简介")
            if not ok:
                print("  页面片段:", body[:200].replace("\n", " | "))
            return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
