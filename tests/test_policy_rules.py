"""服务端内容策略：红线/极限词/放行。"""
from __future__ import annotations

from server import policy_rules as p


def test_clean_allows():
    assert p.evaluate("一个网页小工具入口", "打开就能用，不需要安装。")[0] == "allow"


def test_doc_pages_denies():
    verdict, reasons = p.evaluate("高性价比人生指南PDF｜388页开源文档", "正文")
    assert verdict == "deny"
    assert any("页数" in r for r in reasons)


def test_film_episode_denies():
    assert p.evaluate("某剧 1-24集 全集", "正文")[0] == "deny"


def test_ad_word_holds():
    verdict, reasons = p.evaluate("史上最强网页小工具", "正文")
    assert verdict == "hold"
    assert any("极限词" in r for r in reasons)


def test_induce_denies():
    assert p.evaluate("转发到3个群领取资源", "正文")[0] == "deny"
