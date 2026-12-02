# -*- coding: utf-8 -*-
"""★ 旋转验证码「半自动过码」闭环验证。

## 它解决什么问题
标定已经得出 `dx=120px → 180°`（约 **1.5 度/像素**，滑块行程 244px ≈ 360°）。
但"角度对"只是必要条件 —— 百度还会看**拖动轨迹**。所以先要回答：

  算对角度 + 拟人轨迹，到底能不能过？

这个脚本把"算角度"这一步留给人/外部（写一个答案文件），
把"抓图 → 拖 → 松手 → 判结果"全自动化。跑通一次，
就证明接打码平台（只替换"角度从哪来"）是可行的。

## 用法
  # 1) 后台起，脚本抓图后会在 data/screens/ 下生成角度拼图，然后等答案
  python tools/spin_solve_once.py --account 4 --forum 飞鱼知州
  # 2) 看拼图，决定角度，写文件（单位:度）
  echo 180 > data/spin_answer.txt
  # 3) 脚本读到后自动拖动并报告结果

## 纪律
- 松手 = 提交，所以**只有一次机会**；轨迹必须拟人（加减速 + 抖动）。
- 失败不重试（重试等于连续试错，风险分叠加）；本脚本跑完就结束。
"""
from __future__ import annotations

import argparse
import math
import random
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vendor._compat import _default_logging, get_logger  # noqa: E402

_default_logging()
log = get_logger("spin_solve_once")

ANSWER = ROOT / "data" / "spin_answer.txt"
SCREENS = ROOT / "data" / "screens"

#: 实测标定：dx=120px → 180°，即 1.5 度/像素
DEG_PER_PX = 1.5


def _human_drag(s, x0: float, y0: float, dx: float) -> None:
    """拟人拖动：先快后慢（ease-out）+ 纵向微抖 + 末端回摆。

    ★ 匀速直线是机器最明显的特征。人手拖滑块是"起步猛、接近目标减速、
      松手前有 1-2px 回修"。
    """
    s.page.mouse.move(x0, y0)
    s.page.wait_for_timeout(random.randint(120, 260))
    s.page.mouse.down()
    s.page.wait_for_timeout(random.randint(60, 140))

    steps = random.randint(18, 26)
    passed = 0.0
    for i in range(1, steps + 1):
        t = i / steps
        ease = 1 - (1 - t) ** 2.2          # ease-out
        target = dx * ease
        step = target - passed
        passed = target
        # 纵向抖动：幅度随进度衰减（手越接近目标越稳）
        jitter = random.uniform(-1.2, 1.2) * (1 - t * 0.7)
        s.page.mouse.move(x0 + passed, y0 + jitter, steps=1)
        time.sleep(random.uniform(0.012, 0.030))
    # 松手前回修（人手常见）
    back = random.uniform(0.6, 1.6)
    s.page.mouse.move(x0 + dx - back, y0 + random.uniform(-0.6, 0.6), steps=2)
    time.sleep(random.uniform(0.15, 0.30))
    s.page.mouse.move(x0 + dx, y0, steps=2)
    time.sleep(random.uniform(0.10, 0.22))
    s.page.mouse.up()


