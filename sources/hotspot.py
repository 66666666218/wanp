"""热点桥 —— 热榜爆发 → 同题材稿件 → 加急 / 待转存提醒(只读 redian)。

## 为什么需要这一层

现有加急通道只看**阅读数**(`burst.detect`: 本文或同资源最高阅读 >= 1000)。
但真正的大瓜在爆发**之前**就有信号: 同一件事几小时内同时冲上多个平台的榜单。
等某篇对标文阅读破千, 往往已经是第二天, 窗口关了。

这一层把 redian 已经采好的两份热榜数据接进来:

| 表 | 含义 | 本层用途 |
|---|---|---|
| `hotspot_events` | 跨平台聚合的热点事件(平台数/峰值/增长) | 发现"正在爆发的事" |
| `hot_source_items` | 各平台热榜原始条目(40+ 源, 实时) | 补充单平台热点词 |

## 两条出口

1. **已带我方链**的同题材文章 → 直接当热点信号送进爆款加急(不等阅读破千)。
2. **别人发了、带盘链、但我方还没转存**的同题材文章 → 进「待转存清单」提醒。

## 边界(必须记住)

★ **本项目不做转存**。转存发生在上游 redian(`quark_link_pull` 等),
  成果写回 `wechat_articles.my_pan_urls`, 本仓库只读。所以出口 2 只能
  **提醒**"这几篇值得转存", 不能自己把别人的盘链变成我方的 —— 转存完成后
  redian 会补上 `my_pan_urls`, 文章自然进入下一轮的可出稿候选。
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from config.settings import settings
from core.log import log as _log
from core.timeutil import local_cutoff
from sources.demand import grams as _grams
from sources.redian_source import SWAPPED_SQL, connect_redian, norm_title


@dataclass
class HotEvent:
    title: str
    platforms: list[str]
    platform_count: int
    peak_value: float
    last_seen: str
    last_growth: float = 0.0

    @property
    def weight(self) -> float:
        """热度分: 平台数为主, 峰值为辅。多平台同爆是最强信号。"""
        return self.platform_count * 100.0 + min(self.peak_value, 5_000_000.0) / 1e5


@dataclass
class Matched:
    """一个热点 + 一篇同题材文章。"""
    event: HotEvent
    article_id: int
    title: str
    swapped: bool          # 是否已带我方链(True 可直接加急, False 进待转存)
    pan_urls: str = ""
    read_num: int = 0
    created_at: str = ""

    @property
    def reason(self) -> str:
        names = "/".join(self.event.platforms[:4]) or f"{self.event.platform_count} 平台"
        return f"热点命中「{self.event.title[:24]}」({names})"


@dataclass
class BridgeReport:
    events: list[HotEvent] = field(default_factory=list)
    ready: list[Matched] = field(default_factory=list)      # 已带我方链, 可加急
    pending: list[Matched] = field(default_factory=list)    # 待转存

    def __bool__(self) -> bool:
        return bool(self.ready or self.pending)


# ---------------------------------------------------------------- 读热榜
_EVENT_SQL = (
    "SELECT primary_title, COALESCE(platforms,'[]'), COALESCE(platform_count,0), "
    "COALESCE(peak_value,0), COALESCE(last_seen,''), COALESCE(last_growth,0) "
    "FROM hotspot_events "
    "WHERE last_seen >= ? AND COALESCE(platform_count,0) >= ? "
    "ORDER BY platform_count DESC, peak_value DESC LIMIT ?"
)

#: 热榜原始源白名单 —— 只取**内容/消费**类热榜(影视/动漫/游戏/科技/社区),
#: 剔除纯财经电报与新闻通稿(它们的热点几乎不可能对应到网盘资源)。
SOURCE_WHITELIST = (
    "bili-pan", "bilibili", "bilibili-hotsearch", "douban", "zhihu", "tieba",
    "hupu", "kuaishou", "qqvideo-tv-hotsearch", "iqiyi", "dongqiudi", "coolapk",
    "steam", "github-trending-today", "sspai", "juejin", "nowcoder", "producthunt",
    "chongbuluo-hot", "chongbuluo-latest", "tencent-hot", "toutiao",
)


def _platforms(raw: str) -> list[str]:
    """`["baidu","weibo"]` → ['baidu', 'weibo']。脏数据一律降级为空。"""
    import json

    try:
        v = json.loads(raw or "[]")
    except Exception:  # noqa: BLE001
        return []
    return [str(x) for x in v] if isinstance(v, list) else []


def recent_events(hours: int | None = None, min_platforms: int | None = None,
                  limit: int | None = None) -> list[HotEvent]:
    """近 N 小时内、至少出现在 M 个平台的热点事件(按热度降序)。"""
    hours = settings.hotspot_window_hours if hours is None else hours
    min_platforms = settings.hotspot_min_platforms if min_platforms is None else min_platforms
    limit = (settings.hotspot_max_events * 6) if limit is None else limit
    cut = local_cutoff(hours=hours)
    out: list[HotEvent] = []
    try:
        with connect_redian() as c:
            for title, plats, pc, peak, seen, growth in c.execute(
                    _EVENT_SQL, (cut, min_platforms, limit)):
                if not (title or "").strip():
                    continue
                out.append(HotEvent(
                    title=str(title).strip(), platforms=_platforms(plats),
                    platform_count=int(pc or 0), peak_value=float(peak or 0),
                    last_seen=str(seen or ""), last_growth=float(growth or 0)))
    except FileNotFoundError:
        return []
    except Exception as e:  # noqa: BLE001 - 热榜读不到不能影响主流程
        _log(f"  ! 读取 hotspot_events 失败: {e}")
        return []
    return out


def hot_source_titles(hours: int | None = None, limit: int = 400) -> list[str]:
    """热榜原始条目(白名单源)的标题, 用作补充热点词。

    与 `recent_events` 不同: 这里**不要求跨平台**, 单平台上榜也可能命中资源题材
    (如 B 站网盘榜的某条)。所以它只作为"更多候选词", 不单独当热点信号。
    """
    hours = settings.hotspot_window_hours if hours is None else hours
    cut = local_cutoff(hours=hours)
    ph = ",".join("?" * len(SOURCE_WHITELIST))
    sql = (f"SELECT title FROM hot_source_items WHERE captured_at >= ? "
           f"AND source IN ({ph}) AND TRIM(COALESCE(title,'')) <> '' "
           f"ORDER BY captured_at DESC LIMIT ?")
    out: list[str] = []
    try:
        with connect_redian() as c:
            for (t,) in c.execute(sql, (cut, *SOURCE_WHITELIST, limit)):
                if t:
                    out.append(str(t))
    except FileNotFoundError:
        return []
    except Exception as e:  # noqa: BLE001
        _log(f"  ! 读取 hot_source_items 失败: {e}")
        return []
    return out


# ---------------------------------------------------------------- 读文章
def _fetch_articles(days: int, limit: int) -> list[dict]:
    cut = local_cutoff(days=days)
    sql = (
        "SELECT id, COALESCE(title,''), COALESCE(pan_urls,''), "
        "COALESCE(my_pan_urls,''), COALESCE(read_num,0), COALESCE(created_at,''), "
        f"CASE WHEN {SWAPPED_SQL} THEN 1 ELSE 0 END AS swapped "
        "FROM wechat_articles "
        "WHERE created_at >= ? AND TRIM(COALESCE(pan_urls,'')) <> '' "
        "ORDER BY created_at DESC LIMIT ?")
    out: list[dict] = []
    try:
        with connect_redian() as c:
            for aid, title, pan, my, reads, ts, swapped in c.execute(sql, (cut, limit)):
                out.append({"article_id": int(aid), "title": str(title or ""),
                            "pan_urls": str(pan or ""), "my_pan_urls": str(my or ""),
                            "read_num": int(reads or 0), "created_at": str(ts or ""),
                            "swapped": bool(swapped)})
    except FileNotFoundError:
        return []
    except Exception as e:  # noqa: BLE001
        _log(f"  ! 读取 wechat_articles 失败: {e}")
        return []
    return out


# ---------------------------------------------------------------- 匹配
def _match_ratio(a: str, b: str) -> float:
    """两个标题的 4-gram 重合率(以短的一方为分母, 避免长标题被稀释)。"""
    ga, gb = set(_grams(a)), set(_grams(b))
    if not ga or not gb:
        return 0.0
    return len(ga & gb) / min(len(ga), len(gb))


def match_articles(events: Iterable[HotEvent], articles: Iterable[dict],
                   ratio: float | None = None) -> list[Matched]:
    """把热点事件与同题材文章配对。每篇文章只配热度最高的那个热点。"""
    ratio = settings.hotspot_match_ratio if ratio is None else ratio
    evs = sorted(events, key=lambda e: -e.weight)
    arts = list(articles)
    best: dict[int, Matched] = {}
    for ev in evs:
        for a in arts:
            r = _match_ratio(ev.title, a["title"])
            if r < ratio:
                continue
            cur = best.get(a["article_id"])
            if cur is None or ev.weight > cur.event.weight:
                best[a["article_id"]] = Matched(
                    event=ev, article_id=a["article_id"], title=a["title"],
                    swapped=a["swapped"], pan_urls=a["pan_urls"],
                    read_num=a["read_num"], created_at=a["created_at"])
    # 已换链的排前面(能直接加急), 同级按热点热度
    return sorted(best.values(), key=lambda m: (not m.swapped, -m.event.weight))


def scan(days: int = 3, limit: int = 600) -> BridgeReport:
    """一次完整的热点桥扫描(只读)。"""
    rep = BridgeReport()
    if not settings.hotspot_bridge:
        return rep
    rep.events = recent_events()
    if not rep.events:
        return rep
    arts = _fetch_articles(days=days, limit=limit)
    if not arts:
        return rep
    for m in match_articles(rep.events, arts):
        (rep.ready if m.swapped else rep.pending).append(m)
    cap = max(1, settings.hotspot_max_events)
    rep.ready = rep.ready[:cap]
    rep.pending = rep.pending[:cap]
    # 标题归一后去重: 同一资源多篇文章在热点里会重复出现, 提醒里只留一条
    seen: set[str] = set()
    dedup: list[Matched] = []
    for m in rep.pending:
        k = norm_title(m.title)
        if k in seen:
            continue
        seen.add(k)
        dedup.append(m)
    rep.pending = dedup
    return rep


def pending_lines(rep: BridgeReport) -> list[str]:
    """待转存清单的人话版(写提醒用)。"""
    return [f"#{m.article_id} 「{m.title[:36]}」 {m.reason} · "
            f"转存后自动进候选" for m in rep.pending]


def report_text(rep: BridgeReport) -> str:
    if not rep:
        return ""
    parts = [f"热点桥: {len(rep.events)} 个活跃热点"]
    if rep.ready:
        parts.append(f"{len(rep.ready)} 篇已带我方链可加急")
    if rep.pending:
        parts.append(f"{len(rep.pending)} 篇待转存")
    return ", ".join(parts)
