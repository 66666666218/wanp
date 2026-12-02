# -*- coding: utf-8 -*-
"""百度滑动拼图缺口识别（本地 ONNX，`captcha-recognizer`）。

## 为什么不用自研模板匹配
2026-11-24 两张真实 wappass 缺口图对照：

| 图 | captcha-recognizer | 自研 `slide_gap_finder` |
|---|---|---|
| `slide-bg-1124-163354.png` | x1=194.07, conf=0.951 | x≈218（偏 24px） |
| `slide-bg-1124-163523.png` | x1=174.88, conf=0.953 | 覆盖率 0.01%，直接失败 |

自研判据两题不互认；把 `.passMod_puzzle-block` 当缺口模板更是自己匹配自己
（x=0 / conf=1.000）。**这里只做模型判据，启发式留在 `tools/slide_gap_finder.py`
作为历史实验，不许再当兜底**（低置信时放弃拖动，而不是拿不可靠的答案去撞风控）。

## API 实况（1.0.2）
    from captcha_recognizer.slider import Slider   # 注意包名下还有一层 .slider
    box, conf = Slider().identify(source=png_path)  # box = [x1, y1, x2, y2]
实测 `identify(source=...)` 单图约 0.14s；环境装在系统 Python
`C:\\Program Files\\Python313\\python.exe`（服务与浏览器工具用的那个），
WorkBuddy 内置 python 没装 —— 所以导入放在函数里，缺库时给明确原因。

## 位移口径
README：`拖动距离 = 缺口 x1 − 滑块初始 offset`。
offset 取 DOM 里 block 元素相对 background 元素左边缘的偏移（`krect.x - brect.x`）。
块宽与缺口宽不一致时按"左缘对左缘"，不按中心猜。
"""
from __future__ import annotations

from pathlib import Path

#: 低于此置信度视为没看清：放弃拖动，等人工给 dx，绝不拿猜的值去试。
MIN_CONFIDENCE = 0.8


def gap_from_image(png: str | Path, *, min_confidence: float = MIN_CONFIDENCE) -> dict:
    """识别背景图里的缺口，返回 `{x, confidence, engine, why}`。

    `x` 是缺口**左边缘**（模型 box[0]），相对图片像素坐标，未做 CSS 缩放换算。
    识别不出来时 `x=None` 且一定有 `why`；任何情况下都不回退到启发式。
    """
    try:
        from captcha_recognizer.slider import Slider
    except ImportError as exc:
        return {"x": None, "confidence": 0.0, "engine": None,
                "why": f"缺 captcha-recognizer（用系统 Python 跑）: {exc}"}
    try:
        box, conf = Slider().identify(source=str(png))
    except Exception as exc:  # noqa: BLE001 推理失败按"没看清"处理，不猜
        return {"x": None, "confidence": 0.0, "engine": "onnx",
                "why": f"模型推理失败: {exc}"}
    conf = float(conf)
    if conf < min_confidence:
        return {"x": None, "confidence": conf, "engine": "onnx",
                "why": f"置信度 {conf:.3f} < {min_confidence}，放弃拖动"}
    return {"x": float(box[0]), "confidence": conf, "engine": "onnx",
            "why": ""}


def drag_dx(gap_x: float, block_offset: float) -> float:
    """缺口左缘 − 滑块初始偏移 = 应拖像素（保留 1 位小数）。"""
    return round(float(gap_x) - float(block_offset), 1)
