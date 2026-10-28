"""AI 味检测 —— 规则写进 prompt 了, 但模型不一定遵守, 所以出稿后要回头查

命中项分两级:
  - hard: 一眼 AI/营销腔的词(如"赋能""值得一提的是""赶紧试试吧"), 出现就该改
  - soft: 结构性痕迹(如开头宏大铺垫、每句等长), 命中多才提示

参考: humanizer-zh 的 31 检查点(A-F 六类) + qu-ai-wei 的中文 AI 味清单。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

HARD_PATTERNS: list[tuple[str, str]] = [
    (r"随着[^，。]{0,12}(的)?(发展|进步|普及|变化)", "宏大铺垫: 随着…的发展"),
    (r"在[^，。]{0,16}(背景|时代|大环境)(下|中)", "宏大铺垫: 在…背景下"),
    (r"在当今(社会|时代)|众所周知|不难发现", "套话开场"),
    (r"值得一提(的是)?|不可否认|毋庸置疑|显而易见", "强调词套话"),
    (r"赋能|助力|打造闭环|极大地(提升|改善)|具有(深远|重要)的意义", "空泛拔高"),
    (r"这(说明|标志)着|为我们(打开|提供)了|开启了?新(思路|篇章|征程)", "句尾升华"),
    (r"赶紧(试试|行动|收藏)(吧)?|不容错过|还在等什么|一键get", "营销腔"),
    (r"不仅[^，。]{1,12}，?更(是)?[^，。]{1,12}", "机械对称: 不仅…更…"),
    (r"不是[^，。]{1,12}，?而是[^，。]{1,12}", "机械对称: 不是…而是…"),
    (r"首先[，、]?[^。]{0,20}其次", "机械三段式: 首先/其次"),
]

SOFT_PATTERNS: list[tuple[str, str]] = [
    (r"^[，。]?综上(所述)?", "总结腔开头"),
    (r"（[^）]{0,10}?以下简称[^）]{0,10}?）", "公文残留"),
    (r"需要注意的是|值得注意的是", "提示词套话"),
]


@dataclass
class Flavor:
    score: int = 100                     # 100 = 无 AI 味
    level: str = "clean"                 # clean / mild / heavy
    hits: list[tuple[str, str]] = field(default_factory=list)   # (类型, 命中文本)
    hard_count: int = 0


@dataclass
class Span:
    """一处 AI 味命中所在的**整句**, 供定点重写使用。"""
    name: str        # 命中的套路名
    snippet: str     # 命中的片段
    sentence: str    # 所在整句(替换的最小单位)


def check(text: str) -> Flavor:
    hits: list[tuple[str, str]] = []
    hard = 0
    for pat, name in HARD_PATTERNS:
        for m in re.finditer(pat, text):
            hits.append((name, m.group(0)[:24]))
            hard += 1
    soft = 0
    for pat, name in SOFT_PATTERNS:
        for m in re.finditer(pat, text):
            hits.append((name, m.group(0)[:24]))
            soft += 1

    # 句长过于均匀也是痕迹: 用变异系数粗判
    sents = [s for s in re.split(r"[。！？\n]", text) if len(s) >= 6]
    uniform = False
    if len(sents) >= 6:
        lens = [len(s) for s in sents]
        mean = sum(lens) / len(lens)
        var = sum((x - mean) ** 2 for x in lens) / len(lens)
        cv = (var ** 0.5) / mean if mean else 0
        if cv < 0.25:
            uniform = True
            hits.append(("句长过于均匀", f"变异系数 {cv:.2f}"))

    score = 100 - hard * 12 - soft * 5 - (15 if uniform else 0)
    score = max(0, min(100, score))
    level = "clean" if score >= 85 and hard == 0 else ("mild" if score >= 60 else "heavy")
    return Flavor(score=score, level=level, hits=hits[:8], hard_count=hard)


_SENT_END = re.compile(r"[。！？!?…\n]")


def _sentences(text: str) -> list[tuple[int, int, str]]:
    """切句并保留原文偏移(用于把命中映射回整句)。"""
    out: list[tuple[int, int, str]] = []
    start = 0
    for m in _SENT_END.finditer(text):
        end = m.end()
        s = text[start:end].strip()
        if s:
            out.append((start, end, s))
        start = end
    tail = text[start:].strip()
    if tail:
        out.append((start, len(text), tail))
    return out


def locate(text: str, limit: int = 8) -> list[Span]:
    """定位 AI 味命中所在的整句。

    整篇重写既费 token 又会把已经写好的段落写坏; 更有效的是只改那几句。
    返回按出现顺序去重后的句子列表(最多 limit 条)。
    """
    text = text or ""
    spans = _sentences(text)

    def owner(idx: int) -> str:
        for a, b, s in spans:
            if a <= idx < b:
                return s
        return ""

    out: list[Span] = []
    seen: set[str] = set()
    for pat, name in HARD_PATTERNS + SOFT_PATTERNS:
        for m in re.finditer(pat, text):
            s = owner(m.start())
            if len(s) < 6 or s in seen:
                continue
            seen.add(s)
            out.append(Span(name=name, snippet=m.group(0)[:24], sentence=s))
            if len(out) >= limit:
                return out
    return out


LEVEL_TEXT = {"clean": "自然", "mild": "略带痕迹", "heavy": "AI味重"}


def report(f: Flavor) -> str:
    if f.level == "clean":
        return "文风 100 分 [自然]"
    detail = "、".join(dict.fromkeys(h[0] for h in f.hits))[:60]
    return f"文风 {f.score} 分 [{LEVEL_TEXT[f.level]}] 命中: {detail}"
