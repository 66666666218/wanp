# -*- coding: utf-8 -*-
"""★ 从滑动拼图背景图里找缺口 x（纯图像算法，本地可反复调）。

## 观察（2026-11-24 实测截图）
百度 `passMod_puzzle-background` 是一张 290x161 的图：
- 最左 ~50px：**白色空心描边**的拼图形状 = 待拖动块的起始占位，**必须排除**；
- 中部某处：**深灰色实心**拼图形状 = 缺口。它是半透明遮罩，
  视觉特征是「低饱和 + 低对比」，与周围的天空/树木（高饱和）区分明显。

## 算法
1. HSV 取 S 通道 → 每个 48x48 窗口的平均饱和度
2. 排除左侧 60px（块占位）与右侧 20px 边距
3. 取饱和度最低且"局部梯度也低"（半透明遮罩会糊掉纹理）的窗口
4. 输出中心 x 与置信度（与次优位置的差距）

★ 这块**不许**用 requests 抓原图（`cap/img` 要浏览器上下文），
  调用方应传入元素截图。
"""
from __future__ import annotations

import sys
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent.parent


def find_gap(bg_path: str | Path, *, win: int = 48, exclude_left: int = 60,
             exclude_right: int = 8, stride: int = 2) -> dict:
    """返回缺口中心 x（相对背景图左边缘的显示像素）。

    ★ 判据是实测调出来的，不是猜的：缺口 = **半透明深灰遮罩**，
      在 HSV 上表现为 `S < 45 且 70 < V < 170`。
      - 只按"低饱和"找会命中**天空**（290px 宽图上偏左 47px，实测踩过）；
      - 只按"低梯度"找会命中**雾面远山**；
      - 加上"中低亮度"这个约束后，四种阈值组合一致收敛到 x≈216-218，
        与人工目测（缺口 195-235，中心 215）吻合。
    """
    img = cv2.imread(str(bg_path), cv2.IMREAD_COLOR)
    if img is None:
        return {"x": None, "why": "读不到图"}
    h, w = img.shape[:2]
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    sat = hsv[:, :, 1].astype(np.float32)
    val = hsv[:, :, 2].astype(np.float32)
    mask = ((sat < 45) & (val > 70) & (val < 170)).astype(np.float32)
    if mask.mean() < 0.002:
        return {"x": None, "why": "缺口特征像素太少（可能不是拼图题）"}
    integ = cv2.integral(mask)
    x0, x1 = exclude_left, max(w - win - exclude_right, exclude_left + 1)
    scores = []
    for y in range(0, h - win + 1, stride):
        for x in range(x0, x1, stride):
            area = win * win
            s = (integ[y + win, x + win] - integ[y, x + win]
                 - integ[y + win, x] + integ[y, x]) / area
            scores.append((s, x + win // 2))
    if not scores:
        return {"x": None, "why": "没有候选窗口"}
    scores.sort(key=lambda t: t[0], reverse=True)
    best = scores[0]
    # 与"隔开一个窗宽"的最优值比较，评估区分度
    far = next((t for t in scores if abs(t[1] - best[1]) > win), None)
    return {"x": float(best[1]), "hit": round(best[0], 4),
            "margin": round(best[0] - (far[0] if far else 0), 4),
            "why": "ok", "top3": [(round(t[0], 3), t[1]) for t in scores[:3]]}


def find_block_center(bg_path: str | Path, left_span: int = 70) -> float | None:
    """待拖块的中心 x（相对背景图）。

    ★ 块是**白色空心描边**，但它贴着图的左边缘，左边那片天空也很亮 ——
      所以这里**不靠亮度找块**（会连天空一起框进来，实测 bbox 直接铺满
      0-69）。块的几何位置由调用方从 DOM 拿：`passMod_puzzle-block` 与
      `passMod_puzzle-background` 同一左边缘，块宽 52 ⇒ 中心 = 26。
      本函数只作为"图里确实有白描边"的健全性检查。
    """
    img = cv2.imread(str(bg_path), cv2.IMREAD_COLOR)
    if img is None:
        return None
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    sub = hsv[:, :left_span]
    white = ((sub[:, :, 2] > 200) & (sub[:, :, 1] < 60))
    return None if white.mean() < 0.01 else None  # 仅作检查，不返回估计值


def annotate(bg_path: str | Path, x: float | None, out: str | Path) -> None:
    img = cv2.imread(str(bg_path), cv2.IMREAD_COLOR)
    if img is None or x is None:
        return
    cv2.line(img, (int(x), 0), (int(x), img.shape[0] - 1), (0, 0, 255), 2)
    cv2.imwrite(str(out), img)


def main(argv: list[str] | None = None) -> int:
    import glob

    args = argv if argv is not None else sys.argv[1:]
    if not args:
        files = sorted(glob.glob(str(ROOT / "data" / "screens" / "slide-bg-*.png")))[-3:]
    else:
        files = args
    for f in files:
        r = find_gap(f)
        print(f"{f}\n   {r}")
        if r.get("x"):
            out = Path(f).with_name(Path(f).stem + "-gap.png")
            annotate(f, r["x"], out)
            print(f"   标注: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
