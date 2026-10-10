"""链接承载方式识别 —— 本项目最关键的分析能力。

实测结论（120 条样本，仅 9% 含明文 URL）：腾讯频道里的网盘资源**几乎不以明文链接出现**，
运营者用三种手法承载：

    1. 网盘口令     /~4e553bMP5e~:/              标准口令格式
    2. 内联超链接   [夸克网盘分享](<夸克网盘分享>)  超链接（href 常被简化输出丢弃）
    3. 汉字替换混淆 "夸↓  祄二已词枫并闭木提及无汢"  刻意字符替换，需累积映射表反解

外加谐音规避（"跨壳"/"跨壳"= 夸克）。

本模块只负责**识别与打标**，不做反解（反解见 5.3 后续的映射表分析）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from qqdrive.analyzer.pan import (
    INLINE_LINK_RE,
    find_pan_urls,
    find_password,
    find_tokens,
)

#: 承载方式
KIND_PLAIN_URL = "plain_url"      # 明文 URL
KIND_TOKEN = "token"              # 网盘口令
KIND_INLINE = "inline"            # 内联超链接
KIND_OBFUSCATED = "obfuscated"    # 汉字替换混淆
KIND_MENTION_ONLY = "mention_only"  # 只有"XX网盘分享"之类文字，无可用线索
KIND_NONE = "none"

#: 谐音/错别字规避词（规避关键词检测）
EVASION_WORDS = (
    "跨壳", "夸壳", "跨克", "夸克网盘", "百度云", "百渡", "阿里云盘", "夸↓", "跨↓",
)

_OBFUSCATED_RE = re.compile(r"[夸跨][↓壳克]\s*[：:]?\s*([一-鿿]{6,20})")
_MENTION_RE = re.compile(r"[夸跨百阿][\w]{0,3}(网盘|云盘)")


@dataclass(frozen=True, slots=True)
class Carrier:
    """一条帖子承载资源的方式。"""

    kind: str
    raw: str                      # 命中的原始片段
    pan_type: str = "unknown"     # 推断的网盘类型
    value: str | None = None      # 明文 URL / 口令本体
    password: str | None = None   # 提取码
    note: str = ""                # 补充说明（如"疑似替换密码，未反解"）


@dataclass(slots=True)
class CarrierReport:
    """一条帖子的承载方式汇总。"""

    carriers: list[Carrier] = field(default_factory=list)
    evasion_words: list[str] = field(default_factory=list)

    @property
    def primary(self) -> str:
        """主承载方式（用于统计）：按可用性取最高优先级。"""
        order = [KIND_PLAIN_URL, KIND_TOKEN, KIND_INLINE, KIND_OBFUSCATED,
                 KIND_MENTION_ONLY, KIND_NONE]
        kinds = {c.kind for c in self.carriers} or {KIND_NONE}
        for k in order:
            if k in kinds:
                return k
        return KIND_NONE

    @property
    def has_actionable(self) -> bool:
        """是否拿到了可直接使用的线索（明文链接或口令）。"""
        return any(c.kind in (KIND_PLAIN_URL, KIND_TOKEN) for c in self.carriers)


def parse_carriers(text: str) -> CarrierReport:
    """识别一段文本里的全部链接承载方式。

    Args:
        text: 帖子标题或正文（建议拼接标题+正文一起送进来）。

    Returns:
        CarrierReport: 承载方式汇总。
    """
    report = CarrierReport()
    if not text:
        return report

    password = find_password(text)

    # 1) 明文网盘链接
    for hit in find_pan_urls(text):
        report.carriers.append(
            Carrier(pan_type=hit.pan_type, kind=KIND_PLAIN_URL,
                    raw=hit.value, value=hit.value, password=password)
        )

    # 2) 网盘口令
    for hit in find_tokens(text):
        report.carriers.append(
            Carrier(pan_type="unknown_token", kind=KIND_TOKEN,
                    raw=hit.value, value=hit.value, password=password,
                    note="口令归属网盘类型需按频道画像推断")
        )

    # 3) 内联超链接
    for m in INLINE_LINK_RE.finditer(text):
        display, url = m.group("text"), m.group("url")
        # `<显示文字>` 这种占位形态说明 href 已被简化输出丢弃
        href_lost = url.strip("<>") == display
        report.carriers.append(
            Carrier(pan_type="unknown", kind=KIND_INLINE, raw=m.group(0),
                    value=None if href_lost else url,
                    note="href 已被简化输出丢弃，需走纯协议取原始 urlContent.url"
                    if href_lost else "")
        )

    # 4) 汉字替换混淆
    for m in _OBFUSCATED_RE.finditer(text):
        report.carriers.append(
            Carrier(pan_type="unknown", kind=KIND_OBFUSCATED, raw=m.group(0),
                    note="疑似替换密码，未反解")
        )

    # 5) 谐音规避词
    report.evasion_words = [w for w in EVASION_WORDS if w in text]

    # 6) 兜底：只有"XX网盘分享"文字
    if not report.carriers and _MENTION_RE.search(text):
        report.carriers.append(
            Carrier(pan_type="unknown", kind=KIND_MENTION_ONLY,
                    raw=_MENTION_RE.search(text).group(0),
                    note="只有文字提及，无可解析线索")
        )

    if not report.carriers:
        report.carriers.append(Carrier(kind=KIND_NONE, raw=""))

    return report


def summarize(reports: list[CarrierReport]) -> dict[str, object]:
    """对一批帖子做承载方式统计（供分析报告使用）。"""
    from collections import Counter

    kinds: Counter[str] = Counter()
    pan_types: Counter[str] = Counter()
    evasions: Counter[str] = Counter()
    actionable = 0

    for r in reports:
        kinds[r.primary] += 1
        if r.has_actionable:
            actionable += 1
        for c in r.carriers:
            if c.kind != KIND_NONE:
                pan_types[c.pan_type] += 1
        for w in r.evasion_words:
            evasions[w] += 1

    total = len(reports) or 1
    return {
        "total": len(reports),
        "kind_dist": {k: round(v / total, 4) for k, v in kinds.most_common()},
        "pan_type_dist": dict(pan_types.most_common()),
        "evasion_words": dict(evasions.most_common()),
        "actionable_ratio": round(actionable / total, 4),
    }
