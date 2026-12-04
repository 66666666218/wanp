# -*- coding: utf-8 -*-
"""探测知乎资料编辑入口(有头/无头对照)。临时工具,验证完可删。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import select                       # noqa: E402

from app.db.database import get_session_factory     # noqa: E402
from app.db.models import Account                    # noqa: E402
from app.infra.browser import open_session           # noqa: E402


def main() -> int:
    aid = int(sys.argv[1]) if len(sys.argv) > 1 else 2
    show = "--show" in sys.argv
    with get_session_factory()() as db:
        acc = db.scalars(select(Account).where(Account.id == aid)).one()
        with open_session(acc, platform="zhihu", headless=not show) as s:
            s.goto("https://www.zhihu.com/")
            s.human_pause(1.0, 2.0)
            # platform_uid 存的是知乎内部 hash,不是个人页 url_token,必须现取
            token = s.page.evaluate("""async () => {
              const r = await fetch('/api/v4/me', {credentials:'include'});
              const d = await r.json(); return d.url_token || '';
            }""")
            print("url_token:", token)
            s.goto(f"https://www.zhihu.com/people/{token}")
            s.human_pause(2.5, 3.5)
            state = s.page.evaluate("""() => {
              const b=[...document.querySelectorAll('button')]
                .filter(e=>(e.textContent||'').trim()==='编辑个人资料');
              return {n:b.length, vis:b.map(x=>x.offsetParent!==null)};
            }""")
            print("编辑按钮:", state)
            if not state["n"]:
                print("没找到编辑按钮,页面可能是别人的/未登录")
                return 1
            s.page.locator("button:has-text('编辑个人资料')").first.click(
                force=True, timeout=8000)
            s.human_pause(3.0, 4.0)
            out = s.page.evaluate("""() => {
              const toast=[...document.querySelectorAll('div')]
                .map(e=>(e.innerText||'').trim())
                .filter(t=>t.includes('安全验证')||t.includes('行为异常'));
              const dlg=[...document.querySelectorAll('[role=dialog], .Modal, .Modal-wrapper')]
                .map(e=>({cls:(e.className||'').toString().slice(0,50),
                          txt:(e.innerText||'').slice(0,160)}));
              const fields=[...document.querySelectorAll('input,textarea')]
                .filter(e=>e.offsetParent!==null)
                .map(e=>({tag:e.tagName.toLowerCase(), ph:e.placeholder||'',
                          max:e.maxLength>0?e.maxLength:null,
                          val:(e.value||'').slice(0,40)}));
              const btns=[...document.querySelectorAll('button')]
                .filter(e=>e.offsetParent!==null)
                .map(e=>(e.textContent||'').trim())
                .filter(t=>t&&t.length<=8);
              return {url: location.href, toast: toast.slice(0, 2), dlg, fields,
                      btns: [...new Set(btns)].slice(0, 22)};
            }""")
            print(json.dumps(out, ensure_ascii=False, indent=1))
            pic = ROOT / "data" / "screens" / f"profile_probe_{aid}_{'show' if show else 'headless'}.png"
            pic.parent.mkdir(parents=True, exist_ok=True)
            try:
                s.page.screenshot(path=str(pic), full_page=False)
                print("截图:", pic)
            except Exception as exc:              # noqa: BLE001
                print("截图失败:", exc)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
