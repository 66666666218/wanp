# -*- coding: utf-8 -*-
"""内容相似度(bigram Jaccard)。

用途:**24 小时窗口内,相似度超过阈值的物料直接拦截**。
两个场景会撞车:
1. 同一素材被改写两次,改写得不够狠 → 发出去像复制粘贴
2. 同物料投多号时,N 个仿写版本之间太像 → 一眼看出是矩阵

★ 为什么用 bigram Jaccard 而不是 cosine/编辑距离:
- 不依赖分词(中文分词在短文本上不稳定)
- 对"语序调换"有一定容忍,但整段抄袭逃不掉
- 计算便宜,24h 窗口内几百条物料实时比对无压力
"""
from __future__ import annotations

import re

#: ★ 只保留「数字 / 小写字母 / 中文」,其余(标点、空白、全角符号)全部剔除。
#:   用"保留白名单"而不是"剔除黑名单" —— 标点符号有几千个,
#:   黑名单永远列不全,而且容易因为引号嵌套把正则写坏。
_KEEP = re.compile(r"[^0-9a-z\u4e00-\u9fff]+")


def normalize(text: str) -> str:
    """归一化:去标点空白、统一小写。**不分词**。"""
    return _KEEP.sub("", (text or "").lower())


def bigrams(text: str) -> set[str]:
    s = normalize(text)
    if len(s) < 2:
        return {s} if s else set()
    return {s[i:i + 2] for i in range(len(s) - 1)}


def jaccard(a: str, b: str) -> float:
    """两段文本的 bigram Jaccard 相似度 0-1。"""
    sa, sb = bigrams(a), bigrams(b)
    if not sa and not sb:
        return 1.0
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def too_similar(candidate: str, history: list[str], threshold: float = 0.7) -> str | None:
    """候选文本 vs 历史列表。返回第一条超阈值的历史(没有则 None)。

    ★ 返回"跟谁撞了"而不是 bool —— 排查时要能指出是哪条。
    """
    for h in history:
        if jaccard(candidate, h) >= threshold:
            return h
    return None


#: ★ 标题套话表放 `topic_stop`,与向量去重共用——两把尺子必须同源。
#:   本模块与 `embedding` 若各维护一份,会出现"指纹判同题、向量判不同"
#:   的分裂,比只有一把尺子更糟。
from app.services.topic_stop import TOPIC_STOP as _TOPIC_STOP  # noqa: E402


def topic_signature(text: str) -> set[str]:
    """标题的**主题指纹** = 去掉套话后的 bigram 集合。

    ★ 为什么不用分词库:中文分词在 15~30 字的短标题上不稳定,而且
      这个模块被发布门禁同步调用,不能引入额外依赖。
    ★ 少于 3 个有效词直接返回空集(= 放弃判断),宁可放行也不猜。
    """
    g = bigrams(text)
    sig = {x for x in g if x not in _TOPIC_STOP}
    return sig if len(sig) >= 3 else set()


def topic_containment(a: str, b: str) -> tuple[float, int]:
    """两段标题的主题重合度 `(containment, 共同词数)`。

    分母用 `min(|A|,|B|)` 而不是并集:短标题即使套了长标题的全部主题词,
    也该判成同一篇(Jaccard 会被长标题的修饰语稀释)。
    """
    sa, sb = topic_signature(a), topic_signature(b)
    if not sa or not sb:
        return 0.0, 0
    shared = len(sa & sb)
    return shared / min(len(sa), len(sb)), shared


def _raw_containment(a: str, b: str) -> tuple[float, int]:
    """不过滤套话的 bigram containment —— 专抓"整句标题只换一两个字"。"""
    sa, sb = bigrams(a), bigrams(b)
    if not sa or not sb:
        return 0.0, 0
    shared = len(sa & sb)
    return shared / min(len(sa), len(sb)), shared


def topic_collision(candidate: str, history: list[str], *,
                    min_containment: float = 0.3,
                    min_shared: int = 3) -> str | None:
    """候选标题 vs 近期已发标题 → 返回撞题的那条,没有则 None。

    两套判据,任一命中即撞:

    1. **主题判据**(主):剔除套话后的 containment ≥ 0.3 且共同词 ≥ 3。
       「网课老师怎么选」两组 = 0.62/8(拦);
       「择校误区」vs「全年时间线」 = 0.00(放行)。
    2. **整句判据**(兜底):原始 bigram containment ≥ 0.8 且共同词 ≥ 5。
       专治标题整个是固定模板、剔完套话什么都不剩的情况 ——
       「有人要考研资料吗 我攒了一堆/一批」 = 0.89/8(拦),
       而同样模板但主题换成「设计素材」= 0.58(放行)。
    """
    for h in history:
        ratio, shared = topic_containment(candidate, h)
        if ratio >= min_containment and shared >= min_shared:
            return h
        raw_ratio, raw_shared = _raw_containment(candidate, h)
        if raw_ratio >= 0.8 and raw_shared >= 5:
            return h
    return None


def semantic_collision(candidate: str, history: list[str], *,
                       external_threshold: float = 0.82,
                       local_threshold: float = 0.75) -> tuple[str, float, str] | None:
    """语义向量判重。返回 `(撞的那条, 相似度, backend)`,没撞则 None。

    ★ 两套阈值,不是拍脑袋 —— 拿自有 10 组标注标题实测:
      - 外部 embedding(真语义):0.82 以上才判,同义改写也抓得住;
      - 本地降级(加权字符向量):真撞题最低 0.232、假撞题最高 0.317,
        区分度不够做主判据,所以只留 0.75 当"整句只换一两个字"的
        安全网(这部分 `topic_collision` 的兜底判据也会抓到,冗余无害)。

    ★ embedding 服务挂了会自动降级本地,**不会挡住发帖** ——
      外部服务故障不许变成发布故障。
    """
    from app.services.embedding import backend_name, cosine, embed

    backend = backend_name()
    threshold = local_threshold if backend == "local:tfidf" else external_threshold
    vec = embed(candidate)
    for h in history:
        sim = cosine(vec, embed(h))
        if sim >= threshold:
            return h, sim, backend
    return None


def pairwise_min_distance(texts: list[str]) -> float:
    """一组文本中**最相似的一对**的相似度。用于校验"N 个仿写版本够不够不一样"。

    返回 0-1。要求:同物料多号分发时,这个值必须 < 阈值。
    """
    if len(texts) < 2:
        return 0.0
    worst = 0.0
    for i in range(len(texts)):
        for j in range(i + 1, len(texts)):
            worst = max(worst, jaccard(texts[i], texts[j]))
    return worst
