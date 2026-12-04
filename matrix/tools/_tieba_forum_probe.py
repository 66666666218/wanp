# -*- coding: utf-8 -*-
"""一次性:摸发帖弹窗「发布到吧」下拉框的 DOM 结构。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

JS = """() => {
  const out = [];
  let btn = null;
  document.querySelectorAll('div,span').forEach(e => {
    if (e.childElementCount === 0 && (e.textContent || '').trim() === '发布'
        && !btn) btn = e;
  });
  if (!btn) return ['NO-BUTTON'];
  let root = btn;
  for (let i = 0; i < 12 && root.parentElement; i++) {
    root = root.parentElement;
    if ((root.textContent || '').includes('发布到吧')
        && (root.textContent || '').includes('展示范围')) break;
  }
  root.querySelectorAll('input,select,textarea,[contenteditable="true"]')
    .forEach(e => {
      const cls = String(e.className || '').trim();
      const ph = e.getAttribute ? (e.getAttribute('placeholder')
                 || e.getAttribute('data-placeholder') || '') : '';
      out.push(`${e.tagName}.${cls.slice(0, 44)} ph="${ph}"`);
    });
  root.querySelectorAll('div,span,label,li').forEach(e => {
    if (e.childElementCount !== 0) return;
    const cls = String(e.className || '').trim();
    const t = (e.textContent || '').trim();
    if (t && t.length <= 20) {
      out.push(`${e.tagName}.${cls.slice(0, 44)} txt="${t}"`);
    }
  });
  return out.slice(0, 50);
}"""


def main() -> int:
    from app.adapters.tieba import TiebaAdapter
    from app.db.database import get_session_factory
    from app.db.models import Account
    from app.infra.browser import open_session

    db = get_session_factory()()
    acc = db.get(Account, 4)
    db.close()
    for attempt in range(2):
        s = open_session(acc, platform="tieba", headless=False)
        with s:
            ok = TiebaAdapter()._open_editor(s, "异环内鬼")
            print(f"第{attempt + 1}次 编辑器打开:", ok)
            if not ok:
                continue
            for line in s.page.evaluate(JS):
                print(" ", line)
            return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
