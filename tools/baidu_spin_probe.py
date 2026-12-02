# -*- coding: utf-8 -*-
"""★ 百度旋转验证码(wappass tuxing)结构探查。

只做一件事:把验证页的 DOM 拆开看清楚 —— 圆形图片是 `img` 还是 `canvas`、
旋转角度写在 `style` 里还是画进像素、滑块轨道多长。**这一步决定后面的
解法**:角度在 CSS 里 = 白送;画进像素 = 得算图。

用法:
  python tools/baidu_spin_probe.py --account 4 --forum 飞鱼知州
  python tools/baidu_spin_probe.py --account 4 --forum 飞鱼知州 --headful
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vendor._compat import _default_logging, get_logger  # noqa: E402

_default_logging()
log = get_logger("spin_probe")

_DUMP_JS = r"""() => {
  const rect = el => { const r = el.getBoundingClientRect();
    return {x: Math.round(r.x), y: Math.round(r.y),
            w: Math.round(r.width), h: Math.round(r.height)}; };
  const out = {imgs: [], canvas: [], cls: [], html: ""};
  document.querySelectorAll('img').forEach(el => {
    out.imgs.push({src: (el.currentSrc || el.src || '').slice(0, 160),
                   cls: el.className || '', style: el.getAttribute('style') || '',
                   rect: rect(el)});
  });
  document.querySelectorAll('canvas').forEach(el => {
    out.canvas.push({cls: el.className || '', style: el.getAttribute('style') || '',
                     rect: rect(el), w: el.width, h: el.height});
  });
  // 任何带 transform/rotate 的元素都记下来 —— 角度常见藏身处
  document.querySelectorAll('*').forEach(el => {
    const st = el.getAttribute && el.getAttribute('style');
    if (st && /rotate|transform|background-image/i.test(st)) {
      out.cls.push({tag: el.tagName, cls: el.className || '',
                    style: st.slice(0, 200), rect: rect(el)});
    }
  });
  out.html = (document.body.innerHTML || '').slice(0, 4000);
  return out;
}"""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="百度旋转验证码结构探查")
    ap.add_argument("--account", type=int, required=True)
    ap.add_argument("--forum", default="飞鱼知州")
    ap.add_argument("--headful", action="store_true", help="开真窗口(默认无头)")
    ap.add_argument("--direct", action="store_true")
    args = ap.parse_args(argv)

    from app.db.database import get_session_factory
    from app.db.models import Account
    from app.infra.browser import open_session

    db = get_session_factory()()
    acc = db.get(Account, args.account)
    if acc is None:
        print(f"✗ 账号 #{args.account} 不存在")
        return 1
    try:
        s = open_session(acc, platform="tieba",
                         headless=False if args.headful else True,
                         direct=args.direct)
    except Exception as exc:  # noqa: BLE001
        print(f"✗ 浏览器不可用: {exc}")
        return 2

    from urllib.parse import quote

    with s:
        url = f"https://tieba.baidu.com/f?kw={quote(args.forum)}"
        s.goto(url)
        s.human_pause(1.5, 2.5)
        print(f"当前 URL: {s.page.url[:160]}")
        info = s.page.evaluate(_DUMP_JS)

        print(f"\n=== img ({len(info['imgs'])}) ===")
        for i in info["imgs"]:
            print(f"  {i['rect']} cls={i['cls']!r} style={i['style'][:80]!r}")
            print(f"    src={i['src']}")
        print(f"\n=== canvas ({len(info['canvas'])}) ===")
        for c in info["canvas"]:
            print(f"  {c['rect']} px={c['w']}x{c['h']} cls={c['cls']!r}")
        print(f"\n=== 带 transform/rotate/background 的元素 ({len(info['cls'])}) ===")
        for c in info["cls"][:20]:
            print(f"  <{c['tag']} class={c['cls']!r}> {c['rect']} style={c['style'][:120]}")
        print("\n=== body html (前 2500 字) ===")
        print(info["html"][:2500])

        shot = s.screenshot("spin-probe")
        print(f"\n截图: {shot}")

        # 把验证图片整块裁下来,后面算角度要用真图
        for tag, box in (("whole", None),):
            try:
                if info["canvas"]:
                    r = info["canvas"][0]["rect"]
                    path = Path(shot).with_name(f"spin-{tag}-1124.png")
                    s.page.screenshot(path=str(path), clip=r)
                    print(f"裁图({tag}): {path}")
            except Exception as exc:  # noqa: BLE001
                print(f"裁图失败: {exc}")

        # 多停 20 秒方便人工看窗口（--headful 时）
        if args.headful:
            print("\n窗口保留 25s 供观察…")
            s.human_pause(20, 25)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
