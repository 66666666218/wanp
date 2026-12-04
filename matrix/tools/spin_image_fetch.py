# -*- coding: utf-8 -*-
"""★ 抓百度旋转验证码的图，并生成 24 角度候选拼图。

用途:标定"能不能用图像算法求出正确角度"。
  拼图给人/给视觉模型看:哪一格是正的,那一格的角度就是答案。

用法:
  python tools/spin_image_fetch.py --account 4 --forum 飞鱼知州
"""
from __future__ import annotations

import argparse
import base64
import io
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vendor._compat import _default_logging  # noqa: E402

_default_logging()

OUT = ROOT / "data" / "screens"


def _save_montage(bg_path: Path, steps: int = 24) -> Path:
    """把图片按 steps 个角度旋转拼成一张图，方便一眼挑出"正"的那格。"""
    import cv2
    import numpy as np

    img = cv2.imread(str(bg_path), cv2.IMREAD_UNCHANGED)
    if img is None:
        raise SystemExit(f"读不了图: {bg_path}")
    if img.shape[2] == 4:
        alpha = img[:, :, 3:4].astype(np.float32) / 255.0
        rgb = img[:, :, :3].astype(np.float32)
        img = (rgb * alpha + 255 * (1 - alpha)).astype(np.uint8)
    h, w = img.shape[:2]
    cell = 160
    cols = 6
    rows = (steps + cols - 1) // cols
    canvas = np.full((rows * (cell + 22), cols * cell, 3), 245, np.uint8)
    for i in range(steps):
        ang = i * (360 / steps)
        m = cv2.getRotationMatrix2D((w / 2, h / 2), ang, 1.0)
        rot = cv2.warpAffine(img, m, (w, h), flags=cv2.INTER_CUBIC,
                             borderValue=(245, 245, 245))
        rot = cv2.resize(rot, (cell - 6, cell - 6))
        r, c = divmod(i, cols)
        y0, x0 = r * (cell + 22), c * cell
        canvas[y0:y0 + cell - 6, x0 + 3:x0 + cell - 3] = rot
        cv2.putText(canvas, f"{int(ang)}", (x0 + 6, y0 + cell + 14),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, (30, 30, 30), 1, cv2.LINE_AA)
    path = OUT / f"spin-montage-{datetime.now():%m%d-%H%M%S}.png"
    cv2.imwrite(str(path), canvas)
    return path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="抓旋转验证码图 + 角度拼图")
    ap.add_argument("--account", type=int, required=True)
    ap.add_argument("--forum", default="飞鱼知州")
    ap.add_argument("--direct", action="store_true")
    args = ap.parse_args(argv)

    from urllib.parse import quote

    import requests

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
            print(f"? 没跳验证页: {s.page.url[:120]}")
            return 3
        data = s.page.evaluate(r"""() => {
            const bg = document.querySelector('.passMod_spin-background');
            const co = document.querySelector('.passMod_spin-coordinate');
            return {bg: bg ? bg.src : '', co: co ? co.src : ''};
        }""")
        ua = s.page.evaluate("() => navigator.userAgent")

    if not data.get("bg"):
        print("✗ 页面上没有 .passMod_spin-background")
        return 4

    OUT.mkdir(parents=True, exist_ok=True)
    r = requests.get(data["bg"], headers={"User-Agent": ua,
                                         "Referer": "https://wappass.baidu.com/"},
                     timeout=20)
    stamp = datetime.now().strftime("%m%d-%H%M%S")
    bg = OUT / f"spin-bg-{stamp}.png"
    bg.write_bytes(r.content)
    print(f"背景图: {bg}  ({len(r.content)} 字节) size={r.headers.get('content-type')}")

    if data.get("co", "").startswith("data:image"):
        raw = base64.b64decode(data["co"].split(",", 1)[1])
        co = OUT / f"spin-mask-{stamp}.png"
        co.write_bytes(raw)
        print(f"掩膜图: {co}  ({len(raw)} 字节)")

    try:
        m = _save_montage(bg)
        print(f"角度拼图: {m}")
    except Exception as exc:  # noqa: BLE001
        print(f"拼图失败: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
