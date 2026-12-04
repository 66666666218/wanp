# -*- coding: utf-8 -*-
"""文案 prompt 质量约束（2026-11-27 用户问「输出文本质量能否优化」）。

钉的坑：
1. 「我按几类理了一遍」以前是 `_SAFE_COPY_RULES` 里**亲自教给模型**的
   推荐句式，所以几十条物料里反复出现 —— 模板化是自造的，不是模型的锅。
2. 「我见过80%的人死在3月」的 80% 是模型编的。外部素材有 `_GROUNDED_RULES`
   管着，纯干货帖之前没有任何反编造约束。
3. 「说点实在的」「先说结论」开头连着几天出现，人设轮换救不了句撞车。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import vendor.llm_client as lc  # noqa: E402


def _capture(monkeypatch, result: str) -> list[str]:
    """替换底层 _chat，返回调用时的 (system, user) 便于断言 prompt。"""
    seen: list[str] = []

    def fake(_base, _key, _model, system, user, **_kw):
        seen.extend([system, user])
        return result

    monkeypatch.setattr(lc, "_chat", fake)
    return seen


def test_recommended_ctas_no_longer_include_overused_phrase():
    assert "我按几类理了一遍" in lc._SAFE_COPY_RULES, "仍应显式禁掉"
    assert "不要写" in lc._SAFE_COPY_RULES, "必须是禁令而非推荐"
    # 句式池化：要给出多个可轮换选项，不能只留一句
    assert "按科目分了下" in lc._SAFE_COPY_RULES
    assert "放在一块儿了" in lc._SAFE_COPY_RULES


def test_anti_fabrication_and_cliche_rules_exist():
    assert "不许编造任何具体数字" in lc._ANTI_FABRICATION_RULES
    assert "80%的人" in lc._ANTI_FABRICATION_RULES
    assert "说点实在的" in lc._ANTI_CLICHE_RULES


def test_rewrite_prompt_carries_new_rules(monkeypatch):
    seen = _capture(monkeypatch, "新标题\n\n正文写够四十个字以上就行啊这里凑一下。")
    out = lc.rewrite("http://x", "k", "m", title="旧标题",
                     content="这是一段足够长的原文内容用来触发改写逻辑" * 2)
    assert out is not None
    user = seen[1]
    assert lc._ANTI_FABRICATION_RULES in user
    assert lc._ANTI_CLICHE_RULES in user
    assert "不要写'我按几类理了一遍'" in user


def test_draft_prompt_carries_new_rules(monkeypatch):
    seen = _capture(monkeypatch, "标题一\n标题二\n标题三\n\n正文写够四十个字以上就行啊这里凑一下。")
    out = lc.draft("http://x", "k", "m", topic="考研资料怎么选")
    assert out is not None
    user = seen[1]
    assert lc._ANTI_FABRICATION_RULES in user
    assert lc._ANTI_CLICHE_RULES in user
    assert lc._GROUNDED_RULES not in user, "未给外部素材时不该开有据模式"
