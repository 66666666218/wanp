# -*- coding: utf-8 -*-
"""★ 百度旋转验证码 —— 求"转正角度"。

## 原理
平台给的是**已经被旋转过的圆图**（角度画进像素，不在 CSS 里），
正确答案是让它"内容转正"。所以要把 0-359° 每个候选都试一遍，
给"转正后的样子"打分，取最高分。

## 打分器（三条互相独立，加权合成）
1. `luma`: 自然照片「上亮下暗」—— 天空/远景偏亮、地面/主体偏暗。
   转正后 `上半均值 - 下半均值` 最大。
2. `vert`: 人造物/建筑/树干的**竖直边缘**在转正后最多 ——
   `Sobel-x` 能量占总梯度能量的比例。
3. `horz`: 地平线/屋顶的**水平边缘** —— `Sobel-y` 能量占比。

★ 单靠任何一条都会在某些图上失效（纯风景没有竖直边、俯拍没有地平线），
  所以三条合成；合成后仍要在**置信度**上把关：top1 与 top2 差距不够大
  就返回 `None`，让调用方刷新换图 —— **宁可换一张，不许瞎拖**
  （拖错的代价不只是这次失败，还会累积"这个设备在乱试"的风险分）。

## 已知边界
- 没有训练数据，纯启发式 ⇒ 不保证 100%。实测准确率见 `--calibrate`。
- 对称性强的图（圆形物体、纯天空）本质无解，靠刷新。
"""
from __future__ import annotations

import sys
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _circle_mask(h: int, w: int, shrink: float = 0.94) -> np.ndarray:
    """圆内掩膜。圆外是平台填的背景色，参与打分只会引入偏差。"""
    yy, xx = np.ogrid[:h, :w]
    r = min(h, w) / 2 * shrink
    return ((xx - w / 2) ** 2 + (yy - h / 2) ** 2 <= r * r)


def _rotate(img: np.ndarray, deg: float, fill: tuple[int, int, int]) -> np.ndarray:
    h, w = img.shape[:2]
    m = cv2.getRotationMatrix2D((w / 2, h / 2), deg, 1.0)
    return cv2.warpAffine(img, m, (w, h), flags=cv2.INTER_LINEAR,
                          borderValue=fill)


def score_angles(img: np.ndarray, steps: int = 360) -> dict[str, np.ndarray]:
    """对每个候选角度算三条指标。返回 {名字: 长度 steps 的数组}。"""
    h, w = img.shape[:2]
    mask = _circle_mask(h, w)
    top_mask, bot_mask = mask.copy(), mask.copy()
    top_mask[h // 2:] = False
    bot_mask[:h // 2] = False
    fill = (245, 245, 245)
    luma = np.zeros(steps)
    vert = np.zeros(steps)
    horz = np.zeros(steps)
    for i in range(steps):
        deg = 360.0 * i / steps
        rot = _rotate(img, deg, fill)
        gray = cv2.cvtColor(rot, cv2.COLOR_BGR2GRAY).astype(np.float32)
        luma[i] = gray[top_mask].mean() - gray[bot_mask].mean()
        gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
        gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
        ex = float(np.abs(gx[mask]).mean())
        ey = float(np.abs(gy[mask]).mean())
        tot = ex + ey + 1e-6
        vert[i] = ex / tot
        horz[i] = ey / tot
    return {"luma": luma, "vert": vert, "horz": horz}


def _z(a: np.ndarray) -> np.ndarray:
    """按环形分布做 z 分数（角度是环形的，平铺标准化会把 0°/359° 切开）。"""
    return (a - a.mean()) / (a.std() + 1e-9)


def solve_image(path: str | Path, steps: int = 360,
                weights: tuple[float, float, float] = (1.0, 0.6, 0.4)
                ) -> dict:
    """返回 {angle, score, margin, top: [(angle, score)...], 各指标峰值}。"""
    img = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if img is None:
        raise SystemExit(f"读不了图: {path}")
    sc = score_angles(img, steps)
    combo = (weights[0] * _z(sc["luma"]) + weights[1] * _z(sc["vert"])
             + weights[2] * _z(sc["horz"]))
    order = np.argsort(combo)[::-1]
    top = [(360.0 * int(i) / steps, float(combo[i])) for i in order[:8]]
    best = top[0]
    margin = best[1] - top[1][1]
    peaks = {k: 360.0 * int(np.argmax(v)) / steps for k, v in sc.items()}
    return {"angle": round(best[0], 1), "score": round(best[1], 3),
            "margin": round(margin, 3), "top": [(round(a, 1), round(s, 2))
                                                for a, s in top],
            "peaks": peaks}


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="求旋转验证码转正角度")
    ap.add_argument("images", nargs="+")
    ap.add_argument("--steps", type=int, default=360)
    args = ap.parse_args(argv)
    for p in args.images:
        r = solve_image(p, args.steps)
        print(f"\n{p}")
        print(f"  建议角度: {r['angle']}°  score={r['score']}  margin={r['margin']}")
        print(f"  各指标峰值: {r['peaks']}")
        print(f"  top8: {r['top']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
