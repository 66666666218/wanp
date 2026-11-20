"""用浏览器打开某篇草稿的编辑页, 读回它真实显示的标题/正文/配图。

为什么不用 HTTP 正则抠: 编辑器把文章状态塞在一大段 HTML 实体编码的 JSON 里,
转义层数多, 正则在引号处就会断 —— 拿到的是 15 个字符的假结果。
直接让浏览器渲染出来再读 DOM, 是唯一不会被转义骗到的核对方式。
"""
from __future__ import annotations

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from publishers import mp_store  # noqa: E402
from publishers.mp_session import MP, UA  # noqa: E402

JS = """
() => {
  const t = document.querySelector('#title');
  const body = document.querySelector('.rich_media_content .ProseMirror');
  const head = document.querySelector('.title-editor__input .ProseMirror');
  // ★ 只数真实图片: ProseMirror 会给每个图再挂一个 0x0 的空 img 占位,
  //   直接 querySelectorAll('img').length 会把 3 张图报成 6 张(踩过)。
  const imgs = body
    ? [...body.querySelectorAll('img')].filter(i => i.getBoundingClientRect().width > 0)
    : [];
  const links = body ? [...body.querySelectorAll('a')].map(a => a.href) : [];
  return {
    title_box: t ? t.value : '',
    title_live: head ? head.innerText.trim() : '',
    body_len: body ? body.innerText.trim().length : 0,
    body_head: body ? body.innerText.trim().slice(0, 50) : '',
    imgs: imgs.length,
    links: links,
    text: body ? body.innerText : '',
  };
}
"""


def main() -> int:
    args = [x for x in sys.argv[1:] if not x.startswith("--")]
    acct_id = 0
    for x in sys.argv[1:]:
        if x.startswith("--account="):
            acct_id = int(x.split("=", 1)[1])
    aids = args
    if not aids:
        print("用法: python tools/verify_draft.py <appmsgid> [...] [--account=2]")
        return 1
    acct = mp_store.get(acct_id) if acct_id else mp_store.default()
    if acct is None:
        print("✗ 没有可用号")
        return 1
    print(f"号: {acct.label}  bizuin={acct.bizuin}")
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        ctx = b.new_context(user_agent=UA, viewport={"width": 1500, "height": 950})
        ctx.add_cookies([{"name": k, "value": v, "domain": ".qq.com", "path": "/"}
                         for k, v in acct.cookies.items()])
        pg = ctx.new_page()
        for aid in aids:
            url = (f"{MP}/cgi-bin/appmsg?t=media/appmsg_edit&action=edit"
                   f"&type=77&appmsgid={aid}&token={acct.token}&lang=zh_CN")
            try:
                pg.goto(url, wait_until="domcontentloaded", timeout=60000)
                pg.wait_for_timeout(3500)
            except Exception as e:
                print(f"[{aid}] 打开失败 {type(e).__name__}: {e}")
                continue
            st = pg.evaluate(JS)
            print(f"[{aid}]")
            print(f"   标题: {st['title_live'] or st['title_box']}")
            print(f"   正文: {st['body_len']} 字 / 配图 {st['imgs']} 张")
            print(f"   开头: {st['body_head']}")
            # 顺手报一下稿子里的盘链, 免得建完才发现链接不对
            # ★ 域名别写统一后缀: 百度是 pan.baidu.com, 夸克是 pan.quark.cn
            pans = set(re.findall(r"pan\.(?:baidu\.com|quark\.cn)/\S+", st["text"]))
            pans |= {u for u in st["links"] if "pan." in u}
            if pans:
                print(f"   盘链: {', '.join(sorted(pans))}")
        b.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
