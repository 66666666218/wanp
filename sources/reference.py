"""跨平台同行参考 —— 抖音 / B站 / 微博 / 小红书在发什么。

## 定位

这些平台的帖子大多**没有我方网盘链**，不能直接当"可发候选"；但它们能回答
两个对写公众号很有用的问题：

1. **选题角度**：同一个资源，同行在短视频/笔记里是怎么切入的；
2. **标题与结构**：这类内容在别的平台靠什么吸引点击。

所以本模块只提供"参考素材"，由 `pipeline/reference.py` 提炼成 prompt 里的一段话，
并做标题撞车检查。**绝不把别人的正文喂给模型，也不复用标题。**

## 数据现实（2026-10-23 实测 redian 库）

| 平台 | 表 | 状态 |
|---|---|---|
| 抖音 | `douyin_leads` | **活跃**：近 7 天 322 条，有转发数/作者/关键词 |
| B站 | `hot_source_items.source='bili-pan'` | **活跃**：2704 条，10-23 仍在采 |
| B站热榜 | `hot_source_items.source='bilibili'` | 停在 10-10，按旧数据参考 |
| 微博 | `hot_source_items.source='weibo'` / `weibo_hot_items` | 停在 10-01，按旧数据参考 |
| 小红书 | redian **没有内容表**（只有登录态/浏览器档案） | 走 `config/reference_sources.py` 外部只读源 |

旧源不是"不能用"，是不能当"当下热度"用：`RefPost.stale=True` 会一路带到
prompt（"微博数据停在 10-01，仅参考选题角度"），不假装它是最新的。

## 只读

redian 走 `connect_redian()`（`mode=ro` 焊死）；外部源同样 `mode=ro`，
单源出错只跳过，绝不影响主流程。
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from config.settings import settings
from core.log import log as _log
from core.timeutil import local_cutoff
from sources.redian_source import connect_redian, norm_title

PLATFORM_LABEL = {
    "douyin": "抖音",
    "bilibili": "B站",
    "weibo": "微博",
    "xiaohongshu": "小红书",
}

#: 单平台最多取几条进最终结果
PER_PLATFORM = 4


@dataclass
class RefPost:
    platform: str
    title: str
    author: str = ""
    heat: float = 0.0
    heat_label: str = ""
    url: str = ""
    published_at: str = ""
    stale: bool = False


@dataclass
class RefResult:
    posts: list[RefPost] = field(default_factory=list)
    by_platform: dict[str, int] = field(default_factory=dict)
    latest: dict[str, str] = field(default_factory=dict)   # platform → 最新时间
    stale: set[str] = field(default_factory=set)
    errors: list[str] = field(default_factory=list)
    query: str = ""


# ---------------------------------------------------------------- 小工具
_URL = re.compile(r"https?://\S+")
_HASHTAG = re.compile(r"#[^\s#]+")
_WS = re.compile(r"\s+")
_NUM = re.compile(r"(\d+(?:\.\d+)?)\s*(万|亿)?")


def _clean_title(t: str) -> str:
    t = _URL.sub(" ", t or "")
    t = _HASHTAG.sub(" ", t)
    return _WS.sub(" ", t).strip(" 　.,，。:：;；-—_")


def _fmt_heat(n: float) -> str:
    n = float(n or 0)
    if n >= 1e8:
        return f"{n / 1e8:.1f} 亿"
    if n >= 1e4:
        return f"{n / 1e4:.1f} 万"
    return str(int(n))


def _heat_from_text(s: str) -> float:
    """从 '日常 · 播放4410017' 这类文本里抠出热度数字。"""
    m = _NUM.search(s or "")
    if not m:
        return 0.0
    n = float(m.group(1))
    if m.group(2) == "万":
        n *= 1e4
    elif m.group(2) == "亿":
        n *= 1e8
    return n


def _bigrams(s: str) -> set[str]:
    s = norm_title(s)
    return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) > 1 else set()


def _grams4(s: str) -> set[str]:
    s = norm_title(s)
    return {s[i:i + 4] for i in range(len(s) - 3)} if len(s) >= 4 else set()


def relevant(query: str, title: str) -> bool:
    """这条参考和候选标题是不是"同一类东西"。

    ★ 用「4-gram 命中 ≥2」或「bigram 包含度 ≥0.2」两条路：
      长标题对短标题做 Jaccard 会被长度惩罚，容易把真同类判掉；
      包含度更符合"标题里提到同一个资源名"的直觉。
    ★ 纯数字 bigram（"20"/"02"/"26"）不参与判断 —— 否则"2026工作计划"
      会和"2026央视国庆晚会"因为共有一个年份被判成同类（实测踩到）。
    """
    if not query:
        return True
    q, t = norm_title(query), norm_title(title)
    if not q or not t:
        return False
    q4, t4 = _grams4(q), _grams4(t)
    if len(q4 & t4) >= 2:
        return True
    qb = {b for b in _bigrams(q) if not b.isdigit()}
    tb = {b for b in _bigrams(t) if not b.isdigit()}
    if not qb or not tb:
        return False
    return len(qb & tb) / max(1, min(len(qb), len(tb))) >= 0.2


# ---------------------------------------------------------------- 各平台
def _q_douyin(days: int, want: int) -> list[RefPost]:
    cut = local_cutoff(days)
    from sources.douyin_source import clean_title

    sql = ("SELECT title, COALESCE(author,''), COALESCE(share_count,0), "
           "COALESCE(url,''), COALESCE(publish_at, found_at), COALESCE(keyword,'') "
           "FROM douyin_leads WHERE found_at >= ? AND TRIM(COALESCE(title,''))<>'' "
           "ORDER BY COALESCE(share_count,0) DESC LIMIT ?")
    out: list[RefPost] = []
    with connect_redian() as c:
        for title, author, shares, url, ts, kw in c.execute(sql, (cut, max(200, want * 50))):
            t = clean_title(title, kw)
            if len(t) < 6:
                continue
            out.append(RefPost(
                platform="douyin", title=t, author=author or "",
                heat=float(shares or 0), heat_label=f"转发 {_fmt_heat(shares)}",
                url=url or "", published_at=str(ts or "")))
    return out


def _q_bilibili(days: int, want: int) -> list[RefPost]:
    cut = local_cutoff(days)
    sql = ("SELECT title, COALESCE(extra,''), COALESCE(url,''), "
           "COALESCE(published_at, captured_at), COALESCE(rank,0), source, captured_at "
           "FROM hot_source_items WHERE source IN ('bili-pan','bilibili') "
           "AND captured_at >= ? AND TRIM(COALESCE(title,''))<>'' "
           "ORDER BY rank ASC LIMIT ?")
    out: list[RefPost] = []
    with connect_redian() as c:
        for title, extra, url, ts, rank, source, captured in c.execute(sql, (cut, max(200, want * 50))):
            t = _clean_title(title)
            if len(t) < 4:
                continue
            heat = _heat_from_text(extra)
            if heat:
                label = f"播放 {_fmt_heat(heat)}"
            elif rank:
                label = f"B站榜 #{int(rank)}"
            else:
                label = "B站"
            out.append(RefPost(
                platform="bilibili", title=t, heat=heat, heat_label=label,
                url=url or "", published_at=str(ts or "")))
    return out


def _q_weibo(days: int, want: int) -> tuple[list[RefPost], str]:
    """返回 (帖子, 该平台最新时间)。微博有两条可能的数据路。"""
    cut = local_cutoff(days)
    out: list[RefPost] = []
    latest = ""
    try:
        with connect_redian() as c:
            for title, rank, captured in c.execute(
                    "SELECT title, COALESCE(rank,0), COALESCE(captured_at,'') "
                    "FROM hot_source_items WHERE source='weibo' AND captured_at >= ? "
                    "AND TRIM(COALESCE(title,''))<>'' ORDER BY rank ASC LIMIT ?",
                    (cut, max(200, want * 50))):
                t = _clean_title(title)
                if len(t) < 4:
                    continue
                out.append(RefPost(
                    platform="weibo", title=t,
                    heat=float(max(0, 1000 - int(rank or 0))),
                    heat_label=(f"热搜 #{int(rank)}" if rank else "微博热搜"),
                    published_at=str(captured or "")))
                latest = max(latest, str(captured or ""))
    except sqlite3.Error as e:
        _log(f"跨平台参考: 读微博失败 {e}")
    if out:
        return out, latest

    # 老表兜底(实测近 7 天为空, 但历史数据还在)
    try:
        with connect_redian() as c:
            for title, heat, rank, captured in c.execute(
                    "SELECT title, COALESCE(heat,0), COALESCE(rank,0), COALESCE(captured_at,'') "
                    "FROM weibo_hot_items WHERE captured_at >= ? "
                    "AND TRIM(COALESCE(title,''))<>'' ORDER BY rank ASC LIMIT ?",
                    (cut, max(200, want * 50))):
                t = _clean_title(title)
                if len(t) < 4:
                    continue
                out.append(RefPost(
                    platform="weibo", title=t, heat=float(heat or 0),
                    heat_label=(f"热搜 #{int(rank)}" if rank else "微博热搜"),
                    published_at=str(captured or "")))
                latest = max(latest, str(captured or ""))
    except sqlite3.Error:
        pass
    return out, latest


def _q_external(days: int, want: int) -> list[RefPost]:
    """外部参考源(小红书等) —— 改 `config/reference_sources.py` 接入, 不动代码。"""
    try:
        from config import reference_sources
    except ImportError:
        return []
    cut = local_cutoff(days)
    out: list[RefPost] = []
    for s in getattr(reference_sources, "SOURCES", []) or []:
        if not s.get("enabled") or not s.get("db") or not s.get("sql"):
            continue
        key = s.get("key") or "external"
        try:
            p = Path(s["db"])
            if not p.exists():
                continue
            # 只读 + 可关闭 factory(sqlite 的 with 不 close)
            from sources.redian_source import _Conn

            with sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True,
                                 factory=_Conn) as c:
                n = (s["sql"].count("?") or 0)
                args = (cut,) * n
                for row in c.execute(s["sql"], args).fetchall()[: max(100, want * 20)]:
                    title = _clean_title(str(row[0] or ""))
                    if len(title) < 4:
                        continue
                    heat = float(row[2] or 0) if len(row) > 2 else 0.0
                    out.append(RefPost(
                        platform=key, title=title,
                        author=str(row[1] or "") if len(row) > 1 else "",
                        heat=heat, heat_label=f"热度 {_fmt_heat(heat)}" if heat else key,
                        url=str(row[3] or "") if len(row) > 3 else "",
                        published_at=str(row[4] or "") if len(row) > 4 else ""))
        except Exception as e:  # noqa: BLE001 - 单个外部源出错只跳过
            _log(f"跨平台参考: 外部源 {key} 跳过({e})")
    return out


# ---------------------------------------------------------------- 对外入口
def list_reference(query: str = "", days: int = 14, limit: int = 12,
                   platforms: list[str] | None = None,
                   stale_days: int = 60) -> RefResult:
    """收集各平台同类内容。

    query: 候选标题, 用来筛"同类"; 空 = 各平台最热的几条。
    days:  新鲜窗口; 超出后回退到 stale_days, 并给这批数据打 `stale=True`。
    """
    if not getattr(settings, "reference_enabled", True):
        return RefResult(query=query)
    plats = platforms or [x.strip() for x in
                          (getattr(settings, "reference_platforms", "")
                           or "douyin,bilibili,weibo,xiaohongshu").split(",") if x.strip()]
    limit = max(1, int(limit or 12))
    res = RefResult(query=query)

    for name in plats:
        fresh: list[RefPost] = []
        latest = ""
        try:
            if name == "douyin":
                fresh = _q_douyin(days, PER_PLATFORM)
            elif name == "bilibili":
                fresh = _q_bilibili(days, PER_PLATFORM)
            elif name == "weibo":
                fresh, latest = _q_weibo(days, PER_PLATFORM)
            else:
                fresh = [p for p in _q_external(days, PER_PLATFORM)
                         if p.platform == name]
        except sqlite3.Error as e:
            res.errors.append(f"{name}: {e}")
            _log(f"跨平台参考: {name} 读取失败 {e}")
            continue

        stale = False
        if not fresh and name != "douyin" and stale_days > days:
            # 旧数据兜底: 微博/B站热榜/外部源可能已经停更
            try:
                if name == "bilibili":
                    fresh = _q_bilibili(stale_days, PER_PLATFORM)
                elif name == "weibo":
                    fresh, latest = _q_weibo(stale_days, PER_PLATFORM)
                else:
                    fresh = [p for p in _q_external(stale_days, PER_PLATFORM)
                             if p.platform == name]
                stale = bool(fresh)
            except sqlite3.Error:
                fresh = []

        if not fresh:
            continue
        latest = latest or max((p.published_at or "" for p in fresh), default="")
        picked = [p for p in fresh if relevant(query, p.title)]
        if not picked:
            continue
        # 同一平台内按归一标题去重(实测微博热搜里同一条会出现多次)
        uniq: list[RefPost] = []
        seen: set[str] = set()
        for p in picked:
            k = norm_title(p.title)
            if k and k not in seen:
                seen.add(k)
                uniq.append(p)
        picked = uniq
        picked.sort(key=lambda p: -p.heat)
        for p in picked[:PER_PLATFORM]:
            p.stale = stale
        res.posts.extend(picked[:PER_PLATFORM])
        res.by_platform[name] = len(picked[:PER_PLATFORM])
        res.latest[name] = latest[:10]
        if stale:
            res.stale.add(name)

    # 新鲜优先、热度第二
    res.posts.sort(key=lambda p: (p.stale, -p.heat))
    res.posts = res.posts[:limit]
    return res
