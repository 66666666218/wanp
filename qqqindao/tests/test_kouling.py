# -*- coding: utf-8 -*-
"""夸克口令识别测试。

样本取自：
  * 本项目的真实频道采集（`/~4e553bMP5e~:/`、`祄并另森二并闭里枫及次汢` 等）
  * redian 项目逆向文档中的 ground truth（`伏脂乞台盆蛙盛洞座`、`咐置铸剑上供叩苓`）
"""

from __future__ import annotations

import pytest

from qqdrive.analyzer.kouling import (
    KIND_CANDIDATE,
    KIND_NOT_KOUling,
    KIND_RESOLVED,
    classify,
    extract_resource_name,
    KEY_NUMBER_HEX,
    KoulingResult,
    QuarkSignClient,
    KoulingError,
    find_candidates,
    looks_like_evasion,
)


# --- ASCII 形态 ---

def test_ascii_candidate_real_samples():
    text = "跨壳：亝词一另三并闭木无卡低忛  /~117e3bMxGm~:/"
    cands = [c for c in find_candidates(text) if c.form == "ascii"]
    assert len(cands) == 1
    c = cands[0]
    assert c.clipboard == "/~117e3bMxGm~:/"
    assert c.identifier == "~"
    assert c.share_secret == "117e3bMxGm"
    assert c.needs_verification is False


def test_ascii_all_collected_tokens():
    text = " /~4e553bMP5e~:/ /~c3a03bMO8c~:/ /~a0f83bMB8t~:/ "
    secrets = [c.share_secret for c in find_candidates(text) if c.form == "ascii"]
    assert secrets == ["4e553bMP5e", "c3a03bMO8c", "a0f83bMB8t"]


def test_ascii_too_short_ignored():
    assert [c for c in find_candidates("/~ab~/") if c.form == "ascii"] == []


# --- 中文形态 ---

def test_cjk_real_token_from_redian():
    """redian ground truth：伏脂乞台盆蛙盛洞座 是真口令（8 个随机汉字）。"""
    cands = [c for c in find_candidates("伏脂乞台盆蛙盛洞座") if c.form == "cjk"]
    assert len(cands) == 1
    c = cands[0]
    assert c.clipboard == "伏脂乞台盆蛙盛洞座"
    assert c.identifier == "伏脂乞台盆蛙盛洞"     # 整串去末字
    assert c.share_secret == ""
    assert c.needs_verification is True          # 中文形态必须验证


def test_cjk_our_collected_sample():
    """本项目采集到的 12 字串（夸↓ 后面那串）。"""
    cands = [c for c in find_candidates("喜剧之王（2026）\n夸↓\n祄并另森二并闭里枫及次汢")
             if c.form == "cjk"]
    assert len(cands) == 1
    assert cands[0].clipboard == "祄并另森二并闭里枫及次汢"


def test_cjk_requires_min_length():
    """过短的汉字串（如资源名）不应被当成口令候选。"""
    assert [c for c in find_candidates("仙剑奇侠传") if c.form == "cjk"] == []


# --- 规避写法 ---

@pytest.mark.parametrize("text", [
    "咐置铸剑上供叩苓",          # redian 记录的规避写法
    "复制这段口令打开夸克",
    "口令：xxx",
])
def test_looks_like_evasion_true(text):
    assert looks_like_evasion(text) is True


@pytest.mark.parametrize("text", [
    "伏脂乞台盆蛙盛洞座",
    "/~4e553bMP5e~:/",
    "夸克网盘分享",
])
def test_looks_like_evasion_false(text):
    assert looks_like_evasion(text) is False


# --- 签名客户端 ---

def test_sign_client_requires_token():
    with pytest.raises(KoulingError, match="令牌"):
        QuarkSignClient(token="").sign("x")


def test_sign_client_unreachable_raises():
    """连不上签名服务必须抛错，不能静默返回空签名。"""
    c = QuarkSignClient(host="127.0.0.1", port=1, token="t", timeout=1.0)
    with pytest.raises(KoulingError, match="连不上签名服务"):
        c.sign("QUARKtest")


def test_key_number_hex_is_2ee1():
    """密钥号 12001 → 0x2ee1（redian 实测）。"""
    assert int(KEY_NUMBER_HEX, 16) == 12001


# --- 三态判定（识别 ≠ 解析）---

def test_classify_ascii_is_resolved():
    assert classify("/~4e553bMP5e~:/") == KIND_RESOLVED


def test_classify_real_cjk_token_is_candidate():
    """redian ground truth 的真口令。"""
    assert classify("伏脂乞台盆蛙盛洞座") == KIND_CANDIDATE


def test_classify_plain_title_is_not_kouling():
    """普通标题不该被当成口令 —— 收紧前这类噪声占绝大多数。"""
    assert classify("《仙剑奇侠传1-3》｜ 仙侠传奇") == KIND_NOT_KOUling
    assert classify("斗破苍穹214 绝世战魂210") == KIND_NOT_KOUling
    assert classify("🔥死有对证 4K 全25集 已完结 国粤双语") == KIND_NOT_KOUling


def test_classify_our_collected_sample_is_candidate():
    """本项目采集到的「夸↓ + 12 字」形态。"""
    assert classify("喜剧之王（2026）\n夸↓\n祄并另森二并闭里枫及次汢") == KIND_CANDIDATE


def test_classify_too_long_string_is_not_kouling():
    """超出口令长度区间的长串按资源名处理。"""
    assert classify("现在就出发4更新第一期【4K高码】国语中字") == KIND_NOT_KOUling


# --- 资源名兜底（redian 实测：解不出口令也能干活）---

def test_extract_resource_name_from_book_title():
    assert extract_resource_name("《渴望》｜ 女性命运写照 夸克网盘分享") == "渴望"


def test_extract_resource_name_from_bracket():
    assert extract_resource_name("【国漫】凡人修仙传4K-至195|228 链接：夸克网盘分享") == "国漫"


def test_extract_resource_name_none_for_empty():
    assert extract_resource_name("") is None


def test_extract_resource_name_from_lead_form():
    name = extract_resource_name("喜剧之王（2026）\n夸↓\n祄并另森二并闭里枫及次汢")
    assert name is not None and len(name) >= 2


# --- 结果三态（2026-10-11 实测补充）---

def test_result_defaults():
    r = KoulingResult(ok=True, pwd_id="abc")
    assert r.env_error is False
    assert r.expired is False


def test_expired_is_distinct_from_env_error():
    """`success=True` 但无分享码 = 口令过期；与"签名服务没起"是两回事。"""
    expired = KoulingResult(ok=False, expired=True, reason="服务端未给出分享码: success=True")
    env = KoulingResult(ok=False, env_error=True, reason="签名服务不可用")
    assert expired.expired and not expired.env_error
    assert env.env_error and not env.expired


def test_classify_covers_all_real_shapes():
    """实测中出现的全部形态都要能被分类。"""
    assert classify("/~4e553bMP5e~:/") == KIND_RESOLVED
    assert classify("喜剧之王（2026） 夸↓ 祄并另森二并闭里枫及次汢") == KIND_CANDIDATE
    assert classify("咐置外套的价格叩苓") == KIND_CANDIDATE
    assert classify("《仙剑奇侠传1-3》｜ 仙侠传奇") == KIND_NOT_KOUling