def _wait_answer(timeout: int) -> float | None:
    t0 = time.time()
    print(f"\n等待答案文件: {ANSWER}（{timeout}s 内写入角度，单位:度）", flush=True)
    while time.time() - t0 < timeout:
        if ANSWER.exists():
            try:
                txt = ANSWER.read_text(encoding="utf-8").strip()
                if txt:
                    return float(txt)
            except Exception:  # noqa: BLE001 - 写一半就读到，下一轮再试
                pass
        time.sleep(1.0)
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="旋转验证码半自动过码")
    ap.add_argument("--account", type=int, required=True)
    ap.add_argument("--forum", default="飞鱼知州")
    ap.add_argument("--direct", action="store_true")
    ap.add_argument("--timeout", type=int, default=300, help="等答案的秒数")
    args = ap.parse_args(argv)

    from urllib.parse import quote

    import cv2
    import numpy as np
    import requests

    from app.db.database import get_session_factory
    from app.db.models import Account
    from app.infra.browser import open_session

    if ANSWER.exists():
        ANSWER.unlink()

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

        # 1) 抓图（用页面里的 img src，直接下载原图，避免截图缩放误差）
        info = s.page.evaluate(r"""() => {
          const bg = document.querySelector('.passMod_spin-background');
          return {src: bg ? bg.src : '', ua: navigator.userAgent};
        }""")
        if not info.get("src"):
            print("✗ 没找到旋转图片")
            return 2
        SCREENS.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%m%d-%H%M%S")
        raw = requests.get(info["src"], headers={"User-Agent": info["ua"]},
                           timeout=20).content
        bg_path = SCREENS / f"spin-solve-{stamp}.png"
        bg_path.write_bytes(raw)
        print(f"验证图: {bg_path}  ({len(raw)} 字节)")

        # 2) 生成 24 角度拼图，等人给答案
        img = cv2.imread(str(bg_path), cv2.IMREAD_UNCHANGED)
        if img.shape[2] == 4:
            a = img[:, :, 3:4].astype(np.float32) / 255.0
            rgb = img[:, :, :3].astype(np.float32)
            img = (rgb * a + 255 * (1 - a)).astype(np.uint8)
        h, w = img.shape[:2]
        cell, cols, steps = 160, 6, 24
        rows = math.ceil(steps / cols)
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
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5, (30, 30, 30), 1,
                        cv2.LINE_AA)
        montage = SCREENS / f"spin-solve-montage-{stamp}.png"
        cv2.imwrite(str(montage), canvas)
        print(f"角度拼图: {montage}")
        print(f"→ 请写入目标角度到 {ANSWER}（例如 180）", flush=True)

        angle = _wait_answer(args.timeout)
        if angle is None:
            print("✗ 等不到答案，退出（未拖动，未提交）")
            return 3
        print(f"收到角度 {angle}° → dx = {angle / DEG_PER_PX:.1f}px")

        # 3) 定位滑块并拖动
        handle = ""
        for sel in (".passMod_spin-slider", "[class*='spin'] [class*='btn']",
                    "[class*='slider']"):
            try:
                if s.page.locator(sel).count():
                    handle = sel
                    break
            except Exception:  # noqa: BLE001
                continue
        box = s.page.locator(handle).first.bounding_box() if handle else None
        if not box:
            print("✗ 找不到滑块")
            return 4
        x0 = box["x"] + box["width"] / 2
        y0 = box["y"] + box["height"] / 2
        dx = angle / DEG_PER_PX
        print(f"拖动: ({x0:.0f},{y0:.0f}) + {dx:.1f}px")
        _human_drag(s, x0, y0, dx)

        # 4) 判结果
        for i in range(8):
            s.page.wait_for_timeout(1000)
            url = s.page.url
            msg = ""
            try:
                msg = (s.page.inner_text(".passMod_spin-msg") or "").strip()
            except Exception:  # noqa: BLE001
                pass
            print(f"  [{i}s] url={url[:70]} msg={msg!r}")
            if "captcha" not in url:
                print(f"\n✓ 通过！已跳转 → {url[:120]}")
                shot = s.screenshot("spin-solved")
                print(f"截图: {shot}")
                return 0
            if msg and ("失败" in msg or "错误" in msg or "重试" in msg):
                print(f"\n✗ 验证失败: {msg}")
                shot = s.screenshot("spin-failed")
                print(f"截图: {shot}")
                return 5
        print("\n? 8 秒内既没通过也没报错 —— 看截图判断")
        print(f"截图: {s.screenshot('spin-uncertain')}")
        return 6


if __name__ == "__main__":
    raise SystemExit(main())
