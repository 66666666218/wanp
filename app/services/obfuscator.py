# -*- coding: utf-8 -*-
"""★ 语义级内容混淆。

对抗的是两类检测:
1. **哈希指纹** —— 平台对正文做哈希,同一段文本从不同号发出直接命中
2. **语义指纹** —— 提取句向量比对,单纯换同义词逃不掉

## 四种手段
1. 零宽字符注入:文本肉眼不变,哈希全变
2. 语序打乱:段落内相邻句子交换(跳过带连接词的,否则读不通)
3. 间距人性化:中英文之间补空格 / 偶尔多一个空格,像手打
4. 边界表情:按 `density` 概率在首尾插入 emoji(生产走 `obfuscate_density`
   配置,默认 0.3;直接调 `add_edge_emoji` 时的函数默认 0.5 只是便利值)

## ⚠️ 两条纪律
- **密度可调,默认别开太高**。0.5 以上正文可能真的变难读,影响转化。
- **注入类操作自动跳过 URL 区间** —— 零宽字符/空格落进链接里,读者复制到的
  就是死链(转存换链的闭环断在最后一步)。以前这条纪律写成"链接由调用方单独
  保护",但唯一调用方 `make_material` 对含链正文直接混淆,概率性把链打断 ——
  现在由注入器自己认 URL,不依赖调用方记得保护。
"""
from __future__ import annotations

import random
import re

#: 零宽字符池(都是不可见字符)
_ZW = ("\u200b", "\u200c", "\u200d", "\ufeff")

#: 带这些连接词的句子**不参与**语序打乱(打乱会读不通)
_CONJ = ("因为", "所以", "但是", "然而", "因此", "另外", "而且", "不过",
         "首先", "其次", "最后", "总之", "如果", "虽然", "即使", "于是")

#: 轻量表情池(不用夸张的,那会像营销号)
_EMOJI = ("📌", "✨", "🙌", "📎", "💡", "🎯", "📚", "🔗")

_SENT_SPLIT = re.compile(r"(?<=[。！？!?\n])")
_CJK = re.compile(r"([\u4e00-\u9fff])")

#: ★ URL 跨度保护:混淆注入(零宽/空格)必须跳过这些区间。字符集取 RFC 3986
#:   的 reserved+unreserved(不含空白与中文),遇到中文/空白自然截断 ——
#:   "链接:https://x.cn/s/abc提取码:a1b2" 这种无空格紧贴中文的也能正确切开。
_URL_SPAN = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+")


def _url_spans(text: str) -> list[tuple[int, int]]:
    return [m.span() for m in _URL_SPAN.finditer(text)]


def _in_spans(i: int, spans: list[tuple[int, int]]) -> bool:
    return any(s <= i < e for s, e in spans)


def inject_zw(text: str, density: float = 0.03) -> str:
    """零宽字符注入。`density` = **目标占比**(注入个数 / 正文字符数)。

    ★ URL 区间不注入 —— 零宽字符落在链接里,读者复制到的就是死链。

    ★ 2026-11-20 从"逐字符掷骰子"改成"按比例精确定量"。老实现每个字符
      独立按 `density` 掷一次,两个后果:
      1. **产出与参数差一整倍**(占比 ≈ d/(1+d)),调用方拿 d 当阈值必然对不上;
      2. **短文本方差极大** —— 20 字里落 1 个就是 4.8%,稳定超阈值。
      改成 `n = int(len * density)` 个位置随机选:产出占比 ≤ density,
      可复现、可预算,短文本自然落到 0 个(不注入,也就不会超标)。
    """
    if not text or density <= 0:
        return text
    spans = _url_spans(text)
    slots = [i for i, ch in enumerate(text)
             if ch.strip() and not _in_spans(i, spans)]
    n = int(len(text) * density)
    if n <= 0 or not slots:
        return text
    picks = set(random.sample(slots, min(n, len(slots))))
    out = []
    for i, ch in enumerate(text):
        out.append(ch)
        if i in picks:
            out.append(random.choice(_ZW))
    return "".join(out)


#: 匹配所有零宽字符(注入用的那四种)
_ZW_RE = re.compile("[\u200b\u200c\u200d\ufeff]")


def zw_ratio(text: str) -> float:
    """正文里零宽字符的占比。用来识别"被过度混淆过"的存量文本。"""
    s = text or ""
    if not s:
        return 0.0
    return len(_ZW_RE.findall(s)) / len(s)


def strip_zw(text: str) -> str:
    """剥掉全部零宽字符。"""
    return _ZW_RE.sub("", text or "")


#: ★ 发布前卫生阈值(2026-11-10):正文零宽占比超过它就按当前密度重洗。
#:   旧配置 0.3 造出来的存量素材占比高达 20%+,那是混淆指纹 —— 平台不必
#:   做语义分析,只数字符就能认出"这段文本被人为处理过"。3% 是"复制粘贴
#:   带出来的量级",低于它不值得动(动了反而多一次改写痕迹)。
ZW_RATIO_MAX = 0.03

