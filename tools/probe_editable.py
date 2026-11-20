"""列出编辑器里所有 contenteditable 元素, 区分"标题"和"正文"。

mp 新版编辑器里标题和正文各有一个 ProseMirror, id 还都叫 ProseMirror(重复 id),
querySelector 永远只拿第一个 —— 之前把整篇正文灌进了标题框就是这么来的。
这个脚本把每个可编辑区的祖先链、占位符、坐标、首段文字都打出来, 据此定选择器。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from publishers import mp_store  # noqa: E402
from publishers.mp_session import MP, UA  # noqa: E402

EDITOR = "/cgi-bin/appmsg?t=media/appmsg_edit_v2&action=edit&isNew=1&type=10"

JS = """
() => {
  const out = [];
  document.querySelectorAll('[contenteditable="true"], textarea').forEach((el, i) => {
    const r = el.getBoundingClientRect();
    const chain = [];
    let n = el, d = 0;
    while (n && d < 6) {
      chain.push(n.tagName.toLowerCase() + (n.id ? '#' + n.id : '')
                 + (n.className && typeof n.className === 'string'
                    ? '.' + n.className.split(' ').filter(Boolean).slice(0, 2).join('.') : ''));
      n = n.parentElement; d++;
    }
    out.push({
      i, tag: el.tagName.toLowerCase(),
      id: el.id || '', cls: (typeof el.className === 'string' ? el.className : '').slice(0, 80),
      ph: el.getAttribute('data-placeholder') || el.getAttribute('placeholder') || '',
      x: Math.round(r.x), y: Math.round(r.y),
      w: Math.round(r.width), h: Math.round(r.height),
      vis: r.width > 0 && r.height > 0,
      text: (el.innerText || el.value || '').trim().slice(0, 40),
      chain: chain.join(' < '),
    });
  });
  return out;
}
"""


def main() -> int:
    acct = mp_store.default()
    if acct is None:
        print("✗ 没有可用号")
        return 1
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        ctx = b.new_context(user_agent=UA, viewport={"width": 1500, "height": 950})
        ctx.add_cookies([{"name": k, "value": v, "domain": ".qq.com", "path": "/"}
                         for k, v in acct.cookies.items()])
        pg = ctx.new_page()
        pg.goto(MP + EDITOR + f"&token={acct.token}&lang=zh_CN",
                wait_until="domcontentloaded", timeout=60000)
        pg.wait_for_timeout(4000)
        rows = pg.evaluate(JS)
        b.close()

    print(f"共 {len(rows)} 个可编辑/输入元素\n")
    for r in rows:
        print(f"[{r['i']}] <{r['tag']}> id={r['id']!r} vis={r['vis']} "
              f"@({r['x']},{r['y']}) {r['w']}x{r['h']}")
        if r['ph']:
            print(f"     placeholder={r['ph']!r}")
        if r['cls']:
            print(f"     class={r['cls']}")
        if r['text']:
            print(f"     text={r['text']!r}")
        print(f"     祖先: {r['chain']}")
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
