"""合规检测的漏检回归。

★ 起因: prompt 里明确写了"不许用 100%", 但检测词表里只有连写的 "100%有效",
  于是"这套方案 100% 有效"被判 clean —— 提示词和检测器对不上,
  模型不听话时没有任何东西兜底。广告法禁的是绝对化承诺, 跟中间有没有空格无关。
"""
from __future__ import annotations

import pytest

from pipeline import compliance


@pytest.mark.parametrize("text,word", [
    ("这套方案 100% 有效", "100%"),
    ("效果百分百有效", "百分百"),
    ("永久免费下载", "永久免费"),
    ("终身免费使用", "终身免费"),
    ("全网唯一正版", "唯一"),
    ("全国第一的选择", "全国第一"),
    ("史上最强教程", "史上最强"),
])
def test_absolute_claims_are_caught(text, word):
    c = compliance.check(text)
    assert c.level == "warn"
    assert word in c.ad_hits


@pytest.mark.parametrize("text", [
    "永久删除这个文件",       # "永久"本身不是极限词, 搭配"免费/有效"才是
    "有 100 张图",
    "签前最好查一下",         # 建议语气的"最好"是误报
])
def test_normal_phrases_not_flagged(text):
    c = compliance.check(text)
    assert c.level == "clean"
    assert not c.ad_hits


def test_ai_cliche_text_scores_zero():
    """AI 味检测器必须真的能抓 —— 否则"文风 100 分"就是安慰剂。"""
    from pipeline import aiflavor

    text = ("随着信息技术的快速发展，数字化学习成为趋势。值得一提的是，这不仅提升了效率，"
            "更重塑了方式。这套课程是最好的选择，100% 覆盖知识点。综上所述，赶紧试试吧。")
    f = aiflavor.check(text)
    assert f.score < 60
    assert f.level != "clean"


def test_human_like_text_passes():
    from pipeline import aiflavor

    text = ("这套课我用了两周。前三天在装软件，第四天能自己做海报。"
            "缺点是更新慢，2024 年之后的内容还没补。学最新的 AI 修图得另外找。")
    f = aiflavor.check(text)
    assert f.score >= 80
