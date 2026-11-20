"""需求侧信号 —— 「这个资源现在到底有多少人想要」

redian 的**供给侧**(什么文章在发)已经有了, 但决定"该发什么"真正缺的是需求侧:
同样两篇壁纸文章, 一篇的资源正在闲鱼被几十个人卖、迅雷群里天天有人发,
另一篇只是某个号随手提过一句 —— 显然该发前者。

本项目只读 redian 里三个**在持续更新**的需求池:

| 源 | 表 | 含义 | 默认权重 |
|---|---|---|---|
| 闲鱼在售 | `xianyu_items` | 有人在**卖** → 说明有人**买** | 0.45 |
| 迅雷群分享 | `xunlei_group_shares` | 资源群在批量分发 → 流通热 | 0.35 |
| B站网盘榜 | `hot_source_items` | 视频带网盘资源且上榜 → 有外溢需求 | 0.20 |

★ 2026-11-20 更正一条过期结论: 早期注释写「`hotspot_events` 停于 16 天前、
  `baidu_hot_items` / `weibo_hot_items` 同样」——实测已不成立。redian 现在
  `hotspot_events` 有 4600+ 行、`last_seen` 就是当前小时; `hot_source_items`
  5 万行、40+ 热榜源实时更新。`weibo_hot_items`(52 行)/ `baidu_hot_items`(0 行)
  确实旧, 但热点已经从 `hotspot_events` 拿到了, 不依赖这两张。
  **热点信号**已单独接进 `sources/hotspot.py`(热榜爆发 → 同题材带链文章 →
  加急/待转存), 需求侧这里仍然只用下面三个源做"有没有人想要"的量化。

仍会停更的源会在 `sources_report()` 里标为 stale 并**自动剔除**, 不让死数据污染决策。

匹配方式: 对标题做 **4-gram 倒排索引**, 用 idf 加权算重合度。
不用整句相似度 —— 两侧都是营销短标题, 整句永远不相似; 而"刺绣打字机"这样的
稀有 4-gram 一旦命中, 就是强证据。
"""
from __future__ import annotations

import math
import re
import sqlite3
import statistics
import time
from dataclasses import dataclass, field

from config.settings import settings
from core.timeutil import local_cutoff
from sources.redian_source import connect_redian

# 需求源定义: (名称, 中文名, SQL, 权重)
SOURCES: list[tuple[str, str, str, float]] = [
    # 闲鱼多带一列 price: '¥2.98' 这种带符号的字符串。"有人在卖"只说明有供给,
    # "标价多少钱"才说明**真有人掏钱买** —— 这是需求侧最强的证据之一,
    # 而且 redian 早就采集好了(14022 条全有价格), 以前完全没用上。
    ("xianyu", "闲鱼在售",
     "SELECT title, COALESCE(price,'') FROM xianyu_items "
     "WHERE {ts} >= ? AND TRIM(COALESCE(title,'')) <> ''", 0.45),
    ("xunlei", "迅雷群分享",
     "SELECT title FROM xunlei_group_shares WHERE {ts} >= ? AND TRIM(COALESCE(title,'')) <> ''", 0.35),
    ("bili_pan", "B站网盘榜",
     "SELECT title FROM hot_source_items WHERE {ts} >= ? AND TRIM(COALESCE(title,'')) <> ''", 0.20),
]
SOURCE_TS = {"xianyu": "created_at", "xunlei": "msg_time", "bili_pan": "captured_at"}
SOURCE_LABEL = {s[0]: s[1] for s in SOURCES}
SOURCE_WEIGHT = {s[0]: s[3] for s in SOURCES}


def active_sources() -> list[tuple[str, str, str, float]]:
    """当前启用的需求源。

    ★ 闲鱼可以单独关掉(`DEMAND_XIANYU=0`): 本项目的产出是**公众号草稿**,
      闲鱼"有人在卖"是变现侧信号, 不是内容侧信号。关掉后需求分只由
      迅雷群 + B站网盘榜构成, 权重在源内自然归一, 不影响其它因子。
      默认仍为开启 —— 保持老行为, 要用时在 .env 里显式关闭。
    """
    if getattr(settings, "demand_xianyu", True):
        return list(SOURCES)
    return [s for s in SOURCES if s[0] != "xianyu"]

# ★ 停用规则分两层, 曾经踩过一个大坑:
#   最初把"免费下载""壁纸""安装"这些**词**写进一个 set(), 于是 set() 把它们拆成了
#   单字 —— "壁纸"贡献了"纸"和"壁", 结果"拼豆图纸"的 4-gram 被整条剔除(grams=[]),
#   需求永远是 0; 同理"安装"贡献"装"杀掉"装修","文章"贡献"文"杀掉"文案/中文字体"。
#   现在: 营销/结构类用**整词**匹配(出现在 gram 里才剔除), 只保留极少数纯功能字。
_STOP_WORDS: tuple[str, ...] = (
    # 营销话术
    "免费", "限时", "优惠", "特价", "秒发", "秒拍", "自动发货", "拍下", "包邮",
    "神器", "福利", "必备", "推荐", "收藏", "限量", "内部", "速存", "自取", "拿走",
    "亲测", "速抢", "手慢无", "冲", "必看",
    # 结构/交付方式(每篇都有, 无区分度)
    "下载", "入口", "链接", "获取", "资源", "分享", "合集", "整理", "全套",
    "更新", "完结", "完整", "高清", "无水印", "可编辑", "电子版", "打印",
    "网盘", "百度", "夸克", "提取", "点击", "查看", "原文", "公众号", "推文", "文章",
)
# 纯功能字: 只保留"几乎不可能出现在特征名词里"的那些
# (刻意不含 上/下/中/来/去/要/做/用/给/个/为/对/及/或 —— "中文""用户""个人简历"都要用)
_STOP_CHARS = set("的了是在有和与我你他她它们这那")