#: ★ 重洗目标密度(2026-11-20 修)。`inject_zw(d)` 的产出占比 ≈ d/(1+d),
#:   所以"密度 0.04"必然落成 3.8% —— **高于 3% 阈值** ⇒ `needs_restyle`
#:   每次都判超标、每次都重洗一遍、洗完还是 3.8%。发布路径为此白改正文,
#:   日志里那条"零宽重洗"也就成了每篇必打的噪音。
#:   目标取 0.012 ⇒ 约 1.2%,留一半余量,洗一次就落地。
RESTYLE_DENSITY = 0.012


def restyle(text: str, density: float = RESTYLE_DENSITY) -> str:
    """把已有正文的零宽注入**重做一遍**(先剥干净,再按当前密度注入)。

    - 幂等:同一个 density 下反复调用观感一致,不会越洗越多
    - 只动零宽,**不重排句序、不加表情、不动空格** —— 存量素材的语义
      和"已经改过的痕迹"要保留,只修掉过度注入这一个毛病
    - URL 区间照样跳过(注入器自己认 URL)
    - **洗完必须落在 `ZW_RATIO_MAX` 以下**,否则这个函数等于没做(见
      `RESTYLE_DENSITY` 的注释 —— 以前就是栽在这里)
    """
    return inject_zw(strip_zw(text), density)


def needs_restyle(text: str, limit: float = ZW_RATIO_MAX) -> bool:
    return zw_ratio(text) > limit


def shuffle_sentences(text: str, density: float = 0.3) -> str:
    """段落内**相邻句子**随机交换(不跨段,不做全排列 —— 那会语义崩坏)。"""
    if not text or density <= 0:
        return text
    paras = text.split("\n")
    out = []
    for para in paras:
        sents = [s for s in _SENT_SPLIT.split(para) if s.strip()]
        if len(sents) < 2:
            out.append(para)
            continue
        for i in range(len(sents) - 1):
            a, b = sents[i], sents[i + 1]
            # 任一句带连接词就不动
            if any(c in a for c in _CONJ) or any(c in b for c in _CONJ):
                continue
            if random.random() < density:
                sents[i], sents[i + 1] = b, a
        out.append("".join(sents))
    return "\n".join(out)


def humanize_spacing(text: str, density: float = 0.3) -> str:
    """中英文/数字之间补空格,偶尔多补一个 —— 模拟手打的不一致。

    ★ URL 区间不插空格(同理:插进去链接就断了)。
    """
    if not text or density <= 0:
        return text
    spans = _url_spans(text)
    out = []
    for i, ch in enumerate(text):
        if (ch.isascii() and ch.isalnum() and random.random() < density
                and not _in_spans(i, spans)):
            out.append(" " if random.random() < 0.8 else "  ")
        out.append(ch)
    return "".join(out)


def add_edge_emoji(text: str, density: float = 0.5) -> str:
    """首尾表情。`density` 是触发概率。

    ⚠️ 生产路径不走这个默认值:`obfuscate()` 把同一个 `density` 传下来
    (rewriter 用 `st.obfuscate_density`,默认 0.3)—— 0.5 只是直接调用的
    便利值。触发概率的单一来源是调用方的 density,别在这里再抄一份常量。
    """
    if not text or random.random() >= density:
        return text
    e = random.choice(_EMOJI)
    return f"{e}{text}" if random.random() < 0.5 else f"{text} {e}"


def obfuscate(text: str, density: float = 0.03, *,
              zw: bool = True, shuffle: bool = True,
              spacing: bool = False, emoji: bool = True) -> str:
    """组合混淆。返回处理后的文本。

    ★ `spacing` 默认关:它会往文本里插空格,对中文正文观感影响较大,
      需要时显式打开。
    """
    if not text:
        return text
    if shuffle:
        text = shuffle_sentences(text, density)
    if zw:
        text = inject_zw(text, density)
    if spacing:
        text = humanize_spacing(text, density)
    if emoji:
        text = add_edge_emoji(text, density)
    return text


def obfuscate_variants(text: str, n: int, density: float = 0.03) -> list[str]:
    """生成 n 个混淆版本。

    ## ⚠️ 本函数**降不了**相似度,只能骗哈希
    这是个反直觉但必须记牢的点:
    - 零宽字符会被 `similarity.normalize` 剔除(它不是中文/字母/数字)
    - bigram Jaccard 用的是**集合**,语序打乱不改变集合

    ⇒ 混淆后两两相似度**仍然接近 1.0**。它能绕开平台的哈希指纹,
      但绕不开我们自己的查重。

    **同物料多号分发要真正做出 N 个不同版本,必须靠 LLM 改写不同人格**
    (见 `rewriter.make_material`,那里才是正确做法)。
    """
    return [obfuscate(text, density) for _ in range(n)]
