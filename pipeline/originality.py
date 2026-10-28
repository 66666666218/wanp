"""原创度检测 —— 洗稿的安全线

洗稿被平台判定的核心依据不是"用了同一个选题", 而是**连续文字的照搬**。
所以这里不看主题相似度, 只看两件事:

1. **连续照搬率**(权重高): 成稿里有多少 N-gram 原封不动出现在原文中。
   这是判定抄袭的硬指标 —— 连续 10+ 字相同, 基本就是复制。
2. **用词重合度**: bigram Jaccard, 衡量整体表达有多接近。

零第三方依赖(字符 n-gram, 不需要分词库), 千把字毫秒级。

参考: 中文查重常用做法(simhash/minhash 适合海量两两比对, 这里是一对一,
    直接 n-gram 集合运算更准且更快)。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

_URL = re.compile(r"https?://\S+")
_PUNCT = re.compile(r"[\s，。、；：？！“”‘’（）《》〈〉「」『』【】…—\-—\.，,!?;:()\[\]{}'\"/\\|]+")

# 连续照搬判定窗口: 12 字大致相当于一个短句片段
COPY_N = 12
BIGRAM_N = 2


@dataclass
class Originality:
    score: int = 0                      # 原创度 0-100(越高越安全)
    level: str = ""                     # safe / review / risk
    copy_ratio: float = 0.0             # 连续照搬率
    jaccard: float = 0.0                # bigram 重合度
    longest_hit: int = 0                # 最长连续相同片段(字)
    hits: list[str] = field(default_factory=list)   # 命中的连续片段样例


def _norm(text: str) -> str:
    """归一化: 先剔除 URL, 再去标点空白。

    ★ 必须先去 URL: 同一篇文章的各版共用同一批配图, 图片链接(mmbiz.qpic.cn/...)
    几十上百字符完全相同, 会被算成"连续照搬", 实测虚高到"最长连续 169 字"。
    """
    t = _URL.sub("", text or "")
    return _PUNCT.sub("", t)


def _grams(s: str, n: int) -> set[str]:
    if len(s) < n:
        return {s} if s else set()
    return {s[i:i + n] for i in range(len(s) - n + 1)}


def _longest_common(a: str, b: str, cap: int = 4000) -> tuple[int, str]:
    """最长公共连续子串(二分布 + 集合, 避免 O(n*m) DP 在长文上过慢)"""
    a, b = a[:cap], b[:cap]
    if not a or not b:
        return 0, ""
    best = 0
    best_s = ""
    lo, hi = 1, min(len(a), len(b))
    # 先粗判: 若没有任何 12-gram 重合, 直接返回
    if not (_grams(a, COPY_N) & _grams(b, COPY_N)):
        # 仍可能有 <12 的公共段, 线性扫一遍短的
        for n in range(min(hi, COPY_N - 1), 0, -1):
            inter = _grams(a, n) & _grams(b, n)
            if inter:
                return n, next(iter(inter))
        return 0, ""
    while lo <= hi:
        mid = (lo + hi) // 2
        inter = _grams(a, mid) & _grams(b, mid)
        if inter:
            best, best_s = mid, next(iter(inter))
            lo = mid + 1
        else:
            hi = mid - 1
    return best, best_s


def check(draft: str, source: str, copy_n: int = COPY_N) -> Originality:
    """比对成稿与原文, 返回原创度结果。"""
    d, s = _norm(draft), _norm(source)
    if not d or not s:
        return Originality(score=100, level="safe")

    # 1) 连续照搬率: 成稿的 copy_n-gram 有多少出现在原文
    dg = _grams(d, copy_n)
    sg = _grams(s, copy_n)
    inter = dg & sg
    copy_ratio = len(inter) / max(len(dg), 1)

    # 2) bigram Jaccard
    db, sb = _grams(d, BIGRAM_N), _grams(s, BIGRAM_N)
    union = db | sb
    jaccard = len(db & sb) / max(len(union), 1)

    # 3) 最长连续相同片段
    longest, sample = _longest_common(d, s)
    hits = sorted(inter, key=len, reverse=True)[:3]

    # 综合: 连续照搬是硬指标, 权重更高
    risk = 0.65 * copy_ratio + 0.35 * jaccard
    score = int(round((1 - risk) * 100))
    score = max(0, min(100, score))

    # 阈值校准(实测): 公众号选题里"重阳节主题PPT模板"这类通用短语本来就会连续出现,
    # 20 字以内几乎都是术语/资源名, 判 safe 才不会误伤; 真正要拦的是 30 字以上的整句照搬。
    if score >= 80 and longest < 30:
        level = "safe"
    elif score >= 65 and longest < 50:
        level = "review"
    else:
        level = "risk"

    return Originality(
        score=score, level=level,
        copy_ratio=round(copy_ratio, 4), jaccard=round(jaccard, 4),
        longest_hit=longest, hits=hits or ([sample] if sample else []),
    )


LEVEL_TEXT = {"safe": "安全", "review": "建议复核", "risk": "高风险(疑似照搬)"}


def report(o: Originality) -> str:
    return (f"原创度 {o.score} 分 [{LEVEL_TEXT.get(o.level, o.level)}] "
            f"连续照搬 {o.copy_ratio:.1%} · 用词重合 {o.jaccard:.1%} · "
            f"最长连续 {o.longest_hit} 字")
