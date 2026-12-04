# -*- coding: utf-8 -*-
"""一次性:逐步调试 _ensure_forum(吧选择)。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main() -> int:
    from app.adapters.tieba import TiebaAdapter, _FORUM_SEARCH_SELECTORS
    from app.db.database import get_session_factory
    from app.db.models import Account
    from app.infra.browser import first_hit, open_session

    db = get_session_factory()()
    acc = db.get(Account, 4)
    db.close()
    s = open_session(acc, platform="tieba", headless=False)
    with s:
        ok = TiebaAdapter()._open_editor(s, "异环内鬼")
        print("编辑器打开:", ok)
        if not ok:
            return 1
        s.human_pause(1.0, 2.0)
        box = first_hit(s, _FORUM_SEARCH_SELECTORS, timeout=6000)
        print("搜索框命中:", repr(box))
        if not box:
            print("(预选模式)")
            shot = s.screenshot("forum-preselected")
            print("截图:", shot)
            return 0
        try:
            s.page.click(box)
            s.human_pause(0.5, 1.0)
            s.page.fill(box, "")
            s.page.type(box, "异环内鬼", delay=100, timeout=10_000)
            print("已输入吧名")
            s.human_pause(1.0, 2.0)
            if not s.wait_for('text="异环内鬼"', timeout=5000):
                print("选项没出现")
                return 1
            # 真鼠标事件 force 点击(绕过遮挡检测,发完整 mousedown/mouseup)
            s.page.locator('text="异环内鬼"').first.click(force=True)
            print("已 force 点击选项")
            s.human_pause(1.0, 2.0)
            js3 = ("() => { const inp = document.querySelector("
                   "\"input[placeholder='选择吧']\");"
                   " return JSON.stringify({exists: !!inp,"
                   " value: inp ? inp.value : null,"
                   " visible: inp ? inp.offsetParent !== null : null}); }")
            print("搜索框状态:", s.page.evaluate(js3))
            shot = s.screenshot("forum-selected")
            print("截图:", shot)
        except Exception as exc:
            print("操作失败:", exc)
    return 0


if __name__ == "__main__":
    sys.exit(main())
