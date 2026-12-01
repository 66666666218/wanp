"""本轮质量修复的回归测试。

覆盖四件事:
  1. 抓不到原文时必须显式禁止编造(no_source)
  2. 事实核对能识别"成稿有、原文没有"的规格
  3. 定点修复容忍全半角/空白差异
  4. 自动补插配图不再一律用"配图"当说明
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline import facts  # noqa: E402
from pipeline.formatter import ensure_images  # noqa: E402
from pipeline.rewriter import RewriteOutput, Section  # noqa: E402


# ---------------------------------------------------------------- no_source
def test_no_source_prompt_forbids_invention():
    from prompts.rewrite import build_user_prompt

    p = build_user_prompt("expand", "标题", "", {}, image_count=0, min_images=0,
                          no_source=True)
    assert "没有拿到文章原文" in p
    assert "不要编造" in p


def test_normal_prompt_has_no_warning():
    from prompts.rewrite import build_user_prompt

    p = build_user_prompt("expand", "标题", "有一段真实原文。", {},
                          image_count=0, min_images=0, origin="redian")
    assert "没有拿到文章原文" not in p


def test_external_origin_still_warns():
    from prompts.rewrite import build_user_prompt

    p = build_user_prompt("expand", "标题", "素材卡", {}, image_count=0,
                          min_images=0, origin="douyin")
    assert "短视频平台" in p


# ---------------------------------------------------------------- facts
def test_facts_flags_invented_spec():
    src = "这份资料共 300 页，包含 20 套模板。"
    draft = "这份资料共 500 页，包含 20 套模板，改起来很快。"
    fc = facts.check(draft, src)
    assert fc.checked
    assert "500页" in fc.unknown
    assert "300页" not in fc.unknown
    assert "20套" not in fc.unknown


def test_facts_skips_without_source():
    fc = facts.check("成稿 500 页", "")
    assert not fc.checked
    assert fc.ok


def test_facts_flags_unknown_title_and_code():
    src = "资料包含《高频考点手册》，提取码 abcd。"
    draft = "资料包含《冲刺押题册》，提取码 wxyz。"
    fc = facts.check(draft, src)
    assert any("冲刺押题册" in x for x in fc.unknown)
    assert "wxyz" in fc.unknown
    # 反向也要能看出来: 原文的书名/提取码成稿没提
    assert any("高频考点手册" in x for x in fc.missing)
    assert "abcd" in fc.missing


# ---------------------------------------------------------------- 公众号长度
def test_fit_wechat_truncates_hard_limits():
    from pipeline.rewriter import DIGEST_MAX, TITLE_MAX, fit_wechat

    title, digest, notes = fit_wechat("标" * 80, "摘" * 200)
    assert len(title) == TITLE_MAX
    assert len(digest) == DIGEST_MAX
    assert any("标题" in n for n in notes)
    assert any("摘要" in n for n in notes)


def test_fit_wechat_warns_long_but_keeps():
    from pipeline.rewriter import fit_wechat

    title, digest, notes = fit_wechat("标" * 40, "摘要")
    assert title == "标" * 40
    assert any("偏长" in n for n in notes)
    assert digest == "摘要"


# ---------------------------------------------------------------- polish
def test_polish_matches_across_full_half_width():
    from pipeline.runner import _apply_polish

    out = RewriteOutput(title="t", digest="d", sections=[
        Section(type="paragraph", text="值得一提的是，这套模板挺好用。"),
    ])
    # 模型返回的原句用了半角逗号/没有标点, 也应能对齐
    n = _apply_polish(out, {"值得一提的是,这套模板挺好用": "这套模板改起来挺顺手。"})
    assert n == 1
    assert "挺顺手" in out.sections[0].text


# ---------------------------------------------------------------- captions
def test_auto_inserted_image_uses_nearby_caption():
    out = RewriteOutput(title="t", digest="d", sections=[
        Section(type="heading", level=2, text="一、资料包含什么"),
        Section(type="paragraph", text="第一段正文。"),
        Section(type="paragraph", text="第二段正文。"),
    ])
    out2, added, _ = ensure_images(out, ["a", "b", "c"], min_images=2)
    assert added == 2
    caps = [s.caption for s in out2.sections if s.type == "image_slot"]
    assert "一、资料包含什么" in caps
    assert "配图" not in caps


@pytest.mark.parametrize(("text", "limit", "expect"), [
    # 2026-12-01 实测 10 号 100000107：按 16 字切正好切出「入口链接：https://pan…」，
    # 半截地址既不是真链接，又会被发表的裸链审查当成本篇之外的地址整批拦死。
    ("入口链接：https://pan.xunlei.com/s/VP49Z9QhN9Et8G0lN4xiWgoyA1?pwd=k8a3",
     16, "入口链接…"),
    ("下载地址 post.example.test/share 先保存", 16, "下载地址…"),
    ("192.0.2.1/share", 16, "192.0.2.1/share"),
    ("这次的 lovei 测试入口配合截图看效果更好", 16, "这次的 lovei 测试入口配合…"),
])
def test_auto_caption_never_cuts_an_address(text: str, limit: int, expect: str):
    from pipeline.formatter import _head_prefix

    got = _head_prefix(text, limit)
    assert got == expect
    # 关键断言：结果里不允许出现半截地址的任何形态
    for marker in ("://", "www.", "pan.", "post."):
        if marker in text:
            assert marker not in got


def test_auto_caption_with_only_address_becomes_empty():
    """只剩协议头的图注直接留空（渲染层会跳过），宁缺不漏。"""
    from pipeline.formatter import _head_prefix

    assert _head_prefix("https://pan.xunlei.com/s/abc", 16) == ""


# ---------------------------------------------------------------- path safety
def test_safe_name_rejects_dot_dot():
    from pipeline.runner import _safe_name

    assert _safe_name("..") == "untitled"
    assert _safe_name(".") == "untitled"
    assert _safe_name("正常标题") == "正常标题"


# ---------------------------------------------------------------- 控制台编码
def test_safe_console_replaces_gbk_unencodable(monkeypatch):
    """Windows 控制台是 GBK 时, 日志里的 ℹ 不能让 print 抛异常。"""
    from core import log as L

    class _Out:
        encoding = "gbk"

    monkeypatch.setattr(L.sys, "stdout", _Out())
    out = L._safe_console("ℹ 类目扎堆")
    assert "ℹ" not in out
    assert "类目扎堆" in out


# ---------------------------------------------------------------- 多版并发
def test_first_pass_parallel_keeps_order_and_errors(monkeypatch):
    from types import SimpleNamespace

    from pipeline import runner as R

    def fake_rewrite(**kw):
        if kw["style"] == "hype":
            raise RuntimeError("boom")
        return kw["style"]

    monkeypatch.setattr(R, "rewrite", fake_rewrite)
    plan = [("practical", 0.75), ("hype", 0.75), ("deep", 0.87)]
    got = R._first_pass_rewrites(
        plan,
        cd=SimpleNamespace(title="t", origin="redian"),
        sw=SimpleNamespace(text="原文", placeholders={}),
        art=SimpleNamespace(images=[]),
        mode="expand", min_images=0, bench_note="", no_source=False,
        extra_instruction="", concurrency=3,
    )
    assert got[0] == "practical"
    assert isinstance(got[1], RuntimeError)
    assert got[2] == "deep"


# ---------------------------------------------------------------- 需求源开关
def test_demand_xianyu_switch(monkeypatch):
    """本项目产出是公众号草稿: 关掉后需求分不再看闲鱼, 打开后恢复。"""
    from config.settings import settings
    from sources import demand

    monkeypatch.setattr(settings, "demand_xianyu", False)
    assert "xianyu" not in {s[0] for s in demand.active_sources()}

    monkeypatch.setattr(settings, "demand_xianyu", True)
    assert "xianyu" in {s[0] for s in demand.active_sources()}
