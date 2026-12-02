# -*- coding: utf-8 -*-
"""贴吧发帖"只填不提交"演练 —— 零副作用。

背景(2026-11-11):11-10 17:02「飞鱼知州」发帖失败报"填不进标题",截图却
停在**吧首页**、右侧还是「关注本吧」。今天实测发现两条事实:
  ①未关注不是阻塞点 —— 点「发贴」弹窗正常、吧已预选、标题框在;
  ②编辑器有**两种开法**(预选 / 通用需搜索选吧),`_ensure_forum` 在通用
    模式下的操作可能把弹窗关掉,于是后面找标题必然失败、截图落回吧首页。

本工具完整走一遍 publish 的填写路径(打开编辑器 → 确保吧 → 填标题 →
填正文 → 回读),**绝不点发布**,最后关闭弹窗。用来在真发之前证明这条路
今天是通的。

用法:
    python -X utf8 tools/_tieba_fill_rehearsal.py --account 4 --forum 广东工业大学 \
        --title "测试标题-不会真发" --body "测试正文,不会提交。"
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", type=int, default=4)
    ap.add_argument("--forum", default="广东工业大学")
    ap.add_argument("--title", default="不会真发的测试标题")
    ap.add_argument("--body", default="不会真发的测试正文。")
    args = ap.parse_args()

    from app.adapters.tieba import (TiebaAdapter, _BODY_SELECTORS,
                                    _TITLE_SELECTORS)
    from app.db.database import get_session_factory
    from app.db.models import Account
    from app.infra.browser import first_hit, open_session

    db = get_session_factory()()
    acc = db.get(Account, args.account)
    nick = acc.nickname
    db.close()

    a = TiebaAdapter()
    s = open_session(acc, platform="tieba", headless=False)
    with s:
        print(f"[1] 打开编辑器 —— {nick} / {args.forum}吧")
        why = a._open_editor(s, args.forum)
        if why:                      # 空串 = 成功;非空是原因码 net/wall/entry
            print(f"    ✗ 没打开编辑器 (原因码: {why})")
            print("    截图:", s.screenshot("reh-no-editor"))
            return 1
        print("    ✓ 正文编辑器已挂载")
        print("    截图:", s.screenshot("reh-opened"))

        # 两种开法:预选 or 通用(需搜索选吧)
        print("[2] 确保「发布到吧」= " + args.forum)
        preselected = a._forum_selected(s)
        print("    预选模式:", preselected)
        if not a._ensure_forum(s, args.forum):
            print("    ✗ 选吧失败")
            print("    截图:", s.screenshot("reh-no-forum"))
            return 1
        print("    ✓ 吧已就位")

        print("[3] 标题选择器逐个探测")
        for sel in _TITLE_SELECTORS:
            hit = first_hit(s, (sel,), timeout=1500)
            print(f"    {'✓' if hit else '·'} {sel}")
        tsel = first_hit(s, _TITLE_SELECTORS)
        if not tsel:
            print("    ✗ 一个都没命中")
            print("    截图:", s.screenshot("reh-no-title"))
            return 1
        print("    用:", tsel)

        print("[4] 填标题")
        filled = s.human_type(tsel, args.title)
        print("    human_type:", filled)
        got_t = s.page.evaluate(
            "(sel) => { const e = document.querySelector(sel);"
            " return e ? (e.value || e.innerText || '') : null; }", tsel)
        print("    回读标题:", repr(got_t))

        print("[5] 填正文")
        bsel = first_hit(s, _BODY_SELECTORS)
        print("    正文选择器:", bsel)
        ok_b = s.human_type(bsel, args.body) if bsel else False
        print("    human_type:", ok_b)
        got_b = s.page.evaluate(
            "(sel) => { const e = document.querySelector(sel);"
            " return e ? (e.value || e.innerText || '') : null; }", bsel)
        print("    回读正文:", repr((got_b or "")[:80]))

        print("    截图:", s.screenshot("reh-filled"))
        verdict = bool(got_t) and bool(got_b)
        print()
        print("结论:", "✓ 填写链路通(未提交)" if verdict else "✗ 填写有断点")

        # 不提交:清空并关闭弹窗,不留草稿
        try:
            for sel in ("text=取消", "button:has-text('取消')",
                        "[class*=dialog] [class*=close]", "[class*=Dialog] [class*=close]"):
                if s.wait_for(sel, timeout=1200):
                    s.page.click(sel)
                    print("已关闭弹窗:", sel)
                    break
        except Exception as exc:  # noqa: BLE001
            print("关弹窗失败(不影响结论):", type(exc).__name__)
        return 0 if verdict else 1


if __name__ == "__main__":
    raise SystemExit(main())
