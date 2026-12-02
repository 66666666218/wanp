# -*- coding: utf-8 -*-
"""改知乎昵称(改完从平台接口回读确认)。

坑(2026-11-09):
  - React 输入框的 `.value` 不会同步到 `value` 属性,`input[value='旧名']`
    定位不到 → 必须按"可见 + maxLength<0"(排除搜索框)找元素,用坐标点。
  - 知乎按钮文本里带零宽字符,精确匹配要吃掉 \\u200b。
"""
from __future__ import annotations

import argparse
import sys

sys.path.insert(0, ".")

from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Account, AccountEvent  # noqa: E402

_ZERO_JS = r"/[\u200b\u200c\u200d\ufeff]/g"


def _box(page, text: str, tag: str = "button", nth: int = 0):
    return page.evaluate(
        """([tag, want, nth]) => {
             const zeroRe = /[\\u200b\\u200c\\u200d\\ufeff]/g;
             const hits = [...document.querySelectorAll(tag)].filter(e => {
               const t = (e.textContent || '').replace(zeroRe, '').trim();
               const r = e.getBoundingClientRect();
               return t === want && e.offsetParent !== null && r.width > 0;
             });
             if (hits.length <= nth) return null;
             const r = hits[nth].getBoundingClientRect();
             return {x: r.x + r.width / 2, y: r.y + r.height / 2, n: hits.length};
           }""", [tag, text, nth])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", type=int, required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--show", action="store_true")
    ap.add_argument("--dry", action="store_true")
    a = ap.parse_args()

    from app.infra.browser import open_session

    with get_session_factory()() as db:
        acc = db.get(Account, a.account)
        with open_session(acc, platform="zhihu", headless=not a.show) as s:
            s.goto("https://www.zhihu.com/people/edit")
            s.human_pause(2.2, 3.2)

            box = _box(s.page, "修改")          # 0 = 昵称那一行的修改
            if not box:
                print("✗ 没找到「修改」按钮")
                return 1
            s.page.mouse.click(box["x"], box["y"])

            # ★ 竞态(2026-11-09 #6 实测):点「修改」后输入框要 ~3s 才挂载,
            #   固定 sleep 1.4~2.0s 会抓到空气并误报「没找到昵称输入框」。
            #   改轮询,最多等 9s。
            pos = None
            for _ in range(18):
                s.human_pause(0.4, 0.6)
                pos = s.page.evaluate(
                    """() => {
                         const ins = [...document.querySelectorAll('input')]
                           .filter(e => e.offsetParent !== null && e.maxLength < 0);
                         if (!ins.length) return null;
                         const e = ins[0];
                         const r = e.getBoundingClientRect();
                         return {x: r.x + r.width / 2, y: r.y + r.height / 2,
                                 val: e.value, max: e.maxLength};
                       }""")
                if pos:
                    break
            if not pos:
                print("✗ 没找到昵称输入框")
                return 1
            print(f"当前昵称框:{pos['val']!r} (max={pos['max']})")

            s.page.mouse.click(pos["x"], pos["y"])
            s.human_pause(0.3, 0.6)
            s.page.keyboard.press("Control+A")
            s.human_pause(0.2, 0.4)
            for ch in a.name:
                s.page.keyboard.type(ch)
                s.human_pause(0.06, 0.14)
            s.human_pause(0.8, 1.3)
            now = s.page.evaluate(
                """() => [...document.querySelectorAll('input')]
                     .filter(e => e.offsetParent !== null && e.maxLength < 0)[0]?.value || ''""")
            print("输入后:", repr(now))
            if now.strip() != a.name:
                print("✗ 输入内容不对,不保存")
                return 1
            if a.dry:
                print("--dry:不保存")
                return 0

            sb = _box(s.page, "保存")
            if not sb:
                print("✗ 没找到「保存」")
                return 1
            s.page.mouse.click(sb["x"], sb["y"])
            s.human_pause(2.5, 3.5)

            r = s.page.context.request.get(
                "https://www.zhihu.com/api/v4/me", timeout=20000)
            d = r.json() if r.status == 200 else {}
            print("平台回读:", d.get("name"), "| token:", d.get("url_token"))
            if d.get("name") and d["name"] != a.name:
                print(f"⚠ 平台侧仍是「{d['name']}」(可能改名有冷却/审核)")
            if d.get("name"):
                acc.nickname = str(d["name"])[:64]
                acc.platform_uid = str(d.get("url_token") or acc.platform_uid)[:64]
                db.add(AccountEvent(account_id=a.account, kind="profile_edit",
                                    note=f"昵称→「{d['name']}」(平台回读)"))
                db.commit()
            return 0 if d.get("name") == a.name else 1


if __name__ == "__main__":
    raise SystemExit(main())
