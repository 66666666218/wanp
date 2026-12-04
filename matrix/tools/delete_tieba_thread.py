# -*- coding: utf-8 -*-
"""删掉自己发的贴吧主题帖(GUI 删,不走协议)。

## 为什么不用 `aiotieba.Client.del_thread`

那是**吧务接口**,要该吧吧务权限。普通用户删自己的帖子走的是网页端
「更多 → 删除」,参数同样有 `_BSK` —— 纯协议删和纯协议发要过同一道墙,
一个还没打通,另一个也绕不过去。

## 用法

    python tools/delete_tieba_thread.py --account 4 --tid 11189386409 11189381195
"""
from __future__ import annotations

import argparse
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.infra.browser import first_hit, open_session  # noqa: E402

#: 「...」更多操作按钮。2026-11-12 实测:帖子操作栏里叫 `.more-action`,
#: 点开才出现「删除」。楼主自己的帖子上,**删除只在菜单里**,页面上没有
#: 平铺的删除入口 —— 所以不带菜单的那一版选择器全部落空。
_DEL_MORE = (".more-action", "[class*=more-action]")
#: 楼主自己帖子上的删除入口(菜单展开后才有)
_DEL_ENTRY = ("text=删除", "a:has-text('删除')", "[class*=del]:has-text('删除')")
#: 二次确认
_DEL_CONFIRM = ("text=确定", "button:has-text('确定')",
                "a:has-text('确定')", "text=确认")


def _click_center(s, selector: str) -> bool:
    """用真实坐标点一个元素。

    ★ 为什么要绕这一下(2026-11-12 实测):`page.click(".more-action")` 报成功,
      但菜单根本没弹出来 —— `.more-action` 是个图标容器,真正接事件的是它里面
      的 svg,合成点击落在容器上被吞了。改成"取包围盒 → 鼠标移到中心 → 按下"
      就通了,而且这也更像人(先移过去再点)。
    """
    try:
        box = s.page.locator(selector).first.bounding_box()
        if not box:
            return False
        cx = box["x"] + box["width"] / 2
        cy = box["y"] + box["height"] / 2
        s.page.mouse.move(cx - 30, cy - 18)
        s.page.wait_for_timeout(int(random.uniform(120, 320)))
        s.page.mouse.move(cx, cy)
        s.page.wait_for_timeout(int(random.uniform(80, 220)))
        s.page.mouse.click(cx, cy)
        return True
    except Exception:                            # noqa: BLE001
        return False


def _delete_one(s, tid: str) -> bool:
    url = f"https://tieba.baidu.com/p/{tid}"
    if not s.goto(url):
        print(f"  ✗ {tid}: 帖子页打不开")
        return False
    s.human_pause(1.5, 2.8)
    s.move_mouse()

    entry = first_hit(s, _DEL_ENTRY, timeout=2500)
    if not entry:
        # 正常形态:先点「...」展开菜单,删除在菜单里
        more = first_hit(s, _DEL_MORE, timeout=4000)
        if more:
            _click_center(s, _DEL_MORE[0])
            s.human_pause(0.7, 1.4)
            entry = first_hit(s, _DEL_ENTRY, timeout=4000)
            if not entry:
                shot = s.screenshot(f"del-menu-{tid}")
                print(f"  ? {tid}: 点了「...」但菜单里没出现删除(截图 {shot})")
                return False
    if not entry:
        shot = s.screenshot(f"del-no-entry-{tid}")
        print(f"  ✗ {tid}: 没找到删除入口(截图 {shot})")
        return False

    try:
        s.page.click(entry)
        s.human_pause(0.8, 1.6)
    except Exception as exc:                     # noqa: BLE001
        print(f"  ✗ {tid}: 点删除失败 {exc}")
        return False

    ok_btn = first_hit(s, _DEL_CONFIRM, timeout=4000)
    if ok_btn:
        try:
            s.page.click(ok_btn)
            s.human_pause(1.2, 2.2)
        except Exception as exc:                 # noqa: BLE001
            print(f"  ✗ {tid}: 点确定失败 {exc}")
            return False

    # ★ 验收:重新打开帖子页,标题取不到 / 出现"帖子已删除"才算真删掉。
    #   点了删除就宣布成功,和"发帖没等到帖子页就宣布成功"是同一种自欺。
    s.human_pause(1.0, 2.0)
    s.goto(url)
    s.human_pause(1.2, 2.2)
    try:
        body = s.page.inner_text("body") or ""
    except Exception:                            # noqa: BLE001
        body = ""
    gone = any(k in body for k in ("帖子已删除", "该主题已被删除",
                                   "内容被删除", "已被系统删除", "不存在"))
    shot = s.screenshot(f"del-after-{tid}")
    if gone:
        print(f"  ✓ {tid}: 已删除(复查页面确认)")
        return True
    print(f"  ? {tid}: 已点删除,但复查页面没看到删除提示 —— 请人工看一眼({shot})")
    return False


def main() -> int:
    ap = argparse.ArgumentParser(description="删除自己发的贴吧主题帖")
    ap.add_argument("--account", type=int, required=True)
    ap.add_argument("--tid", nargs="+", required=True)
    args = ap.parse_args()

    from app.db.database import get_session_factory
    from app.db.models import Account

    with get_session_factory()() as db:
        acc = db.get(Account, args.account)
        if acc is None:
            print(f"✗ 账号 #{args.account} 不存在")
            return 2

    done = 0
    with open_session(acc, platform="tieba") as s:
        for tid in args.tid:
            print(f"→ 删除 {tid}")
            if _delete_one(s, tid):
                done += 1
            s.human_pause(2.0, 4.0)      # 两次删除之间留间隔,别连点
    print(f"\n{done}/{len(args.tid)} 条已确认删除")
    return 0 if done == len(args.tid) else 1


if __name__ == "__main__":
    raise SystemExit(main())
