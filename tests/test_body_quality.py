# -*- coding: utf-8 -*-
"""正文质量 + 队列不误清的回归测试(2026-11-20)。

锁的是三条**已经在生产里发生过**的事:

1. **去链化只剥不管善后** —— 存量素材 #51 里留着
   `...需要的自己转存,地址在这:` 加三个空行。读者一眼看出是模板没填好。
2. **零宽重洗永远落不了地** —— 阈值 3%,但重洗用密度 0.04 产出 3.8%
   ⇒ 每次发布都判超标、每次白洗一遍。
3. **盘停摆时把队列烧掉** —— 11-18~11-20 百度全被容量锁死,305 条本来
   好用的待转存链被按"入队超龄"判成 skipped,盘续费后也回不来。
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import Base, PanLink  # noqa: E402
from app.services import body_quality as bq  # noqa: E402
from app.services import pan_bridge, rewriter  # noqa: E402
from app.services.obfuscator import (ZW_RATIO_MAX, restyle,  # noqa: E402
                                     strip_zw, zw_ratio)


@pytest.fixture()
def db() -> Session:
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    return Session(eng)


class _Pan:
    """最小 PanLink 替身(只需要 origin_url)。"""
    def __init__(self, origin: str):
        self.origin_url = origin


# ---------------------------------------------------------------- 去链善后

def test_delink_removes_dangling_leadin() -> None:
    """`地址在这:` 这种整行引导 —— 剥完 URL 就该整行走人。"""
    body = ("这些是我自己筛下来的,放网盘里了。\n\n"
            "地址在这:\nhttps://pan.baidu.com/s/1abcDEF\n\n\n\n"
            "转存后建议按科目建文件夹归档。")
    out = rewriter._zhihu_de_link(body, _Pan("https://pan.baidu.com/s/1abcDEF"),
                                  "", "zhihu")
    assert "地址在这" not in out, out
    assert "pan.baidu.com" not in out
    assert "转存后建议按科目建文件夹归档" in out
    assert "\n\n\n" not in out, "连续空行没折叠"


def test_delink_trims_trailing_clause_keeps_meaning() -> None:
    """行尾挂引导时砍最后一个分句,不丢前面的信息。"""
    body = "放网盘里了,需要的自己转存,地址在这:https://pan.quark.cn/s/xyz"
    out = rewriter._zhihu_de_link(body, _Pan("https://pan.quark.cn/s/xyz"),
                                  "", "zhihu")
    assert "需要的自己转存。" in out, out
    assert "地址在这" not in out
    assert "pan.quark.cn" not in out


def test_delink_does_not_touch_untouched_lines() -> None:
    """没被剥过 URL 的行不许多嘴 —— `步骤如下:` 是正常写法。"""
    body = ("操作步骤如下:\n每天三小时啃讲义。\n\n"
            "完整版在 https://pan.baidu.com/s/1abc 自取。")
    out = rewriter._zhihu_de_link(body, _Pan("https://pan.baidu.com/s/1abc"),
                                  "", "zhihu")
    assert "操作步骤如下:" in out, "没被剥链的行被误修了"


def test_delink_strips_selfreport_disclaimer() -> None:
    """★ 2026-11-23 契约反转:正文里的"侵删/请支持正版"**要删掉,不许留**。

    旧实现是"没有就追加一句",理由是同行的声明出现率高。但那是把因果
    推反了:同行贴声明是因为他们确实在分发未授权内容,声明是他们的对冲;
    平台判的是"是否未经授权传播",不看你写没写"侵删"。而这句话明确写出
    "我知道这是盗版",版权方投诉时就是现成的证据。
    """
    body = ("资料都放好了。\n\n需要的同学去我主页简介的资料站自取。\n\n"
            "声明:内容来源网络收集整理,禁止商用,侵删。")
    out = rewriter._zhihu_de_link(body, None, "", "zhihu")
    assert out.count("资料站") == 1, out
    assert "侵删" not in out, f"盗版自认声明没被剥掉:{out}"
    assert "仅供学习" not in out and "支持正版" not in out


def test_delink_adds_cta_when_missing() -> None:
    out = rewriter._zhihu_de_link("一段正常正文,讲资料怎么用。" * 3, None, "",
                                  "zhihu")
    assert bq.has_cta(out)
    # ★ 不再追加免责声明(2026-11-23),见上一个测试的 docstring
    assert not bq.has_disclaimer(out), out


def test_delink_tieba_uses_tieba_cta() -> None:
    out = rewriter._zhihu_de_link("贴吧正文,内容够长够实在。" * 3, None, "",
                                  "tieba")
    assert "资料站" not in out, "贴吧不该用知乎的'资料站'话术"


# ---------------------------------------------------------------- lint

def test_lint_flags_dangling_and_colon_end() -> None:
    probs = bq.lint("正文内容在这里,但是结尾挂了引导:\n地址如下:", require_cta=False)
    kinds = {p["kind"] for p in probs}
    assert "dangling_leadin" in kinds
    assert bq.worst(probs) == "bad"


def test_lint_flags_blank_run_and_zw() -> None:
    body = "第一段。\n\n\n\n第二段。" + "\u200b" * 40
    kinds = {p["kind"] for p in bq.lint(body)}
    assert "blank_run" in kinds
    assert "zw_high" in kinds


def test_lint_clean_body_is_clean() -> None:
    body = ("这是一段干净的正文,讲的是资料怎么用、什么时候扔。" * 3
            + "\n\n需要的去我主页简介的资料站自取。\n\n侵删。")
    assert bq.lint(body, require_cta=True, require_disclaimer=True) == []


def test_cta_hints_ignore_smalltalk() -> None:
    """`评论区唠唠` 是互动话术,不是获取指引。"""
    assert not bq.has_cta("你们还踩过啥坑,评论区唠唠。")
    assert bq.has_cta("需要的看我主页简介,资料站里都备好了。")


# ---------------------------------------------------------------- 零宽落地

def test_restyle_lands_under_threshold() -> None:
    """★ 核心回归:重洗之后必须低于阈值,否则等于没洗。"""
    legacy = "旧素材正文。" * 30 + "\u200b" * 90   # 模拟密度 0.3 的存量
    assert zw_ratio(legacy) > ZW_RATIO_MAX
    fixed = restyle(legacy)
    assert zw_ratio(fixed) <= ZW_RATIO_MAX, (
        f"洗后仍 {zw_ratio(fixed):.2%} > {ZW_RATIO_MAX:.0%},发布路径会每篇白洗")


def test_restyle_is_idempotent_enough() -> None:
    """同一份文本反复重洗,不能越洗越密。"""
    once = restyle("一段普通正文。" * 20)
    twice = restyle(once)
    assert zw_ratio(twice) <= ZW_RATIO_MAX
    assert abs(zw_ratio(twice) - zw_ratio(once)) < 0.01


def test_restyle_keeps_text_readable() -> None:
    raw = "考研资料怎么选,踩过坑的都懂。"
    fixed = restyle(raw)
    assert strip_zw(fixed) == raw, "重洗不许改字"


# ---------------------------------------------------------------- 队列不误清

def _link(db: Session, *, age_d: float, status: str = "pending",
          kind: str = "baidu") -> PanLink:
    """造一条队列行。`status=done` 的顺带把 checked_at 设成刚成功 ——
    `_pan_stalled` 看的就是"最近一次**成功**是什么时候"(按盘型分开看)。"""
    pan = PanLink(origin_url=f"https://pan.{kind}.com/s/{age_d:g}-{kind}",
                  kind=kind, status=status, tries=0,
                  created_at=datetime.now() - timedelta(days=age_d),
                  checked_at=(datetime.now() - timedelta(days=age_d)
                              if status in ("done", "reused") else None))
    db.add(pan)
    db.commit()
    return pan


def test_stale_queue_kept_when_pan_stalled(db: Session) -> None:
    """★ 盘一条都没搬成时,3 天的 pending 不该被判死。"""
    old = _link(db, age_d=4)          # 正常口径下要清,停摆时该留
    ok = _link(db, age_d=200, status="done")   # 最后一次成功 = 200 天前
    stat = pan_bridge.expire_stale_pending(db)
    assert stat.get("stalled"), stat
    db.refresh(old)
    assert old.status == "pending", "盘停摆还把队列烧了"
    assert ok.status == "done"


def test_stale_queue_expired_when_pan_healthy(db: Session) -> None:
    """盘正常(刚刚才搬成过),4 天的 pending 就该清。"""
    _link(db, age_d=0, status="done")
    old = _link(db, age_d=4)
    stat = pan_bridge.expire_stale_pending(db)
    assert not stat.get("stalled")
    db.refresh(old)
    assert old.status == "skipped"
    assert "超龄" in (old.dead_reason or "")


def test_hard_cap_still_applies_while_stalled(db: Session) -> None:
    """盘停摆也不能无限堆:超过硬上限的照样清。"""
    _link(db, age_d=200, status="done")
    ancient = _link(db, age_d=pan_bridge._QUEUE_HARD_AGE_D + 1)
    pan_bridge.expire_stale_pending(db)
    db.refresh(ancient)
    assert ancient.status == "skipped"
    assert "盘停摆" in (ancient.dead_reason or "")


def test_stall_is_per_kind_not_global(db: Session) -> None:
    """★ 一个盘停摆不许连坐另一个盘。

    实测场景就是这条:百度三号全被容量锁死、夸克一直正常。全局判据会把
    百度的 163 条队列一起判成"环境正常"⇒ 照样清掉 —— 那正是要修的 bug。
    """
    # 夸克刚刚搬成过(正常),百度最后一次成功在 200 天前(停摆)
    _link(db, age_d=0, status="done", kind="quark")
    _link(db, age_d=200, status="done", kind="baidu")
    bd = _link(db, age_d=4, kind="baidu")
    qk = _link(db, age_d=4, kind="quark")
    stat = pan_bridge.expire_stale_pending(db)
    db.refresh(bd)
    db.refresh(qk)
    assert bd.status == "pending", "百度停摆,它的队列被清了"
    assert qk.status == "skipped", "夸克正常,该清的没清"
    assert stat.get("stalled") == "baidu", stat


def test_inline_dangling_leadin_is_removed() -> None:
    """行内悬空引导(2026-11-20):`链接在这: 需要的拿走` —— 行尾判定抓不到。

    实测素材 #45 正文:`资料都整理好放网盘里了,链接在这: 需要的拿走,转存到
    自己盘里再慢慢挑…`。URL 早就被剥掉了,引子留在句中 —— 读者看到的是
    "你要给链接又没给"。这不是排版洁癖,是"这篇稿没写完"的观感。
    """
    out = bq.tidy_after_delink(
        "资料都整理好放网盘里了,链接在这: 需要的拿走,转存到自己盘里再慢慢挑。")
    assert "链接在这" not in out
    assert out.startswith("资料都整理好放网盘里了")
    assert "需要的拿走" in out


def test_inline_cleanup_keeps_real_information() -> None:
    """只清"引导词+冒号"这一种形态,提取码/步骤说明是正文,不许动。"""
    for s in ("提取码: 1314 自己拿", "操作步骤如下：", "资源在这: 都是考研向的",
              "记住三件事："):
        assert bq.tidy_after_delink(s) == s, f"误删了正常内容:{s!r}"


def test_inline_cleanup_only_on_touched_lines() -> None:
    """给了行号就只动那几行 —— 正文别处的"地址:"是内容,不是残渣。"""
    text = "第一节\n邮寄地址：北京市海淀区\n第三节"
    assert bq.tidy_after_delink(text, {2}) == text
