"""原文 0 图时的"内容速览卡"测试(全离线)。

背景: 抖音这类外站源**没有原图**, 之前正文 0 图直投 —— 草稿里一整屏干文字,
与本项目"配图强制"的原则自相矛盾。现在改成用**成稿自己的小节标题**渲染一张
速览卡垫底, 再由投放层传上微信图床换成 CDN 链接。

这里钉三件事:
  1. 卡片条目只取自稿件已有结构(**零编造**), 取不到就不硬凑;
  2. 编号/符号前缀要清干净("一、""1. "进了图里很难看);
  3. 官方 API 那条路的传图函数必须能吃本地文件(原先只认 http, 生成图传不上去)。
"""
from __future__ import annotations

import pytest

from pipeline import runner
from pipeline.rewriter import RewriteOutput, Section


# ---------------------------------------------------------------- 造数据
def _out(sections: list[Section], title: str = "测试标题") -> RewriteOutput:
    return RewriteOutput(title=title, digest="摘要", sections=sections, tokens=1)


# ------------------------------------------------ 入口: _card_entries
def test_card_entries_strips_numbering_and_symbols():
    """小节标题带"一、""1. ""【】"这类前缀, 进图前必须清掉。"""
    out = _out([
        Section(type="heading", text="一、这套资料包含什么", level=2),
        Section(type="heading", text="2. 怎么转存到自己的网盘", level=2),
        Section(type="heading", text="### 常见问题", level=2),
    ])
    got = runner._card_entries(out)
    assert got == ["这套资料包含什么", "怎么转存到自己的网盘", "常见问题"]


def test_card_entries_falls_back_to_list_items():
    """短稿常常没有小节 —— 退回列表要点, 而不是直接放弃出图。"""
    out = _out([
        Section(type="paragraph", text="正文一段"),
        Section(type="list", items=["完整的评估题库", "附结果对照表"]),
    ])
    assert runner._card_entries(out) == ["完整的评估题库", "附结果对照表"]


def test_card_entries_empty_when_nothing_usable():
    """只有段落、没有小节也没有列表 → 返回空, 上层退回无图。

    ★ 这是"零编造"的底线: 不能为了让稿子有图, 就拿段落标题硬凑几句话。
    """
    out = _out([Section(type="paragraph", text="只有一段正文, 没有任何结构")])
    assert runner._card_entries(out) == []


def test_card_entries_dedupes_and_caps():
    out = _out([Section(type="heading", text=f"第{i}节", level=2) for i in range(10)]
               + [Section(type="heading", text="第0节", level=2)])
    got = runner._card_entries(out, limit=4)
    assert len(got) == 4
    assert len(set(got)) == 4


def test_card_entries_truncates_long_heading():
    out = _out([Section(type="heading", text="一、" + "很长的标题" * 12, level=2),
                Section(type="heading", text="二、另一个", level=2)])
    got = runner._card_entries(out)
    assert all(len(x) <= 24 for x in got)


# ------------------------------------------------ 退化: 无 Pillow / 无条目
def test_fallback_cards_returns_empty_without_entries():
    out = _out([Section(type="paragraph", text="没有结构")])
    assert runner._fallback_cards(out, "1_redian") == []


def test_fallback_cards_writes_a_file(tmp_path, monkeypatch):
    """正常路径: 生成一张 jpg, 文件名带中文标签(后台能一眼看出是什么图)。"""
    pytest.importorskip("PIL")
    monkeypatch.setattr(runner, "_outputs", lambda: tmp_path)
    out = _out([
        Section(type="heading", text="一、资料包含什么", level=2),
        Section(type="heading", text="二、怎么转存", level=2),
    ])
    got = runner._fallback_cards(out, "800383_douyin")
    assert len(got) == 1
    from pathlib import Path

    p = Path(got[0])
    assert p.is_file() and p.stat().st_size > 1000
    assert "内容速览" in p.name
    assert p.parent.name == "800383_douyin"


# ------------------------------------------------ 传输: 官方路吃本地文件
def test_read_img_source_accepts_local_file(tmp_path, monkeypatch):
    from config.settings import settings
    from publishers import wechat_draft

    monkeypatch.setattr(settings, "output_dir", str(tmp_path))
    p = tmp_path / "a.png"
    p.write_bytes(b"\x89PNG\r\n")
    content, name, ct = wechat_draft._read_img_source(str(p))
    assert content == b"\x89PNG\r\n"
    assert name == "a.png"
    assert ct == "image/png"


def test_read_img_source_rejects_missing_file(tmp_path):
    from publishers import wechat_draft

    with pytest.raises(wechat_draft.DraftError):
        wechat_draft._read_img_source(str(tmp_path / "nope.jpg"))


# ------------------------------------------------ 封面: 英文不能断词
def test_cover_wrap_keeps_english_word_whole():
    """封面标题换行不能把 WinDynamicDesktop 砍成 "WinDynamicDeskto / p"。"""
    from core import cover

    class Draw:
        @staticmethod
        def textlength(s, font=None):
            return len(s) * 10

    class Font:
        size = 1

    lines = cover._wrap(Draw(), "WinDynamicDesktop 免费开源 动态壁纸", Font(), 120)
    assert any("WinDynamicDesktop" in ln for ln in lines)
    # 不能出现 "WinDynamicDeskto" 这种被截断的独立行
    assert "WinDynamicDeskto" not in [ln.strip() for ln in lines]
    assert "".join(lines).replace(" ", "").startswith("WinDynamicDesktop")
