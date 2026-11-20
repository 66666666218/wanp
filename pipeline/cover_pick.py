"""借封面 —— 从**同类高流量文章**借一张现成的微信 CDN 封面。

## 为什么这样做

cookie 路线传不了本地图（`uploadimg2img` 已 404），而 AppSecret 拿不到。
但 mp 文章页里自带 `var msg_cdn_url`，那是一张**现成的微信 CDN 外链**，
`cdn_url0` 直接引用即可，一步上传都不需要。

所以封面策略从"自己生成"改成"优先借"：

1. 原文封面（`art.cover`）；
2. 同资源 / 同类标题文章（`res_key` 相同或标题高度相似）的封面；
3. 本地按**标题**生成（必然和文章对得上，2026-10-26 起 cookie 路线也能上传）。

★ 不再用"正文首图"当封面：它可能是关注横幅/二维码/借来的配图；
★ 不再默认跨类目借封面（`COVER_BORROW_CATEGORY=0`）：实测配出过
  「考研大纲 + 性骚扰教材截图」这种完全对不上的组合。

## 版权与观感边界

这里借的是**同题材资源图/资料截图**，不是把别人的原创插画当自己的作品。
同类高流量封面可能带对方账号的 logo/水印，所以：
  - 只借"同资源/同类标题"的封面，不跨题材；
  - 日志里写明来源文章与阅读数，投草稿前可人工复核；
  - 长期仍建议攒一批自有封面模板轮换。

## 成本

每篇最多抓 4 个候选页（只取封面，不解析正文），结果缓存 1 小时；
抓不到就返回空，绝不阻断出稿。
"""
from __future__ import annotations

import hashlib
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from config.settings import settings
from core.log import log as _log
from core.timeutil import local_cutoff
from sources.mp_fetcher import fetch_cover
from sources.redian_source import Candidate, connect_redian, similar_articles

#: 缓存 (article_id|res_key) → (时间, CoverPick)
#: 后台线程(投放/续期)与请求线程会同时调 best_cover，读写都要加锁。
_CACHE: dict[str, tuple[float, CoverPick]] = {}
_lock = threading.Lock()


@dataclass
class CoverPick:
    url: str = ""
    note: str = ""
    source_article_id: int = 0
    source_title: str = ""
    source_url: str = ""
    read_num: int = 0
    same_resource: bool = False
    sim: float = 0.0

    @property
    def ok(self) -> bool:
        return bool(self.url)


def _urls_for(article_ids: list[int]) -> dict[int, str]:
    ids = [int(x) for x in article_ids if x]
    if not ids:
        return {}
    out: dict[int, str] = {}
    try:
        with connect_redian() as c:
            q = ",".join("?" * len(ids))
            for aid, u in c.execute(
                    f"SELECT id, COALESCE(url,'') FROM wechat_articles WHERE id IN ({q})",
                    tuple(ids)):
                if u and str(u).startswith("http"):
                    out[int(aid)] = str(u)
    except Exception as e:  # noqa: BLE001 - 借封面失败只降级, 不拖垮出稿
        _log(f"  · 取同类文章 URL 失败(封面降级): {e}")
    return out


def candidates(cd: Candidate, days: int = 60, limit: int = 40) -> list[CoverPick]:
    """按"同资源 → 阅读数 → 相似度"列出可借封面的文章（不抓图）。"""
    try:
        peers = similar_articles(cd, days=days, limit=limit)
    except Exception:  # noqa: BLE001
        return []
    if not peers:
        return []
    urls = _urls_for([p.article_id for p in peers])
    out = [CoverPick(source_article_id=p.article_id, source_title=p.title,
                     source_url=urls.get(p.article_id, ""),
                     read_num=int(p.read_num or 0), same_resource=bool(p.same_resource),
                     sim=float(p.sim or 0))
           for p in peers if urls.get(p.article_id)]
    out.sort(key=lambda x: (x.same_resource, x.read_num, x.sim), reverse=True)
    return out


