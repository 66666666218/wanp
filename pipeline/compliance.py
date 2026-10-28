"""合规检测 —— 公众号发文前扫一遍, 避免因用词被处罚

主要盯两类:
1. **广告法极限词**: 《广告法》第九条禁用"国家级/最高级/最佳"等绝对化用语,
   违规可被罚款。资源分享类文章里"史上最强""第一""100%有效"这类很常见, 必须拦。
2. **诱导分享/关注**: "转发到3个群""关注后回复""点击领取"——微信明令打击,
   轻则删文重则封号。洗稿 prompt 里已要求删除, 但模型不一定遵守, 得复核。

只做提示, 不自动改写 —— 极限词换成什么取决于上下文, 交给人判断更稳。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# 广告法极限词(命中即高风险)
AD_WORDS = [
    "国家级", "世界级", "全球第一", "全国第一", "最先进", "最高级", "最高端",
    "最佳", "最好", "最强", "最优", "最便宜", "最低价", "最流行", "最受欢迎",
    "第一品牌", "销量第一", "排名第一", "顶级", "极致", "绝对", "百分百",
    # ★ 实测漏检: 词表里只有连写的 "100%有效", 所以 "这套方案 100% 有效" 判了 clean。
    #   广告法禁的是绝对化承诺, 不区分中间有没有空格; "永久免费/终身免费"同理。
    "100%", "百分百有效", "永久免费", "永久有效", "终身免费", "终身有效",
    "100%有效", "永不", "彻底根治", "唯一", "独家首发", "史上最强", "史无前例",
    "无与伦比", "前所未有", "perfect", "NO.1",
]

# 诱导行为(微信打击重点)
INDUCE_PATTERNS = [
    (r"转发到\s*\d+\s*个群", "诱导转发"),
    (r"分享给\s*\d+\s*(个|位)(好友|人)", "诱导分享"),
    (r"关注(后|即可)?(回复|领取|获取)", "诱导关注"),
    (r"(点赞|在看)\s*(满|超过)\s*\d+", "诱导点赞"),
    (r"回复\s*[「\"']?[\w\u4e00-\u9fa5]{1,8}[」\"']?\s*(领取|获取|下载)", "诱导回复"),
    (r"点击(阅读原文|领取|下方)", "外部引导"),
    (r"加(微信|VX|vx|QQ)\s*[:：]?\s*\w+", "导流到私域"),
]

# 医疗/金融等特殊行业夸大用语(资源类文章基本不该出现)
RISKY_PATTERNS = [
    (r"(治疗|治愈|根治|药到病除|包治)", "医疗夸大"),
    (r"(稳赚|保本|零风险|包赚|日入过万|月入十万)", "收益承诺"),
]


# ---------------- 误报抑制 ----------------
# 广告法禁的是"绝对化宣传用语"(本品最好/全国第一), 不是字面上的词。
# 实测误报: "签前最好查一下"里的"最好"是建议语气, 完全合规;
# 误报会让每篇稿都挂"极限词", 逼着系统做无谓改写, 反而把句子改坏。
# 每项为 (敏感词, 其后紧跟的安全后缀, 其前不能出现的前缀) —— 匹配"词+后缀"才判定为误报。
# 广告法禁的是"绝对化宣传用语", 医疗红线禁的是"疗效宣称"; 两者都不是字面匹配。
SAFE_CONTEXT: list[tuple[str, str, str | None]] = [
    # 建议语气: 最好先/最好查/最好别/最好提前…
    # 注: "最好的X""最好用的X"是宣传用语(违规), 上面这些是"最好+动作"的建议语气(合规)
    ("最好", r"(先|再|查|问|确认|核实|提前|别|不要|还是|记得|尽量|能|把|多|自己|手动|"
             r"去|看|留|等|做|用[^，。]{0,4}之前|在[^，。]{0,8}前|在[^，。]{0,10}(下|环境|情况|时候))",
     None),
    # 序数而非排名: 第一步/第一次/第一天/第一批
    ("第一", r"(次|步|天|轮|批|年|学期|个?星期|周|口|手|现场|印象|反应|时间)", None),
    # 否定式强调, 非宣传: 绝对不/绝对没有
    ("绝对", r"(不|没|无法|不能)", None),
    ("唯一", r"((的)?(办法|途径|来源|出路|选择)?是)", None),
    # ★ "治愈系/治愈感/很治愈"是内容风格标签(壁纸、音乐、动漫里到处都是), 不是疗效宣称。
    #   实测一篇动态壁纸稿因此被判"医疗夸大"红线而被拦下自动投放。
    #   但"可以治愈/能治愈/彻底治愈"仍是疗效宣称 —— 用前缀守卫挡住。
    ("治愈", r"(系|感|风|色|向|画|图|动漫|风格|氛围|音|歌|笑|故事|美食|值|力"
            r"|$|[，。！？、；…）\n\]】〕」》])",
     r"(可以|可|能够|能|无法|难以|彻底|根治)$"),
]


def _safe_positions(text: str) -> set[int]:
    """返回"上下文安全"的命中起点(这些不该算违规)。"""
    safe: set[int] = set()
    text = text or ""
    for word, suf, bad_prefix in SAFE_CONTEXT:
        for m in re.compile(re.escape(word) + suf).finditer(text):
            if bad_prefix and re.search(bad_prefix, text[:m.start()]):
                continue
            safe.add(m.start())
    return safe


@dataclass
class Compliance:
    level: str = "clean"                 # clean / warn / block
    ad_hits: list[str] = field(default_factory=list)
    induce_hits: list[tuple[str, str]] = field(default_factory=list)
    risky_hits: list[tuple[str, str]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.level == "clean"


def check(text: str) -> Compliance:
    c = Compliance()

    safe = _safe_positions(text)
    for w in AD_WORDS:
        for m in re.finditer(re.escape(w), text):
            if m.start() in safe:
                continue
            if w not in c.ad_hits:
                c.ad_hits.append(w)
            break

    for pat, name in INDUCE_PATTERNS:
        for m in re.finditer(pat, text):
            c.induce_hits.append((name, m.group(0)[:20]))

    for pat, name in RISKY_PATTERNS:
        for m in re.finditer(pat, text):
            if m.start() in safe:      # "治愈系壁纸"这类是风格词, 不是疗效宣称
                continue
            c.risky_hits.append((name, m.group(0)[:20]))

    if c.induce_hits or c.risky_hits:
        c.level = "block"            # 诱导/夸大是平台硬红线
    elif c.ad_hits:
        c.level = "warn"             # 极限词改掉即可
    return c


def locate(text: str, limit: int = 8):
    """定位违规词所在的整句, 供定点改写复用(与 aiflavor.locate 同结构)。

    极限词换什么取决于上下文, 所以不搞字符串硬替换——把整句交给模型改,
    再由 _apply_polish 校验链接没丢才落地。
    """
    from pipeline.aiflavor import Span, _sentences

    text = text or ""
    spans = _sentences(text)

    def owner(idx: int) -> str:
        for a, b, s in spans:
            if a <= idx < b:
                return s
        return ""

    out: list[Span] = []
    seen: set[str] = set()

    def add(name: str, snippet: str, idx: int):
        s = owner(idx)
        if len(s) < 6 or s in seen:
            return
        seen.add(s)
        out.append(Span(name=name, snippet=snippet[:24], sentence=s))

    safe = _safe_positions(text)
    for w in AD_WORDS:
        for m in re.finditer(re.escape(w), text):
            if m.start() in safe:
                continue
            add(f"广告法极限词「{w}」", w, m.start())
    for pat, name in INDUCE_PATTERNS + RISKY_PATTERNS:
        for m in re.finditer(pat, text):
            if m.start() in safe:
                continue
            add(f"{name}(平台红线)", m.group(0), m.start())
    return out[:limit]


LEVEL_TEXT = {"clean": "通过", "warn": "有极限词", "block": "红线风险"}


def report(c: Compliance) -> str:
    if c.ok:
        return "合规 通过"
    parts = []
    if c.ad_hits:
        parts.append("极限词: " + "、".join(c.ad_hits[:6]))
    if c.induce_hits:
        parts.append("诱导: " + "、".join(dict.fromkeys(n for n, _ in c.induce_hits)))
    if c.risky_hits:
        parts.append("夸大: " + "、".join(dict.fromkeys(n for n, _ in c.risky_hits)))
    return f"合规 {LEVEL_TEXT[c.level]} | " + " | ".join(parts)
