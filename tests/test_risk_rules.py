# -*- coding: utf-8 -*-
"""违规风险规则层测试(2026-11-23)。

## 这组测试在防什么
规则层最容易出两种错,而且都是**静默**的:
1. **漏**:该拦的没拦(考前答案、站外联系方式) → 发出去被删号;
2. **冤**:正常话术被拦(押题、正版班) → 好稿进不了池子,而且没人会
   去查"为什么池子空了"。

第 2 类尤其危险,因为它的表现是"系统一直在工作,只是产出变少了"。
所以下面每条 `block` 规则都有对应的**误杀保护用例**。
"""
from __future__ import annotations

import pytest

from app.services import risk_rules as R


def _ids(text: str) -> set[str]:
    return {h.rule for h in R.scan(text)}


# ---------------------------------------------------------------- block
@pytest.mark.parametrize("text", [
    "考前答案我已经整理好了,私我发你",
    "这个机构有内部渠道拿原题",
    "两天搞定,代考包过",
    "有人一起拼单买泄题版吗",
])
def test_block_exam_cheating(text: str) -> None:
    assert R.worst(R.scan(text)) == R.BLOCK, text


@pytest.mark.parametrize("text", [
    "资料都在这,加微信发你",
    "vx: kaoyan2027",
    "公众号回复「资料」自动发",
    "QQ群: 123456789",
    "扫码进群领资料",
    "有问题发我邮箱 abc@qq.com",
    "私信我发你整包",
])
def test_block_offsite_contact(text: str) -> None:
    assert R.worst(R.scan(text)) == R.BLOCK, text


def test_block_illegal_trade() -> None:
    assert R.worst(R.scan("顺便说一句,这边能代开发票")) == R.BLOCK


# ------------------------------------------------------- 误杀保护(最重要)
@pytest.mark.parametrize("text", [
    "后期押题卷才是重头戏,肖四肖八别省",
    "别指望押题保命,基础还是得自己过",
    "去年跟A老师觉得押题不准,今年换B老师",
    "所有「押题卷」「模拟卷」这个阶段别碰",
])
def test_pressing_questions_is_not_a_violation(text: str) -> None:
    """★ `押题` 在考研语境里是商品名,不是作弊。

    实测:59 条自有物料里 9 条命中"押题",9 条全是正常叙述。把它写进
    词表会一次杀掉 15% 的池子,而平台根本不会因这三个字删帖。
    """
    assert R.scan(text) == [], text


@pytest.mark.parametrize("text", [
    "我已经报了正版班,没必要再存这些",
    "C组为了发公众号,又拿2G的压了个500M的版本",
    "点开跳到某个公众号让你关注回复关键词,这种最烦",
    "要么是几年前的录屏,要么通篇在讲怎么拉人头",
])
def test_narrative_mention_is_not_a_violation(text: str) -> None:
    """叙述/吐槽里出现"公众号/正版/录屏"不算导流 —— 判据要落在动作上。"""
    assert R.worst(R.scan(text)) != R.BLOCK, text


# ---------------------------------------------------------------- rewrite
@pytest.mark.parametrize("text", [
    "资料均整理自网络公开渠道,仅供学习交流,请勿商用;如有侵权请联系删除。",
    "声明:内容来源网络收集整理,禁止商用,侵删。",
    "所有资源仅供个人学习使用,请支持正版;如涉侵权请联系我删除。",
    "资料源于网络,仅供学习参考,如有侵权秒删。",
])
def test_rewrite_piracy_selfreport(text: str) -> None:
    assert R.worst(R.scan(text)) == R.REWRITE, text
    assert "盗版自认声明" in R.summary(R.scan(text))


@pytest.mark.parametrize("text", [
    "跟着这个节奏走,包过",
    "全网最强的资料合集",
    "点赞领取完整版",
    "评论区扣1发你",
])
def test_rewrite_soft_violations(text: str) -> None:
    assert R.worst(R.scan(text)) == R.REWRITE, text


# ---------------------------------------------------------------- watch
@pytest.mark.parametrize("text", [
    "东西都放网盘里了,需要的自取",
    "夸克网盘自取,先转存再看",
    "再不开始就来不及了",
    "震惊!这个资料居然免费",
    "真的绝了！！！！",
])
def test_watch_only_records(text: str) -> None:
    hits = R.scan(text)
    assert R.worst(hits) == R.WATCH, text


def test_watch_does_not_block_import() -> None:
    """watch 级只记录 —— 自有物料 35/59 都有"放网盘里了",拦了就断粮。"""
    assert R.report("资料整理好放网盘里了")["ok"] is True
    assert R.report("资料整理好放网盘里了")["need_rewrite"] is False


# ---------------------------------------------------- strip_selfreport
def test_strip_removes_whole_sentence_only() -> None:
    body = ("这套资料我按四类理了一遍,词汇、真题、写作、长难句都有。\n\n"
            "需要的去主页简介自取。\n\n"
            "资料均整理自网络公开渠道,仅供学习交流,请勿商用;如有侵权请联系删除。")
    out, dropped = R.strip_selfreport(body)
    assert len(dropped) == 1, dropped
    assert "仅供学习" not in out and "侵权" not in out
    # ★ 不能把正常句子里的词按词抠掉,留下"资料均整理自 , 。"这种残句
    assert "按四类理了一遍" in out
    assert "去主页简介自取" in out
    assert out.count("\n\n") <= 2


def test_strip_is_idempotent() -> None:
    body = "正文一段话。\n\n仅供学习交流,如有侵权请联系删除。"
    once, _ = R.strip_selfreport(body)
    twice, dropped2 = R.strip_selfreport(once)
    assert once == twice
    assert dropped2 == []


def test_strip_leaves_normal_text_untouched() -> None:
    body = "这套真题我刷了两遍,2019 年那套最难。"
    out, dropped = R.strip_selfreport(body)
    assert out == body
    assert dropped == []


# ------------------------------------------------------------ 聚合/报告
def test_worst_picks_most_severe() -> None:
    hits = R.scan("放网盘里了,不过考前答案我也有")
    assert R.worst(hits) == R.BLOCK


def test_report_shape() -> None:
    r = R.report("加微信发你")
    assert r["level"] == R.BLOCK
    assert r["ok"] is False
    assert r["hits"] and r["hits"][0]["why"]
    assert r["summary"]


def test_empty_text_is_clean() -> None:
    assert R.scan("") == []
    assert R.report("   ")["level"] == ""