def _category_cover(cd: Candidate, days: int, limit: int,
                    min_read: int) -> CoverPick:
    """同资源/同标题都借不到时的兜底：同类目里阅读数最高的文章封面。

    ★ 这是**跨题材**借用，可能和本文内容完全对应不上（实测把「27考研大纲」
      配成了「大学教材性骚扰案例」截图）。因此默认关闭
      （`COVER_BORROW_CATEGORY=0`），只有显式打开才会走到这里。
    内容红线的标题直接排除（不借影视/文档搬运的封面）。
    """
    try:
        from pipeline import decider, filters

        cat = decider.category(cd.title)
        if cat == decider.CAT_OTHER:
            return CoverPick()
        cut = local_cutoff(days)
        with connect_redian() as c:
            rows = c.execute(
                "SELECT id, COALESCE(title,''), COALESCE(url,''), COALESCE(read_num,0) "
                "FROM wechat_articles WHERE created_at >= ? AND COALESCE(read_num,0) >= ? "
                "AND id <> ? AND TRIM(COALESCE(title,''))<>'' "
                "ORDER BY COALESCE(read_num,0) DESC LIMIT 300",
                (cut, int(min_read or 1), int(cd.article_id))).fetchall()
    except Exception as e:  # noqa: BLE001
        _log(f"  · 同类目封面兜底失败: {e}")
        return CoverPick()

    picked: list[tuple[int, str, str, int]] = []
    for aid, title, url, read in rows:
        if not url or not str(url).startswith("http"):
            continue
        if filters.blocked_reason(title):
            continue
        if decider.category(title) != cat:
            continue
        picked.append((int(aid), str(title), str(url), int(read or 0)))
        if len(picked) >= max(1, limit):
            break

    for aid, title, url, read in picked:
        cover = fetch_cover(url)
        if not cover:
            continue
        return CoverPick(
            url=cover, source_article_id=aid, source_title=title,
            source_url=url, read_num=read,
            note=(f"借自同类目高阅读文章 #{aid}(阅读 {read})"
                  f"「{title[:24]}」（跨题材，请复核）"))
    return CoverPick()


def best_cover(cd: Candidate, days: int = 60, limit: int = 4,
               min_read: int = 100, ttl: int = 3600,
               allow_category: bool | None = None) -> CoverPick:
    """挑一张可用的 CDN 封面；没有就返回空 CoverPick。"""
    key = f"{cd.article_id}|{cd.res_key}"
    with _lock:
        hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]

    cands = candidates(cd, days=days)

    # 高流量同类优先；没有阅读数时再退回全部同类（最多 limit 篇，避免无谓请求）
    high_th = max(1, int(min_read or 1))
    high = [c for c in cands if c.read_num >= high_th]
    low = [c for c in cands if c.read_num < high_th]
    picks = (high + low)[:max(0, limit)]

    urls = _urls_for([c.source_article_id for c in picks])
    for c in picks:
        u = c.source_url or urls.get(c.source_article_id)
        if not u:
            continue
        cover = fetch_cover(u)
        if not cover:
            continue
        c.url = cover
        if c.same_resource:
            c.note = f"借自同资源文章 #{c.source_article_id}"
        elif c.read_num >= high_th:
            c.note = (f"借自同类高阅读文章 #{c.source_article_id}"
                      f"(阅读 {c.read_num})「{c.source_title[:24]}」")
        elif c.read_num:
            c.note = (f"借自同类文章 #{c.source_article_id}"
                      f"(阅读 {c.read_num})「{c.source_title[:24]}」")
        else:
            c.note = f"借自同类文章 #{c.source_article_id}「{c.source_title[:24]}」"
        with _lock:
            _CACHE[key] = (time.time(), c)
        return c

    # 同类/同资源都没有可用封面 → 同类目高阅读兜底（可在 .env 关掉）
    use_cat = (settings.cover_borrow_category if allow_category is None
               else bool(allow_category))
    if use_cat:
        c = _category_cover(cd, settings.cover_borrow_category_days, limit, high_th)
        if c.ok:
            with _lock:
                _CACHE[key] = (time.time(), c)
            return c

    # 抓不到就缓存 10 分钟，别每次出稿都重复试同一批
    with _lock:
        _CACHE[key] = (time.time() + ttl - 600, CoverPick())
    return CoverPick()


def clear_cache() -> None:
    with _lock:
        _CACHE.clear()


def origin_cover(candidate_url: str) -> str:
    """原文封面（给测试/CLI 用）。"""
    return fetch_cover(candidate_url) if candidate_url else ""


