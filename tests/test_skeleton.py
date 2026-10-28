"""事实骨架层测试(全离线, 不调 LLM)。

这一层存在的唯一目的: **让写稿模型手里没有原句可抄**。
所以测试盯的是"事实一条不漏"和"回退必须安全", 不是措辞。
"""
from __future__ import annotations

import pytest

from pipeline import rewriter, skeleton
from pipeline.skeleton import Skeleton, extract, render_brief


@pytest.fixture(autouse=True)
def _clean_cache():
    skeleton.clear_cache()
    yield
    skeleton.clear_cache()


# ---------- 事实抽取: 漏一个模型就会编 ----------

def test_extract_catches_counts_and_dates():
    t = ("2027年国考职位表已出, 招聘3.57万人, 涉及19426个岗位, "
         "报名时间10月15日到10月24日, 共418页Excel。")
    sk = extract(t)
    assert "3.57万人" in sk.numbers
    assert "19426个" in sk.numbers
    assert any("2027年" in d for d in sk.dates)
    assert "Excel" in sk.docs


def test_extract_catches_titles_codes_and_links():
    t = "推荐《高性价比人生指南》，提取码：8888，链接 [[LINK:0]] 自取。"
    sk = extract(t)
    assert "《高性价比人生指南》" in sk.titles
    assert "8888" in sk.codes
    assert "[[LINK:0]]" in sk.links


def test_extract_dedupes_repeated_facts():
    sk = extract("3.57万人 3.57万人 3.57万人")
    assert sk.numbers == ["3.57万人"]


def test_extract_empty_is_falsy_but_safe():
    sk = extract("")
    assert not sk
    assert "没有可抽取" in sk.text()


def test_extract_keeps_extraction_code_not_swallowed_by_numbers():
    """提取码 4-8 位纯数字时, 不能被当成"数量"吞掉格式。"""
    sk = extract("密码：2024")
    assert "2024" in sk.codes


# ---------- 渲染: 只给事实和要点 ----------

def test_render_brief_has_no_original_sentences():
    sk = Skeleton(numbers=["3.57万人"])
    brief = render_brief(sk, ["岗位表可筛专业", "报名有截止日"], title="国考岗位表")
    assert "3.57万人" in brief
    assert "岗位表可筛专业" in brief
    assert "原选题方向: 国考岗位表" in brief
    assert "不要照抄" in brief


# ---------- 缓存: 三个版本共用一次压缩 ----------

def test_cache_roundtrip():
    key = skeleton.cache_key("t", "内容" * 100)
    assert skeleton.cached(key) is None
    skeleton.remember(key, ["a", "b"])
    got = skeleton.cached(key)
    assert got == ["a", "b"]
    got.append("c")               # 外部改动不能污染缓存
    assert skeleton.cached(key) == ["a", "b"]


def test_cache_key_differs_by_content():
    assert skeleton.cache_key("t", "a" * 50) != skeleton.cache_key("t", "b" * 50)


# ---------- 提示词: 骨架模式下原文不许出现 ----------

def test_skeleton_prompt_never_contains_original_text():
    from prompts.rewrite import build_user_prompt

    original = "这是原文里的一句话, 长度足够长, 用来验证它不会被塞进提示词。"
    brief = render_brief(extract(original), ["要点一"], title="标题")
    p = build_user_prompt("expand", "标题", original, {"[[LINK:0]]": "u"},
                          image_count=3, min_images=2, skeleton_brief=brief)

    assert "没有原文" in p
    assert "这是原文里的一句话" not in p, "骨架模式下原文原句绝不能进 prompt"
    assert "[[LINK:0]]" in p, "占位符说明必须还在"


def test_normal_prompt_still_contains_original_text():
    from prompts.rewrite import build_user_prompt

    original = "短推文原文内容, 只有一百来字。"
    p = build_user_prompt("expand", "标题", original, {}, image_count=0, min_images=0)
    assert original in p, "没启用骨架时行为必须和以前一致"


# ---------- 开关与回退 ----------

def test_skeleton_skipped_for_short_original(monkeypatch):
    monkeypatch.setattr(rewriter.settings, "skeleton_enabled", True)
    monkeypatch.setattr(rewriter.settings, "skeleton_min_chars", 400)
    brief, spent = rewriter._skeleton_brief("t", "短" * 100, "expand")
    assert brief == "" and spent == 0


def test_skeleton_skipped_when_disabled(monkeypatch):
    monkeypatch.setattr(rewriter.settings, "skeleton_enabled", False)
    brief, _ = rewriter._skeleton_brief("t", "长" * 800, "expand")
    assert brief == ""


def test_skeleton_skipped_for_rewrite_mode(monkeypatch):
    monkeypatch.setattr(rewriter.settings, "skeleton_enabled", True)
    monkeypatch.setattr(rewriter.settings, "skeleton_min_chars", 400)
    brief, _ = rewriter._skeleton_brief("t", "长" * 2000, "rewrite")
    assert brief == ""


def test_skeleton_builds_brief_when_llm_works(monkeypatch):
    monkeypatch.setattr(rewriter.settings, "skeleton_enabled", True)
    monkeypatch.setattr(rewriter.settings, "skeleton_min_chars", 100)
    monkeypatch.setattr(rewriter, "call_llm",
                        lambda *a, **k: ('{"points": ["要点甲", "要点乙"]}', "m", 33))

    brief, spent = rewriter._skeleton_brief("标题", "原文" * 200, "expand")
    assert "要点甲" in brief and "要点乙" in brief
    assert spent == 33
    assert "原文" * 200 not in brief


def test_skeleton_falls_back_when_llm_raises(monkeypatch):
    """压缩失败必须回退, 不能让整篇作废。"""
    monkeypatch.setattr(rewriter.settings, "skeleton_enabled", True)
    monkeypatch.setattr(rewriter.settings, "skeleton_min_chars", 100)

    def boom(*a, **k):
        raise RuntimeError("network down")

    monkeypatch.setattr(rewriter, "call_llm", boom)
    brief, _ = rewriter._skeleton_brief("标题", "原文" * 200, "expand")
    assert brief == ""


def test_skeleton_falls_back_when_points_empty(monkeypatch):
    monkeypatch.setattr(rewriter.settings, "skeleton_enabled", True)
    monkeypatch.setattr(rewriter.settings, "skeleton_min_chars", 100)
    monkeypatch.setattr(rewriter, "call_llm",
                        lambda *a, **k: ('{"points": []}', "m", 10))
    brief, _ = rewriter._skeleton_brief("标题", "原文" * 200, "expand")
    assert brief == ""


def test_skeleton_uses_cache_so_second_variant_costs_nothing(monkeypatch):
    monkeypatch.setattr(rewriter.settings, "skeleton_enabled", True)
    monkeypatch.setattr(rewriter.settings, "skeleton_min_chars", 100)
    calls = {"n": 0}

    def counting(*a, **k):
        calls["n"] += 1
        return '{"points": ["要点"]}', "m", 20

    monkeypatch.setattr(rewriter, "call_llm", counting)
    body = "原文" * 200
    _b1, t1 = rewriter._skeleton_brief("标题", body, "expand")
    _b2, t2 = rewriter._skeleton_brief("标题", body, "expand")

    assert calls["n"] == 1, "同一篇的多个版本必须共用一次压缩"
    assert t1 == 20 and t2 == 0
