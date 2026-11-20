"""出稿结构自检(quality.py) 与 AI 味闸的规则层测试。"""
from __future__ import annotations

from pipeline import quality
from pipeline.rewriter import RewriteOutput, Section


def _out(*sections, title="Win11 调成灰度的正确姿势"):
    return RewriteOutput(title=title, digest="d", sections=list(sections))


def test_opening_restating_title_flagged():
    out = _out(
        Section(type="paragraph", text="Win11 调成灰度的正确姿势，就是这样。"),
        Section(type="paragraph", text="按 Win+I 打开设置，进入辅助功能里的颜色滤镜。"),
        Section(type="paragraph", text="选灰度后整个桌面都会变灰，看久眼睛不累。"),
    )
    n = quality.check(out)
    assert any("复述标题" in x for x in n.notes), n.notes


def test_quoted_resource_name_not_flagged():
    """prompt 要求第一段出现一次资源全名(常带引号), 这不等于复读标题。"""
    out = _out(
        Section(type="paragraph",
                text="先说结论：「为什么别人作品集能拿到海外 offer」这份案例，适合正在准备留学申请的同学。"),
        Section(type="heading", level=2, text="一、它包含什么"),
        Section(type="paragraph", text="里面有完整的产品方向作品集拆解，以及每页为什么这样排。"),
    )
    assert not any("复述标题" in x for x in quality.check(out).notes), quality.check(out).notes


def test_fresh_opening_not_flagged():
    out = _out(
        Section(type="heading", level=2, text="一、先开颜色滤镜"),
        Section(type="paragraph", text="按 Win+I 打开设置，进入辅助功能里的颜色滤镜。"),
        Section(type="paragraph", text="选灰度后整个桌面都会变灰，看久眼睛不累。"),
    )
    n = quality.check(out)
    assert not any("复述标题" in x for x in n.notes), n.notes


def test_missing_headings_flagged():
    out = _out(*[Section(type="paragraph", text=f"第{i}段，讲一个具体的操作细节。")
                 for i in range(4)])
    assert any("小标题" in x for x in quality.check(out).notes)


def test_list_heavy_flagged():
    out = _out(
        Section(type="list", items=["一", "二", "三"]),
        Section(type="list", items=["四", "五", "六"]),
        Section(type="list", items=["七", "八", "九"]),
    )
    assert any("列表" in x or "清单" in x for x in quality.check(out).notes)


def test_card_paragraphs_not_counted_as_body():
    """卡片/获取卡不进"正文段落"统计, 否则会误判段落过短。"""
    body = "这是一段足够长的正文说明，用来确认段落长度统计不会被卡片干扰。" * 1
    out = _out(
        Section(type="heading", level=2, text="标题"),
        Section(type="paragraph", text=body),
        Section(type="paragraph", text="[卡片] 结论"),
        Section(type="paragraph", text="[获取] https://pan.quark.cn/s/A"),
    )
    assert not quality.check(out).notes, quality.check(out).notes


def test_clean_draft_has_no_notes():
    long = "这段话说清楚了资源是什么、怎么用、适合谁，内容信息密度足够，不是空话。"
    out = _out(
        Section(type="heading", level=2, text="一、这是什么"),
        Section(type="paragraph", text=long),
        Section(type="heading", level=2, text="二、怎么用"),
        Section(type="paragraph", text=long),
    )
    assert not quality.check(out), quality.check(out).notes


def test_report_joins_notes():
    n = quality.Notes(notes=["甲", "乙"])
    assert quality.report(n) == "甲; 乙"
    assert bool(n) is True
