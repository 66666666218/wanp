# -*- coding: utf-8 -*-
"""一次性:摸「发布」按钮的真实 DOM(避免 text=发布 误点『发布到吧』)。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

JS = """() => {
  const out = [];
  document.querySelectorAll('button,span,div,a').forEach(e => {
    if (e.childElementCount !== 0) return;
    const t = (e.textContent || '').trim();
    if (t === '发布' || t === '发布到吧') {
      out.push(e.tagName + ' | .' + String(e.className).slice(0, 60)
               + ' | "' + t + '"');
    }
  });
  return out.slice(0, 10);
}"""


def main() -> int:
    from app.adapters.tieba import TiebaAdapter
    from app.db.database import get_session_factory
    from app.db.models import Account
    from app.infra.browser import open_session

    db = get_session_factory()()
    acc = db.get(Account, 4)
    db.close()
    for attempt in range(3):
        s = open_session(acc, platform="tieba", headless=False)
        with s:
            ok = TiebaAdapter()._open_editor(s, "异环内鬼")
            print(f"第{attempt + 1}次 编辑器打开:", ok)
            if not ok:
                continue
            print(s.page.evaluate(JS))
            return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
