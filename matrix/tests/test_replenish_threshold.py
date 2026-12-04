# -*- coding: utf-8 -*-
"""补料水位线必须与告警线同源（2026-11-27）。

钉的坑：补料线曾写死 `min_stock=3`（≈2 天），而告警线是 `supply_warn_days=5`
（≈5 天）。两把尺子不一致 → 看板说"偏紧"时补料器还在睡，等它动手已见底。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services.strategist import resolve_min_stock  # noqa: E402
from config.settings import get_settings  # noqa: E402


def test_default_tracks_alert_threshold() -> None:
    st = get_settings()
    assert resolve_min_stock(st, None) == int(st.supply_warn_days)


def test_explicit_value_overrides() -> None:
    st = get_settings()
    assert resolve_min_stock(st, 2) == 2
    assert resolve_min_stock(st, 9) == 9


def test_custom_alert_threshold_is_followed() -> None:
    st = get_settings().model_copy(update={"supply_warn_days": 7})
    assert resolve_min_stock(st, None) == 7


def test_never_zero_or_negative() -> None:
    st = get_settings().model_copy(update={"supply_warn_days": 0})
    assert resolve_min_stock(st, None) >= 1