def _short_subtitle(text: str, limit: int = 22) -> str:
    """副标题截断：优先断在标点，其次加省略号，避免把句子拦腰砍断。"""
    s = (text or "").strip()
    if not s:
        return ""
    m = re.search(r"[，。；！？、,.;!?]", s[:limit + 1])
    if m and m.start() >= 6:
        return s[:m.start()]
    return s[:limit].rstrip() + "…" if len(s) > limit else s


def make_cover_file(title: str, subtitle: str = "", key: str = "") -> str:
    """按**标题**生成本地 2.35:1 封面，返回文件路径（失败返回空串）。

    这是"最后一道兜底"，也是唯一**必然和文章对得上**的来源：封面上的字
    就是这篇文章的标题，不存在借错题材的可能。调用方拿到本地路径后，
    由投放层（dispatch._cover_url）负责上传到微信 CDN。
    """
    t = (title or "").strip()
    if not t:
        return ""
    from core.cover import make_cover

    digest = key or hashlib.sha1(f"{t}|{subtitle}".encode()).hexdigest()[:16]
    p = Path("outputs/_covers") / digest / "cover.jpg"
    try:
        return make_cover(t, p, _short_subtitle(subtitle))
    except Exception as e:  # noqa: BLE001 - 生成失败只降级为无封面
        _log(f"  · 按标题生成封面失败: {e}")
        return ""


def cover_for_task(row, force_borrow: bool = False) -> CoverPick:
    """给**已经出稿/已投草稿**的历史成稿补封面。

    只返回**能和正文对应上**的封面，顺序：
      0. 出稿时落库的 `cover_url`（最可信，投放直接复用）；
      1. 出稿时按标题生成的本地封面 `<stem>_cover.jpg`；
      2. 原文章封面（`fetch_cover(src_url)` 取 mp 页的 `msg_cdn_url`）；
      3. 同资源 / 高相似文章的封面（不含跨类目兜底）；
      4. 按标题现生成一张品牌封面（本地路径，投放时上传）。

    ★ 不再从成品 HTML 里抠"正文首图"当封面。实测首图经常是：
      别的号的关注横幅（"长按识别关注 因设计·而美丽"）、网盘二维码截图、
      或原文无图时从别处借来的配图 —— 三种都和本文对不上。
    `force_borrow=True` 时跳过本地生成封面（正文图曾被微信 420001 拒绝时用），
    但仍会用落库封面/原文章封面/同资源封面。
    """
    def g(k: str, default: str = "") -> str:
        try:
            return str(row[k] or default)
        except Exception:  # noqa: BLE001
            return default

    # 0) 出稿时定稿的封面
    stored = g("cover_url").strip()
    if stored:
        return CoverPick(url=stored, note="出稿封面")

    title = g("new_title") or g("src_title")
    html_path = g("html_path")

    # 1) 出稿时按标题生成的本地封面（和标题一一对应）
    if not force_borrow and html_path:
        try:
            p = Path(html_path)
            cp = p.with_name(p.stem + "_cover.jpg")
            if cp.is_file():
                return CoverPick(url=str(cp), note="本地生成封面")
        except Exception:  # noqa: BLE001
            pass

    # 2) 原文章封面 —— 原文自己的封面，题材天然一致
    src_url = g("src_url")
    if src_url:
        u = fetch_cover(src_url)
        if u:
            return CoverPick(url=u, note="原文章封面")

    # 3) 同资源 / 高相似文章封面（best_cover 不再跨类目兜底）
    links = [x for x in g("my_links").replace(",", " ").split()
             if x.startswith(("http://", "https://"))]
    cd = Candidate(
        article_id=int(g("article_id", "0") or 0),
        title=g("src_title"),
        url=src_url,
        author=g("src_author"),
        content="",
        publish_at="",
        pan_urls=[],
        my_pan_urls=links,
        res_key=g("res_key"),
    )
    picked = best_cover(cd, allow_category=False)
    if picked.ok:
        return picked

    # 4) 按标题现生成 —— 内容必然对得上
    cp = make_cover_file(title, g("digest"))
    return CoverPick(url=cp, note="按标题生成封面") if cp else CoverPick()
