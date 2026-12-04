# -*- coding: utf-8 -*-
"""LLM-as-judge 文案评分（2026-11-27）。

钉的坑：
1. 规则分看不见"通篇正确但没信息量"和"编了具体细节",这两类只能靠模型。
2. 评分失败必须返回 None 而不是 0 —— 0 是"判它很差",None 是"没判",
   在选题排序里含义完全不同。
3. temperature 必须是 0.2(评分要可复现,不是创作)。
4. 输出 JSON 偶尔被 ```json 包裹或多一句前言,解析器要能抠出来。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app.services.llm_judge as lj  # noqa: E402

BODY = ("去年备考踩过一个坑：一直拿空白草稿纸模考，上考场才发现答题卡"
        "涂卡区、大题框线位置完全没概念，政治大题写串行，白白丢分。"
        "后来我把近十年真题按套整理，每周日掐表做，写完对照格子看哪里挤了。")


def test_parse_strict_json():
    raw = ('{"info": 22, "human": 18, "credible": 25, "original": 15,'
           ' "reasons": ["开头套话", "CTA 模板化"]}')
    out = lj._parse(raw)
    assert out["score"] == 80
    assert out["level"] == "good"
    assert out["dims"] == {"info": 22, "human": 18, "credible": 25,
                           "original": 15}
    assert len(out["reasons"]) == 2


def test_parse_clamps_and_caps_reasons():
    out = lj._parse('{"info": 99, "human": -5, "credible": 20, "original": 20,'
                    ' "reasons": ["a","b","c","d"]}')
    assert out["dims"]["info"] == 25
    assert out["dims"]["human"] == 0
    assert len(out["reasons"]) == 3


def test_parse_rejects_garbage():
    assert lj._parse("这不是 JSON") is None
    assert lj._parse('{"info": "很高"}') is None
    assert lj._parse("") is None


def test_judge_captures_prompt_and_temperature(monkeypatch):
    seen = {}

    def fake(base, key, model, system, user, **kw):
        seen.update(base=base, system=system, user=user, kw=kw)
        return ('{"info": 20, "human": 20, "credible": 18, "original": 17,'
                ' "reasons": []}')

    monkeypatch.setattr(lj, "_chat", fake)
    out = lj.judge("考研答题卡合集", BODY)
    assert out["score"] == 75
    assert out["level"] == "fair"
    assert seen["kw"]["temperature"] == 0.2, "评分不许用创作温度"
    assert "考研答题卡合集" in seen["user"]
    assert "info" in seen["user"] and "credible" in seen["user"]


def test_judge_failure_returns_none_not_zero(monkeypatch):
    def boom(*_a, **_kw):
        raise RuntimeError("LLM 挂了")

    monkeypatch.setattr(lj, "_chat", boom)
    assert lj.judge("标题", BODY) is None
    assert lj.judge("标题", "") is None


def test_judge_truncates_long_body(monkeypatch):
    seen = {}

    def fake(_b, _k, _m, _s, user, **_kw):
        seen["user"] = user
        return '{"info": 20, "human": 20, "credible": 20, "original": 20}'

    monkeypatch.setattr(lj, "_chat", fake)
    lj.judge("标题", "很长的内容。" * 1000)
    assert "中间略" in seen["user"], "长文只送两头,套话都在两头"
    assert len(seen["user"]) < 4500
