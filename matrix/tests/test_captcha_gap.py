# -*- coding: utf-8 -*-
"""缺口识别判据回归（纯逻辑用假模块跑，真图只在装了模型的解释器上跑）。"""
from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.infra.captcha_gap import MIN_CONFIDENCE, drag_dx, gap_from_image  # noqa: E402


def _fake_slider(box, conf):
    """往 sys.modules 塞一个假 captcha_recognizer.slider，避开 cv2 依赖。"""
    mod = types.ModuleType("captcha_recognizer.slider")

    class Slider:
        def identify(self, *, source):
            self.source = source
            return box, conf

    mod.Slider = Slider
    pkg = types.ModuleType("captcha_recognizer")
    pkg.__path__ = []
    pkg.slider = mod
    return pkg, mod


def test_drag_dx_uses_left_edge_not_center():
    # 块贴左边缘时 dx 就是 x1；块有初始偏移时扣掉它（README 口径）
    assert drag_dx(194.07, 0) == 194.1
    assert drag_dx(194.07, 52) == 142.1
    assert drag_dx("174.88", "0") == 174.9


def test_gap_from_image_uses_box_x1(monkeypatch):
    pkg, mod = _fake_slider([194.07, 19.7, 239.8, 85.9], 0.951)
    monkeypatch.setitem(sys.modules, "captcha_recognizer", pkg)
    monkeypatch.setitem(sys.modules, "captcha_recognizer.slider", mod)
    r = gap_from_image("any.png")
    assert r["x"] == 194.07
    assert r["confidence"] == pytest.approx(0.951)
    assert r["engine"] == "onnx"
    assert r["why"] == ""


def test_low_confidence_gives_up_instead_of_guessing(monkeypatch):
    pkg, mod = _fake_slider([218, 20, 260, 86], MIN_CONFIDENCE - 0.01)
    monkeypatch.setitem(sys.modules, "captcha_recognizer", pkg)
    monkeypatch.setitem(sys.modules, "captcha_recognizer.slider", mod)
    r = gap_from_image("blurry.png")
    assert r["x"] is None
    assert "放弃" in r["why"]
    assert r["engine"] == "onnx"


def test_missing_library_reports_reason_without_fallback(monkeypatch):
    # 内置 python 没装模型 → 必须给明确原因，不能偷偷退回启发式
    monkeypatch.setitem(sys.modules, "captcha_recognizer.slider", None)
    r = gap_from_image("bg.png")
    assert r["x"] is None
    assert "captcha-recognizer" in r["why"]


def test_real_screenshots_when_model_available():
    pytest.importorskip("captcha_recognizer.slider", reason="模型装在系统 Python")
    imgs = sorted((ROOT / "data" / "screens").glob("slide-bg-1124-*.png"))
    imgs = [p for p in imgs if "onnx" not in p.name and "gap" not in p.name]
    assert len(imgs) >= 2
    for p in imgs[:2]:
        r = gap_from_image(p)
        assert r["engine"] == "onnx"
        assert r["confidence"] >= MIN_CONFIDENCE, (p.name, r)
        assert 150 < r["x"] < 230, (p.name, r)
