# -*- coding: utf-8 -*-
"""拟人轨迹判据：峰值位置、y 漂移、静止帧、单调性。"""
from __future__ import annotations

import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.infra.human_track import MAX_Y_DRIFT, human_track  # noqa: E402


def test_track_bounds_and_monotonic():
    pts = human_track(180, rng=random.Random(7))
    assert pts[0] == (0.0, 0.0)
    assert pts[-1] == (180.0, 0.0)
    xs = [p[0] for p in pts]
    assert all(b >= a for a, b in zip(xs, xs[1:]))
    assert max(abs(y) for _, y in pts) <= MAX_Y_DRIFT + 0.6


def test_peak_speed_near_75_percent():
    # 旧 ease-out 的峰值在 5~20%，这是要修掉的机器指纹
    for seed in range(12):
        pts = human_track(180, rng=random.Random(seed), steps=40)
        deltas = [pts[i][0] - pts[i - 1][0] for i in range(1, len(pts))]
        peak = max(range(len(deltas)), key=lambda i: deltas[i])
        assert 0.60 <= peak / len(deltas) <= 0.90, (seed, peak / len(deltas))


def test_still_frames_present_but_few():
    pts = human_track(180, rng=random.Random(3), steps=50)
    still = sum(1 for i in range(1, len(pts)) if pts[i][0] == pts[i - 1][0])
    assert 1 <= still <= 4


def test_negative_dx_keeps_direction():
    pts = human_track(-150, rng=random.Random(1))
    assert pts[-1] == (-150.0, 0.0)
    xs = [p[0] for p in pts]
    assert all(b <= a for a, b in zip(xs, xs[1:]))
