# -*- coding: utf-8 -*-
"""盗版影视判据（`risk_rules.media_piracy_reason`）。

## 这组断言从哪来
2026-11-24 实测：夸克 #7 名下 153 条自有分享里 **55 条是盗版影视**
（院线新片/剧集，`1080p WEB-DL` 那种），11-04 一天建 17 条、11-18 一天 20 条；
随后账号被限「分享 + 转存」双功能（41031 读者打不开、41030 自己也转不了），
名下 3,400 条分享连带全废。

所以这些样本都是**库里真实存在的文件名/标题**，不是编的。
"""
from __future__ import annotations

import pytest

from app.services.risk_rules import media_piracy_reason as mpr


@pytest.mark.parametrize("text", [
    # 真实库里的分享文件名
    "dark.matter.s02e02.1080p中英字幕.mp4",
    "生化危机2：启示录.BD1080p.国英双语.中英双字.mp4",
    "Love.Between.Fairy.and.Devil.2022.E12.V2.WEB-DL.4k.H265.AAC-Xiaomi.mp4",
    "The.Tale.of.Rose.S01E19.2024.2160p.WEB-DL.H265.DDP2.0.mkv",
    # 真实库里的链标题（对方打码规避关键词，但片源特征还在）
    "苍兰诀（2022）WEB-DL.4K 高清  内封简繁英中文字幕 全36集",
    "Z_战丨丨丨狼丨22017丨内丨封丨简丨繁丨字丨幕_4K_REMUX",
    "J_均丨紫丨芜丨吉丨2025_全16集_1080P",
    "H_花_漾20121080PREMUX内封简中字幕",
    "生化危机 6部合集 国英双语",
])
def test_pirated_media_detected(text: str) -> None:
    assert mpr(text), f"应当判成盗版影视：{text}"


@pytest.mark.parametrize("text", [
    # ★ 网课也标 1080p —— 裸分辨率绝不能进判据（与「押题」同一条教训）
    "2027考研数学全程班 1080P 高清",
    "考研英语一真题解析 视频课 高清版",
    "法硕联考专业课讲义（含网课）",
    "肖四肖八背诵笔记 电子版",
    "四六级听力真题音频+讲义",
    "南航考研专业课真题 2020-2025",
    "",
])
def test_exam_material_not_flagged(text: str) -> None:
    assert mpr(text) == "", f"考研资料被误判成影视：{text}"


def test_exam_word_inside_movie_title_still_caught() -> None:
    """影视标题里出现「英语」不算豁免 —— 字幕写法就是「英语中字」。

    这是 `_EXAM_EXEMPT` 故意**不收** `英语/数学/政治` 的原因：
    收了就等于给「XX电影 英语中字 1080p」网开一面。
    """
    assert mpr("某部电影 英语中字 1080p WEB-DL.mkv")
