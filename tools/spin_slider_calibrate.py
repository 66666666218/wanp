# -*- coding: utf-8 -*-
"""★ 标定百度旋转验证码的「滑块位移 → 图片旋转角度」映射。

## 为什么必须实测
打码平台只会告我们"这张图要转多少度"。真正要拖的是**像素**。
两者之间的系数 `k`（度/像素）如果猜错，拖出来的角度就是错的 ——
而拖错不是"这次失败"，是给这个账号又加一次"在乱试"的证据。

## 怎么标
按住滑块不放（`mouse.down()`），移到若干位置，每次读
`.passMod_spin-background` 的 `transform: rotate(θ)`，拟合线性关系。
★ **全程不 `mouse.up()`** —— 松手 = 提交答案，标定阶段不许提交。
读完直接关浏览器，页面丢弃。

用法:
  python tools/spin_slider_calibrate.py --account 4 --forum 飞鱼知州
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vendor._compat import _default_logging  # noqa: E402

_default_logging()

_DUMP = r"""() => {
  const out = [];
  document.querySelectorAll('[class*="spin"]').forEach(el => {
    const r = el.getBoundingClientRect();
    out.push({tag: el.tagName, cls: el.className,
              x: Math.round(r.x), y: Math.round(r.y),
              w: Math.round(r.width), h: Math.round(r.height),
              style: (el.getAttribute('style') || '').slice(0, 120)});
  });
  return out;
}"""

_ROT = r"""() => {
  const bg = document.querySelector('.passMod_spin-background');
  if (!bg) return null;
  const cs = getComputedStyle(bg);
  return {transform: cs.transform, styleAttr: bg.getAttribute('style') || ''};
}"""


def _angle_of(tf: str) -> float | None:
    """从 matrix(a,b,c,d,e,f) 反解旋转角（度）。"""
    import math

    m = re.findall(r"-?\d+\.?\d*", tf or "")
    if len(m) < 6:
        return None
    a, b = float(m[0]), float(m[1])
    return round(math.degrees(math.atan2(b, a)), 2)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="旋转验证码滑块标定")
    ap.add_argument("--account", type=int, required=True)
    ap.add_argument("--forum", default="飞鱼知州")
    ap.add_argument("--direct", action="store_true")
    args = ap.parse_args(argv)

    from urllib.parse import quote

    from app.db.database import get_session_factory
    from app.db.models import Account
    from app.infra.browser import open_session

    db = get_session_factory()()
    acc = db.get(Account, args.account)
    if acc is None:
        print(f"✗ 账号 #{args.account} 不存在")
        return 1
    s = open_session(acc, platform="tieba", headless=True, direct=args.direct)
    with s:
        s.goto(f"https://tieba.baidu.com/f?kw={quote(args.forum)}")
        s.human_pause(1.5, 2.5)
        if "captcha" not in s.page.url:
            print(f"? 没跳验证页（{s.page.url[:100]}）—— 这个号此刻免验")
            return 0

        for e in s.page.evaluate(_DUMP):
            print(f"  <{e['tag']} class={e['cls']!r}> {e['x']},{e['y']} "
                  f"{e['w']}x{e['h']} style={e['style']!r}")

        # 找滑块手柄：常见是 .passMod_spin-slider / .passMod_slider / .spin-btn
        handle = ""
        for sel in (".passMod_spin-slider", ".passMod_spin-btn",
                    ".passMod_slider", "[class*='spin'] [class*='btn']",
                    "[class*='slider']"):
            try:
                if s.page.locator(sel).count():
                    handle = sel
                    break
            except Exception:  # noqa: BLE001
                continue
        print(f"\n滑块选择器: {handle or '✗ 没找到'}")
        if not handle:
            return 2

        box = s.page.locator(handle).first.bounding_box()
        print(f"滑块 box: {box}")
        if not box:
            return 2
        cx = box["x"] + box["width"] / 2
        cy = box["y"] + box["height"] / 2

        base = s.page.evaluate(_ROT)
        print(f"初始: {base}")
        base_angle = _angle_of((base or {}).get("transform", ""))

        s.page.mouse.move(cx, cy)
        s.page.mouse.down()
        samples = []
        for dx in (40, 80, 120, 160, 200):
            s.page.mouse.move(cx + dx, cy + (dx % 7) - 3, steps=8)
            s.page.wait_for_timeout(180)
            st = s.page.evaluate(_ROT)
            ang = _angle_of((st or {}).get("transform", ""))
            print(f"  dx={dx:>3}  {st}  → angle={ang}")
            if ang is not None:
                samples.append((dx, ang))
        # ★ 绝不 mouse.up()：松手=提交
        print("\n（未松手，直接关闭会话）")

    if len(samples) >= 2 and base_angle is not None:
        (x0, a0), (x1, a1) = samples[0], samples[-1]
        if x1 != x0:
            k = (a1 - a0) / (x1 - x0)
            print(f"\n★ 系数 k ≈ {k:.3f} 度/像素  "
                  f"（即 360° 需要 {abs(360 / k):.0f}px）")
            print(f"  公式: 需要拖动的像素 = 目标角度 / {k:.3f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
