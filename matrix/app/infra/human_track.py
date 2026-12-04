# -*- coding: utf-8 -*-
"""滑动验证码的拟人拖动轨迹（只借 `slider-captcha-lab` 的形态特征，不整包搬）。

## 为什么要换
旧代码用 `1 - (1-t)**2.2`（ease-out）：**第一步最快、后面越来越慢**，
峰值速度落在 5%~20% 进度。开源实测（阿里云 n=22，通过率 78.4%→90.9%）
给出的真机特征是：峰值速度在 **75% 进度**（末端甩鞭）、有 y 轴漂移、
约 **4% 静止帧**；教科书式平滑 ease-out 恰好是机器指纹。

## 本模块的取舍
- 速度权重 `w(t) = t * (1-t)**0.33`，连续峰值在 t = 0.75，离散积分后逐点移动；
- y 漂移幅度按轨道宽度收敛到 ≤6px：开源测的 ~38px 是宽轨道场景，
  百度 passMod 滑块轨道只有几十像素高，按 38px 拖会直接脱轨；
- 静止帧复制上一坐标（约 4%，至少 1 帧）；过冲回弹放在 `_human_drag`，
  不混进主体轨迹，免得回弹的几像素把"峰值在 75%"的判据带偏。

纯函数、无浏览器依赖，可直接单测。
"""
from __future__ import annotations

import math
import random

MAX_Y_DRIFT = 6.0
STILL_RATIO = 0.04


def human_track(dx: float, *, rng: random.Random | None = None,
                steps: int | None = None) -> list[tuple[float, float]]:
    """返回 [(dx_i, dy_i), ...]：相对起点的位移序列，首点 ≈0、末点 =(dx, 0)。

    `dx` 为负时按绝对值生成（调用方保证合理范围），y 漂移不随方向翻转。
    """
    r = rng or random
    n = steps if steps and steps >= 8 else r.randint(34, 46)
    dist = abs(float(dx))

    weights = []
    for i in range(1, n + 1):
        t = i / n
        weights.append(t * (1.0 - t) ** 0.33)
    total = sum(weights) or 1.0
    acc = 0.0
    pct = []
    for w in weights:
        acc += w
        pct.append(acc / total)

    amp = min(MAX_Y_DRIFT, max(2.0, dist * 0.03))
    phase = r.uniform(0.0, 2.0 * math.pi)
    pts: list[tuple[float, float]] = []
    for i, p in enumerate(pct):
        t = (i + 1) / n
        y = amp * math.sin(math.pi * t) * (0.65 + 0.35 * math.sin(3 * math.pi * t + phase))
        y += r.uniform(-0.6, 0.6)
        pts.append((math.copysign(dist * p, dx), y))

    # 静止帧：复制前一个点（最后一个必须留在终点）
    still = max(1, round(n * STILL_RATIO))
    # 从后往前插，前面的索引不受影响
    for idx in sorted(r.sample(range(1, n - 1), min(still, max(0, n - 2))),
                      reverse=True):
        pts.insert(idx, pts[idx - 1])

    pts[0] = (0.0, 0.0)
    pts[-1] = (float(dx), 0.0)
    return pts