_CJK = re.compile(r"[\u4e00-\u9fff]+")
_ASCII = re.compile(r"[a-zA-Z][a-zA-Z0-9+#.]{2,}")
_ASCII_STOP = {
    "k8k", "4k", "8k", "2k", "1080p", "720p", "hd", "uhd", "pdf", "epub", "txt",
    "mp4", "mp3", "avi", "mkv", "zip", "rar", "vip", "svip", "app", "exe", "apk",
    "www", "com", "http", "https", "the", "and", "for", "with",
}
_GRAM = 4


_PRICE_RE = re.compile(r"(\d+(?:\.\d+)?)")


def parse_price(raw) -> float:
    """闲鱼的 price 是 '¥2.98' 这种带货币符号的字符串 —— 直接 CAST 会得到 0。

    🔴 实测踩过: `CAST(price AS REAL) > 0` 在 14022 条里返回 **0 条**, 于是
       "这个资源在闲鱼卖多少钱"这个信号会被误判成"没人卖钱"。必须先剥掉符号。
    """
    if raw is None:
        return 0.0
    s = str(raw).strip()
    if not s:
        return 0.0
    m = _PRICE_RE.search(s)
    if not m:
        return 0.0
    try:
        return float(m.group(1))
    except ValueError:
        return 0.0


@dataclass
class Evidence:
    term: str
    count: int          # 命中的需求条目数
    weight: float       # idf 加权后的贡献
    samples: list[str] = field(default_factory=list)
    paid_n: int = 0     # 其中有明码标价的条目数 —— "有人掏钱买"比"有人在卖"更强
    price_p50: float = 0.0


@dataclass
class Demand:
    score: float = 0.0                  # 0-100
    level: str = "none"                 # none / weak / medium / strong
    evidences: list[Evidence] = field(default_factory=list)
    terms: list[str] = field(default_factory=list)
    corpus_size: int = 0
    paid_n: int = 0                     # 命中的需求条目里有多少条是明码标价的
    price_p50: float = 0.0              # 标价中位数(0 = 没人标价)

    @property
    def paid(self) -> bool:
        return self.paid_n > 0

    @property
    def text(self) -> str:
        if self.level == "none":
            return "需求侧无信号"
        top = "、".join(e.term for e in self.evidences[:3])
        paid = f"，闲鱼 {self.paid_n} 条在卖 ¥{self.price_p50:.2f}" if self.paid else ""
        return f"需求 {self.level} ({self.score:.0f}分) 命中: {top}{paid}"


# ---------------------------------------------------------------- 索引
class _Index:
    def __init__(self, days: int = 14):
        self.days = days
        # gram → [(source, title, price)]
        self.postings: dict[str, list[tuple[str, str, float]]] = {}
        self.total = 0
        self.per_source: dict[str, int] = {}
        self.stale: list[str] = []
        self.built_at = 0.0
        self.sig: tuple[str, ...] = tuple(s[0] for s in active_sources())

    def build(self) -> None:
        cut = local_cutoff(self.days)
        try:
            conn = connect_redian()
        except Exception:  # noqa: BLE001
            return
        try:
            for name, label, sql, weight in active_sources():
                ts = SOURCE_TS[name]
                try:
                    rows = conn.execute(sql.format(ts=ts), (cut,)).fetchall()
                except sqlite3.Error:
                    self.stale.append(label)
                    continue
                if not rows:
                    self.stale.append(label)
                    continue
                self.per_source[label] = len(rows)
                for row in rows:
                    title = row[0] if isinstance(row, (tuple, list)) else row
                    # 只有闲鱼有价格列; 其它源 price 一律 0, 不参与付费信号
                    price = parse_price(row[1]) if len(row) > 1 else 0.0
                    self.total += 1
                    for g in grams(title):
                        self.postings.setdefault(g, []).append((name, title[:80], price))
        finally:
            conn.close()
        self.built_at = time.time()

    def df(self, gram: str) -> int:
        return len(self.postings.get(gram, ()))


_INDEX: _Index | None = None
_INDEX_TTL = 600      # 10 分钟内复用, 避免每条候选都重扫 1.5 万行


