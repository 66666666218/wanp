"""抖音素材源测试（全离线：不碰 redian 库）。

抖音数据的三个特点决定了这个小模块必须被钉住：
  ① 标题脏到不可直接用 —— 谐音防屏蔽（`咐置…叩苓`）、#话题、乱码替换行、外站网址；
  ② 同一资源一天被多个号发（《高性价比人生指南》一天 5 条），不去重就会写 5 篇一样的稿；
  ③ 没有任何正文 —— 如果把素材卡当原文，模型会自己编视频内容。
"""
from __future__ import annotations

import pytest

from sources import douyin_source as dy


# ---------------------------------------------------------------- 标题清洗
def test_clean_strips_masked_words():
    """`咐置…叩苓` 是"复制…口令"的谐音防屏蔽写法，必须去掉。"""
    got = dy.clean_title("咐置取人生指南叩苓｜高性价比人生指南获取教程来啦", "高性价比人生指南pdf")
    assert "咐置" not in got and "叩苓" not in got
    assert "高性价比人生指南" in got


def test_clean_strips_hashtags():
    got = dy.clean_title("《高性价比人生指南》原文100页 #高性价比人生指南 #github #思维", "")
    assert "#" not in got
    assert "100页" in got


def test_clean_removes_external_urls():
    """🔴 稿子里只允许出现我们自己的网盘链接 —— 标题里混的外站网址必须删。

    实测样本: `《高性价比人生指南》原文100页。https://eternity4719.github.io/...`
    """
    got = dy.clean_title(
        "《高性价比人生指南》原文100页。https://eternity4719.github.io/howtolivebetter/（可直接阅读）",
        "高性价比人生指南PDF")
    assert "http" not in got
    assert "github" not in got
    assert "100页" in got


def test_clean_drops_filler_first_line():
    """抖音会把整句替换成乱码当第一行，真标题在第二行。

    实测: `亝七五及三并闭侬未娃无忛\\n《左道陈家村》1-68集全集...`
    """
    got = dy.clean_title("亝七五及三并闭侬未娃无忛\n《左道陈家村》1-68集全集内容可以看了！", "链接自取")
    assert got.startswith("《左道陈家村》"), f"填充行没去掉: {got!r}"
    assert "亝七五" not in got


def test_clean_falls_back_to_keyword():
    """整条标题是口令文本时，退回关键词。"""
    got = dy.clean_title("咐置", "隐藏天赋测试")
    assert got == "隐藏天赋测试"


def test_clean_returns_empty_for_pure_kouling():
    """关键词本身也是口令（无意义）→ 返回空串，让调用方跳过这条。"""
    assert dy.clean_title("咐置", "咐置") == ""
    assert dy.clean_title("", "夸克口令") == ""


def test_clean_strips_decor_separators():
    got = dy.clean_title("我最亲爱丨李宪这张脸里到底加了什么…／就是这股清冷劲！", "")
    assert "丨" not in got and "／" not in got


# ---------------------------------------------------------------- 候选转换
def _row(lid=1, title="《高性价比人生指南》原文100页", author="教ps的",
         kw="高性价比人生指南PDF", our="https://pan.quark.cn/s/abc123",
         url="https://v.douyin.com/xxx", shares=23137,
         found="2026-10-20 10:00:00", pub="", kind="share"):
    return (lid, title, author, kw, our, url, shares, found, pub, kind)


def test_row_to_candidate_basics():
    cd = dy._row_to_candidate(_row())
    assert cd is not None
    assert cd.origin == "douyin"
    assert cd.article_id == dy.ID_BASE + 1, "必须加号段偏移, 否则和 redian 的 article_id 撞"
    assert cd.repost == 23137, "转发数借 repost 字段带上去"
    assert cd.my_pan_urls == ["https://pan.quark.cn/s/abc123"]
    assert cd.pan_urls == [], "抖音线索没有原盘链"


def test_id_base_does_not_collide_with_redian():
    """redian article_id 是 1~2618，抖音 id 是 28~779 —— 不加偏移会串数据。"""
    assert dy.ID_BASE > 100000
    cd = dy._row_to_candidate(_row(lid=779))
    assert cd.article_id > 2618


def test_row_to_candidate_marks_no_source_text():
    """素材卡必须让模型看到"没有原文"这件事。"""
    cd = dy._row_to_candidate(_row())
    assert "没有文章原文" in cd.content
    assert "23137" in cd.content


def test_row_without_our_link_is_dropped():
    """没有我方盘链的素材不能出稿 —— 发出去是给别人引流。"""
    assert dy._row_to_candidate(_row(our="")) is None
    assert dy._row_to_candidate(_row(our="⚠️源分享已被封")) is None


def test_row_with_unusable_title_is_dropped():
    assert dy._row_to_candidate(_row(title="咐置", kw="咐置")) is None


# ---------------------------------------------------------------- 去重
def test_dedupe_same_resource_keeps_highest_shares():
    """同一资源一天被 5 个号发 → 只留转发最高那条，否则写 5 篇一样的稿。"""
    rows = [
        _row(lid=1, title="高性价比人生指南 A", our="https://pan.quark.cn/s/same", shares=23137),
        _row(lid=2, title="高性价比人生指南 B", our="https://pan.quark.cn/s/same", shares=13212),
        _row(lid=3, title="高性价比人生指南 C", our="https://pan.quark.cn/s/same", shares=3410),
    ]
    out = dy.dedupe(rows)
    assert len(out) == 1
    assert out[0].repost == 23137


def test_dedupe_same_title_different_link():
    """不同盘链但标题一模一样 = 同一个人转存了两次，也要去重。"""
    rows = [
        _row(lid=1, title="完全一样的标题内容", our="https://pan.quark.cn/s/aaa", shares=900),
        _row(lid=2, title="完全一样的标题内容", our="https://pan.quark.cn/s/bbb", shares=800),
    ]
    assert len(dy.dedupe(rows)) == 1


def test_dedupe_respects_limit_and_exclude():
    rows = [_row(lid=i, title=f"独立资源标题{i}号", our=f"https://pan.quark.cn/s/k{i}",
                 shares=1000 - i) for i in range(1, 6)]
    assert len(dy.dedupe(rows, limit=3)) == 3
    # 已出过稿的排除掉
    out = dy.dedupe(rows, exclude_ids={dy.ID_BASE + 1})
    assert all(c.article_id != dy.ID_BASE + 1 for c in out)
    assert len(out) == 4


def test_dedupe_orders_stable():
    """传入已按转发降序时，输出顺序必须保持降序。"""
    rows = [_row(lid=i, title=f"资源标题内容{i}", our=f"https://pan.quark.cn/s/z{i}",
                 shares=s) for i, s in ((1, 900), (2, 500), (3, 100))]
    out = dy.dedupe(rows)
    assert [c.repost for c in out] == [900, 500, 100]


# ---------------------------------------------------------------- 容错
def test_list_candidates_survives_broken_db(monkeypatch):
    """redian 库读不到时返回空表，而不是把调用方打挂。"""
    def boom(*a, **kw):
        raise RuntimeError("库挂了")
    monkeypatch.setattr(dy, "connect_redian", boom)
    assert dy.list_candidates() == []


def test_stats_survives_broken_db(monkeypatch):
    monkeypatch.setattr(dy, "connect_redian", lambda *a, **kw: (_ for _ in ()).throw(OSError("x")))
    st = dy.stats()
    assert st["ok"] is False and st["error"]
