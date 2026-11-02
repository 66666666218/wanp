"""服务端选题打分：权重/阈值/拦截。"""
from __future__ import annotations

from server import decide_rules as d


def _f(k, s, c=1.0):
    return {"key": k, "score": s, "conf": c}


def test_high_score_publishes():
    cand = {"article_id": 1, "title": "普通工具", "blocks": [],
            "factors": [_f("demand", 80), _f("supply", 70), _f("bench", 65),
                        _f("money", 75), _f("fresh", 60), _f("fit", 60),
                        _f("memory", 65), _f("risk", 80), _f("heat", 65)]}
    out = d.evaluate_candidate(cand)
    assert out["score"] >= d.PASS_LINE
    assert out["action"] == "publish"


def test_low_score_skips():
    out = d.evaluate_candidate({"article_id": 2, "title": "低分", "blocks": [],
                                "factors": [_f("demand", 30), _f("supply", 20)]})
    assert out["score"] < d.HOLD_LINE
    assert out["action"] == "skip"


def test_blocks_force_skip():
    out = d.evaluate_candidate({"article_id": 3, "title": "已发过", "blocks": ["已出过稿"],
                                "factors": [_f("demand", 100)]})
    assert out["action"] == "skip"
    assert "已出过稿" in out["blocks"]


def test_policy_block_added():
    out = d.evaluate_candidate(
        {"article_id": 4, "title": "高性价比人生指南PDF｜388页", "blocks": [],
         "factors": [_f("demand", 100)]},
        policy_block=lambda t: "页数红线" if "388页" in t else None)
    assert out["action"] == "skip"
    assert "页数红线" in out["blocks"]


def test_conf_zero_factor_yields():
    only = d.evaluate_candidate({"article_id": 5, "title": "x", "blocks": [],
                                 "factors": [_f("demand", 90, 0.0)]})
    assert only["score"] == 0.0