def get_index(days: int = 14, force: bool = False) -> _Index:
    global _INDEX
    sig = tuple(s[0] for s in active_sources())
    if (force or _INDEX is None or _INDEX.days != days or _INDEX.sig != sig
            or (time.time() - _INDEX.built_at) > _INDEX_TTL):
        idx = _Index(days)
        idx.sig = sig
        idx.build()
        _INDEX = idx
    return _INDEX


# ---------------------------------------------------------------- 分词
def _noise(g: str) -> bool:
    """这个 gram 是不是无信息量(营销话术 / 纯功能字)。"""
    if not g:
        return True
    if any(w in g for w in _STOP_WORDS):
        return True
    return bool(set(g) <= _STOP_CHARS)


def grams(text: str) -> list[str]:
    """把标题切成 4-gram + 英文词。含营销话术/纯功能字的 gram 直接丢弃。"""
    out: list[str] = []
    t = text or ""
    for run in _CJK.findall(t):
        if len(run) < _GRAM:
            if len(run) >= 2 and not _noise(run):
                out.append(run)
            continue
        for i in range(len(run) - _GRAM + 1):
            g = run[i:i + _GRAM]
            if _noise(g):
                continue
            out.append(g)
    for w in _ASCII.findall(t):
        lw = w.lower()
        if lw not in _ASCII_STOP:
            out.append(lw)
    # 去重保序
    return list(dict.fromkeys(out))


def demand_score(title: str, days: int = 14) -> Demand:
    """计算一个标题的需求强度。返回可解释的命中明细。"""
    idx = get_index(days)
    d = Demand(corpus_size=idx.total)
    if not idx.total:
        return d

    gs = grams(title)
    d.terms = gs[:20]
    scored: list[Evidence] = []
    n = idx.total
    for g in gs:
        posts = idx.postings.get(g) or []
        if not posts:
            continue
        cnt = len(posts)
        if cnt / n > 0.02:          # 太常见 → 是品类词不是特征词
            continue
        idf = math.log(1 + n / (1 + cnt))
        # 长词更具体(英文词天然长于此)
        len_boost = min(len(g) / _GRAM, 1.6)
        srcs = {s for s, _, _ in posts}
        w = idf * len_boost * (1 + 0.15 * (len(srcs) - 1))
        samples = list(dict.fromkeys(t[:60] for _, t, _ in posts))[:2]
        prices = sorted(p for _, _, p in posts if p > 0)
        scored.append(Evidence(
            term=g, count=cnt, weight=w, samples=samples,
            paid_n=len(prices),
            price_p50=float(statistics.median(prices)) if prices else 0.0))

    scored.sort(key=lambda e: -e.weight)
    d.evidences = scored[:6]
    if not scored:
        return d

    # 付费证据: 命中条目里有多少是明码标价的。
    # ★ 每个 gram 的命中会重叠(同一个闲鱼商品会命中好几个 gram), 所以这里按
    #   **最大值**取而不是求和 —— 否则一条商品被重复计成好几条, 价格证据虚高。
    all_paid = [e.paid_n for e in scored if e.paid_n]
    d.paid_n = max(all_paid) if all_paid else 0
    paid_prices = [e.price_p50 for e in scored if e.price_p50 > 0]
    if paid_prices:
        d.price_p50 = float(statistics.median(paid_prices))

    # ★ 只用 idf 加权会**饱和**: 一个只出现过 1 次的稀有 4-gram, idf 就接近满分,
    #   于是"房屋租赁×1"和"photoshop×75"都算 100 分 —— 需求因子彻底失去区分度。
    #   真实语义应该同时看「有没有人提」和「多少人提」:
    #   mass 用 log(1+count) 折减 —— 出现 1 次只算"有人提过", 出现 75 次才算"很多人在要"。
    mass = sum(e.weight * math.log1p(e.count) for e in scored[:4])
    # 平滑饱和: mass=18 约 63 分, mass=40 约 89 分, 不会因为一个词就顶满
    d.score = round(min(100.0, 100 * (1 - math.exp(-mass / 18.0))), 1)
    if d.score >= 55:
        d.level = "strong"
    elif d.score >= 28:
        d.level = "medium"
    elif d.score > 0:
        d.level = "weak"
    return d


def sources_report(days: int = 14) -> list[dict]:
    """各需求源的可用性(供自检页展示: 哪些源在更新、哪些已停更/被关闭)。"""
    idx = get_index(days)
    enabled = {s[0] for s in active_sources()}
    out = []
    for name, label, _sql, weight in SOURCES:
        out.append({"key": name, "label": label, "weight": weight,
                    "enabled": name in enabled,
                    "rows": idx.per_source.get(label, 0),
                    "stale": label in idx.stale})
    return out


if __name__ == "__main__":
    import sys

    rs = sources_report()
    print(f"需求池 {get_index().total} 条")
    for r in rs:
        print(f"  {r['label']:<12} {r['rows']:>6} 条"
              f"{'  [无近期数据, 已剔除]' if r['stale'] else ''}")
    for t in sys.argv[1:]:
        d = demand_score(t)
        print(f"\n「{t}」 → {d.text}")
        for e in d.evidences:
            print(f"    {e.term} × {e.count} 条 (权重 {e.weight:.1f}) 例: {e.samples[0] if e.samples else ''}")
