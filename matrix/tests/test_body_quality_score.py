# -*- coding: utf-8 -*-
"""文案质量分（2026-11-27 用户要「能看到文本质量」）。

钉的坑：
1. 原 `lint()` 只有 bad/warn 二分，换皮重发、编造百分比、套话开头
   全都不触发 —— 看板一片「没告警」不等于文案好。
2. 套话常出现在**第二分句**（「考研全年时间线，说点大实话：」），
   锚死行首会漏判。
3. 评分只提示不拦：它不能改变发布决定，否则修辞偏好会把素材饿死。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.services.body_quality import score  # noqa: E402

GOOD = (
    "去年备考时踩过一个坑：一直拿空白草稿纸做模考，结果上考场才发现"
    "答题卡上选择题涂卡区、大题框线位置完全没概念，白白丢分。"
    "后来我把近十年的真题按套整理了一遍，每周日掐表做，写完对照格子看哪里挤了。"
    "按科目分了下，英语一和英语二分开，政治涂卡加主观题完整一套，"
    "数学按题型分区。适合想提前熟悉涂卡节奏的人。"
)


def test_clean_copy_scores_full():
    out = score(GOOD)
    assert out["score"] == 100, out
    assert out["level"] == "good"
    assert out["issues"] == []


def test_fabricated_percentage_is_flagged():
    out = score(GOOD + "我见过80%的人死在3月的资料囤积症。")
    kinds = {x["kind"] for x in out["issues"]}
    assert "fabricated_number" in kinds
    assert out["score"] < 100


def test_cliche_in_second_clause_is_flagged():
    out = score("考研全年时间线，说点大实话：三月别急着刷真题。" + GOOD)
    assert "cliche_open" in {x["kind"] for x in out["issues"]}


def test_overused_cta_and_spam_are_flagged():
    text = GOOD + "我按几类理了一遍，需要的拿走，需要的自取，整理好了。"
    kinds = {x["kind"] for x in score(text)["issues"]}
    assert "overused_cta" in kinds
    assert "cta_spam" in kinds


def test_disclaimer_and_clickbait_title():
    out = score(GOOD + "资料源于网络，仅供学习参考，如有侵权秒删。",
                title="震惊！这份资料不看后悔")
    kinds = {x["kind"] for x in out["issues"]}
    assert {"disclaimer", "clickbait"} <= kinds


def _really_bad_copy() -> str:
    """真实烂稿的样子:套话开头 + 编造数字 + 用烂的 CTA + 免责声明。"""
    return ("说点实在的，我见过80%的人卡在这一步。"
            + GOOD
            + "我按几类理了一遍，资料源于网络，仅供学习参考，如有侵权秒删。")


def test_level_boundaries():
    assert score(GOOD)["level"] == "good"
    bad = score(_really_bad_copy(), title="震惊！必看")
    assert bad["level"] == "poor", bad
    assert bad["score"] < 70


def test_scoring_is_deterministic_and_never_negative():
    a, b = score(GOOD), score(GOOD)
    assert a == b, "同一篇稿跑两次必须同分"
    bad = score("短\n\n\n地址在这：" + "说点大实话，" * 10,
                title="必看全网最")
    assert 0 <= bad["score"] <= 100
    assert bad["score"] < 100
