# -*- coding: utf-8 -*-
"""promo.py 引流判据测试。

重点守护两条 redian 实测踩出来的边界：
    * 真资源尾部挂「公众号xx分享」「先保存才能看」这类标注时**不能**被判成引流；
    * 真引流文件整名即广告，剥括号后照样命中。
"""

from __future__ import annotations

from qqdrive.services.promo import (
    classify,
    find_promo_items,
    is_promo_name,
    is_weak_promo,
    strip_brackets,
)


def test_strip_brackets():
    assert strip_brackets("课时19485_ppt【公众号dc008免费分享】.pptx") == "课时19485_ppt.pptx"
    assert strip_brackets("黄一鸣曝王S聪聊天记录【先保存才能看】.rar") == "黄一鸣曝王S聪聊天记录.rar"
    assert strip_brackets("普通资源.mp4") == "普通资源.mp4"


def test_real_resource_with_ad_suffix_is_safe():
    # 真课件尾部挂来源标注 —— 剥括号后不含强模式，安全
    assert not is_promo_name("课时19485_ppt【公众号dc008免费分享】.pptx")
    # 真资源 + 广告后缀 —— 安全
    assert not is_promo_name("黄一鸣曝王S聪聊天记录【先保存才能看】.rar")


def test_actual_promo_hits_strong():
    assert is_promo_name("先保存在网盘里.txt")
    assert is_promo_name("加群领后续资源.docx")
    assert is_promo_name("收藏不迷路.jpg")
    # 整名即广告，剥括号一字不少，照样命中
    assert is_promo_name("【必看】加群获取更多资源.txt")


def test_protected_name_never_promo():
    # 我们的简介即便含某些词也不该被判删
    assert not is_promo_name("简介.doc", protected={"简介.doc"})
    # 改名后的简介也能被保护（调用方传现取名单）
    assert not is_promo_name("热点监控第一时间获取.doc", protected={"热点监控第一时间获取.doc"})


def test_weak_promo_only_reports():
    assert is_weak_promo("使用帮助.txt")
    assert not is_promo_name("使用帮助.txt")   # 弱模式不进强模式判据


def test_classify_three_states():
    assert classify("加群领后续.docx") == "strong"
    assert classify("使用帮助.txt") == "weak"
    assert classify("兰香如故第3集.mp4") == "none"


def test_find_promo_items_splits_strong_and_weak():
    items = [
        {"fid": "1", "file_name": "兰香如故第3集.mp4", "dir": False},
        {"fid": "2", "file_name": "加群领后续资源.txt", "dir": False},
        {"fid": "3", "file_name": "使用帮助.txt", "dir": False},
        {"fid": "4", "file_name": "简介.doc", "dir": False},   # 兜底保护
        {"fid": "5", "file_name": "子目录", "dir": True},       # 目录默认跳过
    ]
    out = find_promo_items(items)
    strong_names = {i["file_name"] for i in out["strong"]}
    weak_names = {i["file_name"] for i in out["weak"]}
    assert strong_names == {"加群领后续资源.txt"}
    assert weak_names == {"使用帮助.txt"}
    # 简介.doc 被兜底保护，目录默认不参与
    assert "简介.doc" not in strong_names
    assert all(not i["dir"] for i in out["strong"] + out["weak"])
