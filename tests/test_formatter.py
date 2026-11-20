"""排版渲染测试(全离线)。

关注三件事:
1. 加粗标记 `**xxx**` 真的渲染成 <strong>, 且不破坏链接、不留下裸星号
2. 转义没被绕过 —— 正文里的 `<script>` 必须是文本, 不是标签
3. `[卡片]` / `[获取]` 段落渲染成卡片, 且内部标记不会漏进成品
"""
from __future__ import annotations

from pipeline.formatter import (CARD_MARK, CTA_MARK, DEFAULT_THEME, to_html,
                                to_markdown)
from pipeline.rewriter import RewriteOutput, Section


def _out(*sections: Section) -> RewriteOutput:
    return RewriteOutput(title="标题", digest="摘要", sections=list(sections))


class TestBold:
    def test_bold_marked_up(self):
        html = to_html(_out(Section(type="paragraph", text="这是**重点**内容")))
        assert "<strong " in html
        assert "重点" in html
        assert "**" not in html, "裸星号不能留在成品里"

    def test_unpaired_bold_marker_dropped(self):
        html = to_html(_out(Section(type="paragraph", text="落单的**标记")))
        assert "**" not in html

    def test_bold_inside_heading_and_list(self):
        out = _out(
            Section(type="heading", level=2, text="**重点**小节"),
            Section(type="list", items=["**一**, 说明", "普通项"]),
        )
        html = to_html(out)
        assert html.count("<strong ") == 2, "标题和列表里的加粗都要生效"

    def test_bold_does_not_break_link(self):
        html = to_html(_out(
            Section(type="paragraph", text="**获取**: https://pan.quark.cn/s/AAAA")))
        assert 'href="https://pan.quark.cn/s/AAAA"' in html
        assert "<strong " in html


class TestEscape:
    def test_script_is_escaped(self):
        html = to_html(_out(Section(type="paragraph", text="<script>alert(1)</script>")))
        assert "<script>" not in html
        assert "&lt;script&gt;" in html

    def test_script_in_bold_is_escaped(self):
        html = to_html(_out(Section(type="paragraph", text="**<img onerror=x>**")))
        assert "<img onerror" not in html
        assert "&lt;img" in html

    def test_image_src_escaped(self):
        html = to_html(_out(Section(type="image_slot", index=0, caption="c")),
                       ['"><script>x</script>'])
        assert "<script>" not in html


class TestCards:
    def test_cta_card_rendered(self):
        html = to_html(_out(Section(
            type="paragraph", text=f"{CTA_MARK} https://pan.quark.cn/s/AAAA")))
        assert "获取方式" in html
        assert CTA_MARK not in html, "内部标记不能漏进成品"
        assert "border-radius:10px" in html

    def test_info_card_rendered(self):
        html = to_html(_out(Section(type="paragraph", text=f"{CARD_MARK} 一句话结论")))
        assert "一句话结论" in html
        assert CARD_MARK not in html
        assert "border-left:4px solid" in html

    def test_plain_paragraph_untouched(self):
        html = to_html(_out(Section(type="paragraph", text="普通段落")))
        assert "<section style=\"padding:0 4px" in html  # 外框
        assert html.count("<section ") == 1, "普通段落不该被包成卡片"
        assert "<p style=" in html

    def test_theme_colors_in_cards(self):
        out = _out(Section(type="paragraph", text=f"{CARD_MARK} 结论"),
                   Section(type="paragraph", text=f"{CTA_MARK} 链接"))
        assert "#07c160" in to_html(out, None, "green")
        assert "#2f6fd0" in to_html(out, None, "blue")
        assert "#e8833a" in to_html(out, None, "warm")


class TestMarkdown:
    def test_markers_do_not_leak(self):
        md = to_markdown(_out(
            Section(type="paragraph", text=f"{CARD_MARK} 结论"),
            Section(type="paragraph", text=f"{CTA_MARK} https://pan.quark.cn/s/A"),
        ))
        assert CARD_MARK not in md and CTA_MARK not in md
        assert "**获取方式**" in md, "CTA 在 md 里应是加粗标签"
        assert "> 结论" in md, "信息卡在 md 里退化成引用块"

    def test_bold_preserved_in_markdown(self):
        md = to_markdown(_out(Section(type="paragraph", text="这是**重点**")))
        assert "**重点**" in md, "Markdown 原生支持加粗, 原样保留"


def test_default_theme_still_renders():
    html = to_html(_out(Section(type="paragraph", text="正文")), None, DEFAULT_THEME)
    assert "正文" in html