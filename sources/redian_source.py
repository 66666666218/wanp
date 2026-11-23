"""redian 数据源(只读)

从 redian 的 SQLite 取公众号选题。redian 已完成的活:
  - 公众号监听(21+ 对标号): 标题 / 正文摘要 / 阅读数 / 趋势标记
  - 网盘链接识别 + 转存 + 生成我方链接 → `wechat_articles.my_pan_urls`

本项目直接吃这份成果, 不重复采集。

★ 这里**只读 SQLite, 一个网络请求都不发**。
  早期注释写过"微信读书 cover", 是错的: 实测 `PRAGMA table_info(wechat_articles)`
  一共 26 列(见下), 里面没有任何封面/图片字段, redian 也不提供 cover。
"""
from __future__ import annotations

import re
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from config.settings import settings
from core.log import log as _log
from core.timeutil import local_cutoff


@dataclass
class Candidate:
    article_id: int
    title: str
    url: str
    author: str
    content: str
    publish_at: str
    pan_urls: list[str]
    my_pan_urls: list[str]
    read_num: int = 0
    trend_flag: str = ""
    quality: int = 0
    score: float = 0.0
    benchmark_id: int = 0
    pushed_at: str = ""
    created_at: str = ""
    repost: int = 0        # 同一标题被多少个不同对标号发过
    res_key: str = ""      # 资源身份(盘链 share id) —— 判断"是不是同一个资源"最可靠
    res_repost: int = 0    # 有多少篇文章引用同一个资源(供给侧验证强度)
    peer_read: int = 0     # 同标题/同资源里**最高**的一篇阅读数(自己 read_num=0 时的旁证)
    origin: str = "redian"  # 这条候选从哪个数据源来的(redian / 接入的其它项目)

    @property
    def swapped(self) -> bool:
        return bool(self.my_pan_urls)


_TITLE_NOISE = re.compile(r"[\s\u3000【】\[\]（）()《》<>「」『』|｜·、,，。.！!？?~～\-—_*#&%+：:；;\"'“”‘’/\\]+")


def norm_title(t: str) -> str:
    """标题归一: 同一个资源常被不同号用略微不同的标题反复发,
    归一后才能判断"是不是同一个资源"。"""
    return _TITLE_NOISE.sub("", (t or "")).lower()


_SHARE_RE = re.compile(r"/s/([A-Za-z0-9_\-]+)")


def resource_key(url: str) -> str:
    """把一个网盘链接归一成"资源身份"。

    同一资源会被多个号用不同标题反复发, 标题归一不可靠(实测标点/数字差异很多);
    但盘链的 share id 是唯一且稳定的 —— 实测同一个 share id 最多被 31 篇文章引用。

    ★ 这不是**稳定**的资源身份, 而且失真有两个方向, 都已在 2026-11-23 实测量化:

      1. **碎片化(1 资源 N 个 id)**: 同一份货被不同对标号各自转存, 生成各自的
         share id。「麦穗与羊」在对标侧散成 24 个 id、「高性价比人生指南」69 个。
         原本担心的后果(冷却失效 + 「每资源每天最多几个号」被绕过)经实测**不成立**:
         该上限 11-15 上线后, 11-19 起逐日严格 <=8 个号、11-21 起降到 1-2 个号,
         按族合并(union-find)后近 24h 资源数只从 87 降到 81、14 天从 99 降到 93,
         收益 <1%。所以**不做**族合并, 见 doc/资源身份失真与爆款豁免-2026-11-23.md。

      2. **过聚合(1 个 id N 个题材)**: 对标号会把当天多篇互不相关的文章塞进**同一个**
         网盘链接。实测 `045ea3668d67` 一个 id 下挂着黄仁勋 / 韦东奕 / 丁薛祥 /
         考研准考证 / 「最难考的双非top5」等 9 个题材。这个方向的危害是确凿的:
         按 share id 取最高阅读会把热门那篇的阅读数借给所有题材 → `peer_read`
         虚高 → 误获爆款豁免 → 14 天冷却整体作废(近 14 天实测 15 条)。
         已在 `read_maps()` 里剔除聚合盘链, 见那里与 `_AGG_MIN_TITLES`。
    """
    u = (url or "").strip().lower()
    m = _SHARE_RE.search(u)
    return m.group(1) if m else u


_RES_CACHE: dict[str, tuple[float, dict[str, str], dict[str, int]]] = {}


_READ_CACHE: dict[str, tuple[float, dict[str, int], dict[str, int]]] = {}

#: 同一个 share id 挂了多少个**不同归一标题**就算"聚合盘链"。
#: 见 `read_maps` 的说明: 对标号会把当天多篇互不相关的文章塞进同一个网盘链接,
#: 这时该 id 的阅读数不能当成任一具体题材的旁证。实测阈值 3 时 9 个高阅读
#: 聚合链全部被剔除, 而真·同资源多标题(最多 2 个标题)零误伤。
_AGG_MIN_TITLES = 3

#: 本模块 4 份进程内缓存（资源/阅读/封面/转发/同行）共用一把锁：
#: 后台投放线程与请求线程都会并发重建，它们都只做字典读写、不持锁做 IO。
_lock = threading.Lock()


def read_maps(days: int = 90, ttl: int = 300) -> tuple[dict[str, int], dict[str, int]]:
    """同标题 / 同资源里各自**最高**的阅读数。

    为什么需要: 候选自己的 `read_num` 经常是 0(采集时机/采样缺失), 但同一个
    资源/标题在别的号上可能已经跑出 1863 阅读 —— 这是"这个题材能跑"的直接证据。
    以前 `_f_bench` 只读候选自己的 read_num, 这种证据完全没被用上。

    ★ 同资源口径**必须剔除聚合盘链**(2026-11-23 归因)。
      对标号常常把当天所有文章塞进**同一个网盘链接**里, 于是这个 share id 下面
      挂着十几个互不相关的题材。实测 `045ea3668d67` 同时挂着黄仁勋、
      「最难考的双非top5」、韦东奕、丁薛祥……, 而其中黄仁勋那篇阅读 1951 ——
      只要按 share id 取 max, 后面每一篇引用该链接的稿都会拿到 1951 的旁证,
      从而满足 `BURST_READ` 拿到爆款豁免, 14 天同资源冷却被整体作废。
      实测近 14 天有 15 条稿是**仅凭**这种聚合链够到爆款门槛的, 同标题自己
      一篇都没跑起来。

      判据: 同一个 share id 在 `wechat_articles.pan_urls` 里挂了
      >= `_AGG_MIN_TITLES` 个**不同归一标题**就算聚合。实测按 >=3 剔除,
      9 个高阅读聚合链全部落网、17 个真·同资源多标题链零误伤
      (其中阅读 1863 的「刺绣打字机」有两个标题, 属于正常的多标题重复发)。
    """
    import time as _t

    with _lock:
        hit = _READ_CACHE.get("m")
    if hit and _t.time() - hit[0] < ttl:
        return hit[1], hit[2]

    by_title: dict[str, int] = {}
    by_res: dict[str, int] = {}
    res_titles: dict[str, set[str]] = {}
    cut = local_cutoff(days)
    try:
        with connect_redian() as c:
            for title, pan, read in c.execute(
                    "SELECT COALESCE(title,''), COALESCE(pan_urls,''), COALESCE(read_num,0) "
                    "FROM wechat_articles WHERE created_at >= ? AND COALESCE(read_num,0) > 0",
                    (cut,)):
                r = int(read or 0)
                nt = norm_title(title)
                if nt:
                    by_title[nt] = max(by_title.get(nt, 0), r)
                parts = _split(pan)
                if parts:
                    rk = resource_key(parts[0])
                    if rk:
                        by_res[rk] = max(by_res.get(rk, 0), r)
                        if nt:
                            res_titles.setdefault(rk, set()).add(nt)
    except (sqlite3.Error, OSError) as e:
        # ★ 必须连 OSError 一起兜住: `connect_redian` 在库文件不存在时抛的是
        #   FileNotFoundError(OSError 子类), 不是 sqlite3.Error。只捕获后者会让
        #   "redian 被挪走"这种情况把异常一路弹到决策主流程。旁证缺失是**可接受**的
        #   (退化成没有 peer_read), 不能让整轮决策失败。
        _log(f"读同题/同资源阅读数失败: {e}")
        return {}, {}

    # 聚合盘链: 一篇链接横跨多个题材, 它的阅读数不能借给任何一个具体题材。
    agg = [k for k, ts in res_titles.items() if len(ts) >= _AGG_MIN_TITLES]
    if agg:
        for k in agg:
            by_res.pop(k, None)
        _log(f"  · 同资源旁证剔除 {len(agg)} 个聚合盘链"
             f"(一个链接挂 >={_AGG_MIN_TITLES} 个不同标题)")

    with _lock:
        _READ_CACHE["m"] = (_t.time(), by_title, by_res)
    return by_title, by_res


def clear_read_cache() -> None:
    with _lock:
        _READ_CACHE.clear()


def resource_map(ttl: int = 300) -> tuple[dict[int, str], dict[str, int]]:
    """返回 (article_id → 资源key, 资源key → 引用它的文章数)。

    第二个 map 就是供给侧验证强度: 一个资源被 31 篇文章引用, 说明全网都在发,
    这个选题一定跑得动; 只被 1 篇提到则可能是孤例。
    """
    import time as _t

    with _lock:
        hit = _RES_CACHE.get("m")
    if hit and _t.time() - hit[0] < ttl:
        return hit[1], hit[2]

    per_article: dict[int, str] = {}
    count: dict[str, int] = {}
    try:
        with connect_redian() as c:
            rows = c.execute("SELECT article_id, pan_url FROM wechat_pan_links").fetchall()
    except Exception:  # noqa: BLE001
        return {}, {}
    seen_article: set[int] = set()
    for aid, u in rows:
        k = resource_key(u)
        if not k:
            continue
        if aid not in seen_article:
            seen_article.add(aid)
            per_article[aid] = k
        count[k] = count.get(k, 0) + 1
    with _lock:
        _RES_CACHE["m"] = (_t.time(), per_article, count)
    return per_article, count


_COVER_CACHE: dict[str, tuple[float, str]] = {}


def sibling_cover(article_id: int, res_key: str = "", limit: int = 3,
                  ttl: int = 3600) -> str:
    """自己那篇原文没封面时, 从**同资源(同一个盘链)的其它文章**借一张。

    ★ 为什么必须走这一步: redian 的 `wechat_articles` 表 26 列里**一个图片列都没有**,
      它存的是正文摘要纯文本, 抠不出封面。而 mp 文章页里自带 `var msg_cdn_url`,
      实时抓一下就能拿到 —— 那是**现成的微信 CDN 外链**, `_cover_url()` 见到
      http(s) 会原样使用, **一次上传都不需要**, 正好绕开已 404 的上传端点。

    ★ 实测依据: 同一个资源常被十几个对标号反复发, 封面多数是同一张
      (高中数学公式资源 → 不同号的文章 `msg_cdn_url` 完全一致)。

    ★ 版权边界(重要): 这里借的是**同题材通用素材图**(资料封面/工具截图),
      不是他人原创插画/设计作品。长期做法应当攒一批自有封面模板轮换 ——
      素材是同质资源的标配门面图, 但把别人的原创插画直接端走是另一回事。
    """
    import time as _t

    key = f"{article_id}|{res_key}"
    with _lock:
        hit = _COVER_CACHE.get(key)
    if hit and _t.time() - hit[0] < ttl:
        return hit[1]

    per_article, _ = resource_map()
    rk = res_key or per_article.get(article_id) or ""
    if not rk:
        return ""

    others = sorted((aid for aid, k in per_article.items()
                     if k == rk and aid != article_id), reverse=True)[:limit]
    if not others:
        return ""

    urls: list[tuple[int, str]] = []
    try:
        with connect_redian() as c:
            q = ",".join("?" * len(others))
            for aid, u in c.execute(
                    f"SELECT id, url FROM wechat_articles WHERE id IN ({q})",
                    tuple(others)):
                if u and str(u).startswith("http"):
                    urls.append((int(aid), str(u)))
    except Exception as e:  # noqa: BLE001
        _log(f"  ! 取同资源文章失败(封面降级为空): {e}")
        return ""

    from sources.mp_fetcher import fetch_article
    for aid, u in urls:
        try:
            a = fetch_article(u, use_cache=True)
        except Exception:  # noqa: BLE001
            continue
        if a.cover:
            _log(f"  · 封面借自同资源文章 #{aid}(原文 #{article_id} 无可用图)")
            with _lock:
                _COVER_CACHE[key] = (_t.time(), a.cover)
            return a.cover

    with _lock:
        _COVER_CACHE[key] = (_t.time(), "")
    return ""


_REPOST_CACHE: dict[str, tuple[float, dict[str, int]]] = {}


def title_repost_map(days: int = 30, ttl: int = 300) -> dict[str, int]:
    """标题 → 有多少个**不同对标号**发过同一标题。

    ★ 这是本项目最有价值的供给侧信号: 一个资源被 16 个号反复发,
      说明它在业内已经被验证过"跑得动"; 只被 1 个号发过则可能是孤例。
      同时它也提示重复风险 —— 归一后的标题用于冷却判断。
    """
    import time as _t

    with _lock:
        hit = _REPOST_CACHE.get("m")
    if hit and _t.time() - hit[0] < ttl:
        return hit[1]

    sql = ("SELECT title, COALESCE(NULLIF(benchmark_id,0),0), COALESCE(author,''), "
           "COALESCE(url,'') FROM wechat_articles WHERE 1=1")
    params: list = []
    if days > 0:
        sql += " AND (created_at >= ? OR created_at IS NULL)"
        params.append(local_cutoff(days))

    # ★ 必须在 Python 侧按**归一标题**聚合: 同一资源换号重发时标题的标点/全角
    #   符号常有差异, 直接 SQL GROUP BY title 会把它们当成不同标题(实测几乎全是 1)。
    buckets: dict[str, set[str]] = {}
    try:
        with connect_redian() as c:
            for title, bm, author, url in c.execute(sql, params):
                k = norm_title(title)
                if not k:
                    continue
                ident = f"bm{bm}" if bm else (author or url or f"u{len(buckets)}")
                buckets.setdefault(k, set()).add(ident)
    except Exception:  # noqa: BLE001
        return {}
    m = {k: len(v) for k, v in buckets.items()}
    with _lock:
        _REPOST_CACHE["m"] = (_t.time(), m)
    return m


# "这一行的 my_pan_urls 是一条能用的链接" —— SQL 层判据。
# ★ 不能用 `TRIM(my_pan_urls) <> ''`: redian 里有 57 行存的是
#   "⚠️源分享已被封(41031),未转存" 这类报错文本。它们 truthy 但不是链接, 于是
#   "已换链"被算多、"待转存"被算少, 体检数字看着正常其实骗人; 更糟的是这些行
#   会挤占候选窗口(limit*3), 把真正能发的稿子挤出去。
SWAPPED_SQL = (
    "TRIM(COALESCE(my_pan_urls,'')) <> '' "
    "AND my_pan_urls NOT LIKE '%⚠%' "
    "AND (my_pan_urls LIKE '%://%' OR my_pan_urls LIKE '%pan.%' "
    "OR my_pan_urls LIKE '%lanzou%' OR my_pan_urls LIKE '%123pan%')"
)


def _split(raw: str) -> list[str]:
    if not raw:
        return []
    return [x.strip() for x in raw.replace("\r", "\n").split("\n") if x.strip()]


def _split_links(raw: str) -> list[str]:
    """解析我方盘链列 —— **只保留真正是网盘链接的行**。

    ★ redian 实测有 23 条 my_pan_urls 存的是报错文本:
          "⚠️源分享已被封(41031),未转存"
      按旧实现 `_split` 原样收下, 于是:
        1. `if not cd.my_pan_urls` 判不出来 → 决策层不拦截, 白花 token 洗稿;
        2. 换链时把它当替换目标 → 别人的链接被换成一段报错文字, 整篇稿废掉;
        3. 只有最后投放审计才炸, 而那时稿子已经挑好了。
      所以在数据入口就把它滤掉: 没有可用链接 = 没有链接。
    """
    from core.constants import is_pan_url

    return [u for u in _split(raw) if is_pan_url(u)]


class _Conn(sqlite3.Connection):
    """`with connect_redian() as c:` 结束时**真的关闭连接**。

    ★ 这是个很容易踩的坑: sqlite3.Connection 的上下文管理器只负责提交/回滚事务,
      **不会关闭连接**。全部 7 处调用点都写成 `with connect_redian() as c:`,
      于是每次查询都漏一个文件和句柄, 一直留到 GC。
      实测后果: Windows 下临时库文件删不掉(WinError 32), 服务长跑会累积句柄。
    """

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self.commit()
            else:
                self.rollback()
        finally:
            self.close()
        return False


def connect_redian() -> sqlite3.Connection:
    """打开 redian 库 —— **只读**, 且没有可写的开关。

    ★ 为什么连参数都不留: 本项目对 redian 是**只读**的(铁律之一)。
      留一个 `readonly=False` 的口子, 就等于把这条铁律交给"调用方记得传对参数" ——
      只要有一处忘了(或为了图省事想直接修数), 就会写进别人的库, 而且 redian
      是另一个项目在写, 两边同时写还会互相锁死。
      实测 20 处调用点全是只读的, 所以直接焊死: 想写就没有这个 API。
    """
    p = Path(settings.redian_db)
    if not p.exists():
        raise FileNotFoundError(f"redian 数据库不存在: {p}")
    uri = f"file:{p.as_posix()}?mode=ro"
    return sqlite3.connect(uri, uri=True, factory=_Conn)


def traffic_map(article_ids: list[int] | set[int]) -> dict[int, int]:
    """从 `wechat_traffic_samples` 取每篇最新的阅读数。

    ★ 这张表是**对标因子失效的根**：wechat_articles.read_num 近 7 天候选里
      100% 为 0, 而这个采样表目前是 0 行 —— redian 的采样任务没在跑。
      以前完全没用过它, 于是"是不是有人已经用这篇跑出量了"这个问题**永远无解**,
      对标因子只能按低置信度降权(详见 pipeline/decider._f_bench)。

      接进来之后: 表有数据 → 对标因子自动升到满置信度; 表还是空的 → 和以前一样,
      没有任何副作用。把根接上, 而不是只能等着改进算法。
    """
    ids = sorted({int(i) for i in article_ids if str(i).lstrip("-").isdigit()})
    if not ids:
        return {}
    out: dict[int, int] = {}
    step = 800
    try:
        with connect_redian() as c:
            for i in range(0, len(ids), step):
                chunk = ids[i:i + step]
                q = (f"SELECT article_id, MAX(read_num) FROM wechat_traffic_samples "
                     f"WHERE article_id IN ({','.join('?' * len(chunk))}) GROUP BY article_id")
                for aid, n in c.execute(q, chunk):
                    try:
                        v = int(n or 0)
                    except (TypeError, ValueError):
                        continue
                    if v > 0:
                        out[int(aid)] = v
    except sqlite3.Error as e:
        _log(f"读 wechat_traffic_samples 失败(不影响本篇): {e}")
    return out


def benchmark_map() -> dict[int, dict]:
    """监控的**对标号**档案: id → {name, active, last_item_at}。

    以前只知道有个 benchmark_id, 不知道这些号是谁、还活不活。有了它:
      - 对标时能说清"哪几个号在发", 而不是"2 个对标号在发";
      - 供给热度能区分"活跃号在发"还是"死号在发" —— 一个半年不更新的号在发某个资源,
        说明不了市场热度。
    """
    out: dict[int, dict] = {}
    try:
        with connect_redian() as c:
            for bid, nick, active, last in c.execute(
                "SELECT id, COALESCE(nickname,''), COALESCE(active,0), "
                "COALESCE(last_item_at,'') FROM wechat_benchmarks"
            ):
                out[int(bid)] = {"name": nick or f"号{bid}", "active": bool(active),
                                 "last_item_at": str(last or "")}
    except sqlite3.Error as e:
        _log(f"读 wechat_benchmarks 失败: {e}")
    return out


def radar(limit: int = 12, days: int = 14) -> list[dict]:
    """选题雷达: redian 已经发现、但**还没进文章库**的高价值线索。

    来源 `wechat_candidates` —— redian 用关键词扫描微信公众号时挖到, 并且它自己的
    LLM 已经在 term 里打了标签(`LLM:资源号(高)`)。以前这张表完全没用上。

    ★ 为什么不当候选池成员: 这些条目**一条都没有盘链**(实测 110 条里 0 条有 url/
      pan_urls), 拿去洗稿变现力是 0, 投出去等于白写。它们的正确用法是**供给信号**:
      "某个东西在被一批号密集发" —— 告诉你该去盯哪个资源, 而不是直接出稿。
    """
    cut = "" if days <= 0 else local_cutoff(days)
    rows: dict[str, dict] = {}
    try:
        with connect_redian() as c:
            for title, term, name, ts in c.execute(
                "SELECT title, COALESCE(term,''), COALESCE(name,''), COALESCE(title_ts,'') "
                "FROM wechat_candidates "
                "WHERE term LIKE '%资源号%' AND (? = '' OR discovered_at >= ?) "
                "ORDER BY discovered_at DESC LIMIT 400", (cut, cut)
            ):
                # term 形如 "剪映模板|LLM:资源号(高)" —— 取 | 前才是真正的资源名
                key = (term or "").split("|")[0].strip() or (title or "")[:20]
                if not key:
                    continue
                r = rows.setdefault(key, {"term": key, "n": 0, "accounts": set(),
                                          "titles": set(), "latest": ""})
                r["n"] += 1
                if name:
                    r["accounts"].add(name)
                if title:
                    r["titles"].add(title[:40])
                if ts and str(ts) > r["latest"]:
                    r["latest"] = str(ts)[:10]
    except sqlite3.Error as e:
        _log(f"读 wechat_candidates 失败: {e}")
        return []
    out = []
    for r in rows.values():
        try:
            age = (datetime.now() - datetime.strptime(r["latest"], "%Y-%m-%d")).days if r["latest"] else 9999
        except ValueError:
            age = 9999
        out.append({"term": r["term"], "n_titles": len(r["titles"]),
                    "n_accounts": len(r["accounts"]), "latest": r["latest"],
                    "age_days": age})
    # ★ 先按新鲜度分批, 再按热度: "百度网盘资源" 这种词历史上有 12 个号发过,
    #   但最新一条是 2021 年 —— 排在最前面会把人引去做一个五年前的冷题材。
    fresh = [x for x in out if x["age_days"] <= 30]
    stale = [x for x in out if x["age_days"] > 30]
    def hot(x):
        return -(x["n_accounts"] * 10 + x["n_titles"])
    fresh.sort(key=hot)
    stale.sort(key=hot)
    return (fresh + stale)[:limit]


def list_candidates(
    days: int = 7,
    only_swapped: bool = True,
    keyword: str = "",
    min_read: int = 0,
    limit: int = 30,
    exclude_ids: set[int] | None = None,
    dedupe_title: bool = False,
) -> list[Candidate]:
    """拉取候选文章并按"值得洗"程度打分排序。"""
    # 发行版默认走云端候选池：用户电脑不需要 redian 库。
    # 云端失败直接抛错，不偷偷退回本地旧数据 —— 否则会拿过期/空库出低质量稿。
    if getattr(settings, "cloud_candidates", False):
        from core import cloud_license

        items = cloud_license.candidates(
            days=min(int(days or 7), 30), limit=min(int(limit or 30), 50),
            keyword=keyword, min_read=min_read, exclude_ids=exclude_ids)
        if items is not None:
            return [Candidate(
                article_id=int(x.get("article_id") or 0),
                title=str(x.get("title") or ""),
                url=str(x.get("url") or ""),
                author=str(x.get("author") or ""),
                content=str(x.get("content") or ""),
                publish_at=str(x.get("publish_at") or ""),
                pan_urls=list(x.get("pan_urls") or []),
                my_pan_urls=list(x.get("my_pan_urls") or []),
                read_num=int(x.get("read_num") or 0),
                trend_flag=str(x.get("trend_flag") or ""),
                quality=int(x.get("quality") or 0),
                score=float(x.get("score") or 0),
                benchmark_id=int(x.get("benchmark_id") or 0),
                pushed_at=str(x.get("pushed_at") or ""),
                created_at=str(x.get("created_at") or ""),
                repost=int(x.get("repost") or 0),
                res_key=str(x.get("res_key") or ""),
                res_repost=int(x.get("res_repost") or 0),
                peer_read=int(x.get("peer_read") or 0),
                origin=str(x.get("origin") or "redian"),
            ) for x in items]

    exclude_ids = exclude_ids or set()
    sql = """
        SELECT id, title, url, author, content, publish_at, pan_urls, my_pan_urls,
               COALESCE(read_num,0), COALESCE(trend_flag,''), COALESCE(quality,0), created_at,
               COALESCE(benchmark_id,0), COALESCE(pushed_at,'')
        FROM wechat_articles
        WHERE 1=1
    """
    params: list = []
    if days > 0:
        sql += " AND (created_at >= ? OR created_at IS NULL)"
        params.append(local_cutoff(days))
    if only_swapped:
        # 用 SWAPPED_SQL 而不是 `TRIM<>''`: 后者会把 "⚠️源分享已被封" 这类行也当候选,
        # 它们注定发不出去, 却会占满 limit 窗口, 把真正能发的稿子挤出去
        sql += " AND " + SWAPPED_SQL
    if keyword:
        sql += " AND (title LIKE ? OR content LIKE ?)"
        params += [f"%{keyword}%", f"%{keyword}%"]
    if min_read:
        sql += " AND COALESCE(read_num,0) >= ?"
        params.append(min_read)

    # ★ 已处理的必须在 SQL 层排除。
    # 旧实现是"先 LIMIT 一小窗口、再在 Python 里过滤", 于是只要最新的几篇都洗过,
    # 整个窗口被已处理项占满 → 调度永远取不到新文章(实测: 库里 48 篇未处理却报"无新候选")。
    if exclude_ids:
        ids = sorted(exclude_ids)[:900]      # sqlite 参数上限 999, 留余量
        sql += f" AND id NOT IN ({','.join('?' * len(ids))})"
        params.extend(ids)

    sql += " ORDER BY created_at DESC LIMIT ?"
    params.append(limit * 3)

    with connect_redian() as c:
        rows = c.execute(sql, params).fetchall()

    out: list[Candidate] = []
    repost = title_repost_map(days=days) if days > 0 else {}
    per_article, res_count = resource_map()
    try:
        read_by_title, read_by_res = read_maps()
    except Exception:  # noqa: BLE001 - 旁证缺失不该影响候选
        read_by_title, read_by_res = {}, {}
    for r in rows:
        if r[0] in exclude_ids:              # NOT IN 被截断时的兜底过滤
            continue
        cd = Candidate(
            article_id=r[0],
            title=r[1] or "",
            url=r[2] or "",
            author=r[3] or "",
            content=r[4] or "",
            publish_at=r[5] or "",
            pan_urls=_split(r[6]),
            my_pan_urls=_split_links(r[7]),
            read_num=r[8],
            trend_flag=r[9],
            quality=r[10],
            created_at=r[11] or "",
            benchmark_id=r[12],
            pushed_at=r[13],
        )
        cd.score = _score(cd)
        cd.repost = repost.get(norm_title(cd.title), 0)
        cd.res_key = per_article.get(cd.article_id) or (
            resource_key(cd.pan_urls[0]) if cd.pan_urls else "")
        cd.res_repost = res_count.get(cd.res_key, 0) if cd.res_key else 0
        cd.peer_read = max(read_by_title.get(norm_title(cd.title), 0),
                           read_by_res.get(cd.res_key, 0) if cd.res_key else 0)
        out.append(cd)

    # ★ 用 wechat_traffic_samples 回填阅读数。
    #   wechat_articles.read_num 在近期候选里基本是 0, 而这个采样表才是真正的数据源。
    #   只对缺失的回填(已有的不动), 表为空时这里直接返回空 dict, 零副作用。
    if any(c.read_num == 0 for c in out):
        try:
            tm = traffic_map([c.article_id for c in out])
        except Exception:  # noqa: BLE001
            tm = {}
        if tm:
            hit = 0
            for c in out:
                v = tm.get(c.article_id)
                if v and not c.read_num:
                    c.read_num = v
                    hit += 1
            _log(f"  · 从 redian 阅读采样补齐 {hit} 篇阅读数")

    out.sort(key=lambda x: -x.score)

    # 同一资源的文章会被多个对标号反复发(实测 2077 篇里只有 1279 个不同标题,
    # 最多一个标题被 16 个号发过)。不去重就是拿同一资源重复消耗洗稿预算。
    if dedupe_title:
        # 优先按**资源身份**去重(盘链 share id), 没有盘链的退回标题归一。
        # 实测 2077 篇只对应 1044 个资源, 不去重等于重复消耗洗稿预算。
        seen: set[str] = set()
        uniq: list[Candidate] = []
        for c in out:
            k = f"r:{c.res_key}" if c.res_key else f"t:{norm_title(c.title)}"
            if k in seen:
                continue
            seen.add(k)
            uniq.append(c)
        out = uniq

    return out[:limit]


def my_pan_links(article_id: int) -> list[str]:
    """按 article_id 取我方网盘链接(用于给历史成稿回填投放白名单)。

    只回**真正是链接**的条目 —— 报错文本("⚠️源分享已被封")当白名单用会导致
    审计反向失效: 白名单里放一条垃圾, 真正属于我们的链接反而被当成"别人的"。
    """
    try:
        with connect_redian() as c:
            r = c.execute("SELECT my_pan_urls FROM wechat_articles WHERE id=?",
                          (article_id,)).fetchone()
    except Exception:  # noqa: BLE001
        return []
    return _split_links(r[0]) if r else []


def counts(days: int = 90) -> dict[str, int]:
    """数据源规模: 已换链 / 未换链(待转存) / 合计。

    ★ 不能用 list_candidates(only_swapped=True) 反推换链数——它本来就只返回已换链的,
      于是"候选数"和"换链数"永远相等, 首页看起来像两个指标其实是同一个数。
    """
    sql = ("SELECT (" + SWAPPED_SQL + ") AS sw, COUNT(*) FROM wechat_articles WHERE 1=1")
    params: list = []
    if days > 0:
        sql += " AND (created_at >= ? OR created_at IS NULL)"
        params.append(local_cutoff(days))
    sql += " GROUP BY sw"
    try:
        with connect_redian() as c:
            rows = c.execute(sql, params).fetchall()
    except Exception:  # noqa: BLE001
        return {"swapped": 0, "pending": 0, "total": 0}
    m = {bool(r[0]): int(r[1]) for r in rows}
    return {"swapped": m.get(True, 0), "pending": m.get(False, 0),
            "total": m.get(True, 0) + m.get(False, 0)}


def _score(c: Candidate) -> float:
    """选题打分: 已换链 > 有热度 > 有时效 > 有正文"""
    s = 0.0
    s += 3.0 if c.swapped else 0.0
    s += min(c.read_num / 1000, 5.0)
    s += 2.0 if "苗头" in c.trend_flag or "爆" in c.trend_flag else 0.0
    s += min(len(c.content) / 500, 2.0)
    s += c.quality * 0.2
    if c.pan_urls and not c.swapped:
        s -= 1.0  # 有盘链但还没转存, 需先跑转存
    return round(s, 2)


# ---------------------------------------------------------------- 数据源体检
# 用户问"你怎么接入我的监控、数据能不能拿到" —— 这个函数就是可执行的回答:
# 它把"接上了没有、数据新不新、能吃多少"变成一组具体数字, CLI 和网页共用。

def health(days: int = 7) -> dict:
    """redian 接入体检。**只读, 不发网络请求**。"""
    from datetime import datetime

    from core.timeutil import human_age, local_cutoff

    p = Path(settings.redian_db)
    out: dict = {
        "db": str(p), "exists": p.exists(), "ok": False,
        "size_mb": 0.0, "file_mtime": "", "file_age": "未知",
        "articles": {"total": 0, "in_window": 0, "today": 0,
                     "latest": "", "latest_age": "未知"},
        "swapped": {"in_window": 0, "pending": 0},
        "benchmarks": 0, "resources": 0,
        "demand": [], "warnings": [], "days": days,
    }
    if not p.exists():
        out["warnings"].append(
            f"找不到 redian 数据库: {p} —— 检查 .env 的 REDIAN_DB / REDIAN_ROOT")
        return out

    st = p.stat()
    out["size_mb"] = round(st.st_size / 1048576, 1)
    out["file_mtime"] = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    out["file_age"] = human_age(out["file_mtime"])

    cut = local_cutoff(days)
    try:
        c = connect_redian()
    except Exception as e:  # noqa: BLE001
        out["warnings"].append(f"打不开数据库: {e}")
        return out

    def one(sql: str, params=()):
        try:
            r = c.execute(sql, params).fetchone()
            return r[0] if r else None
        except Exception:  # noqa: BLE001
            return None

    try:
        out["articles"]["total"] = int(one("SELECT COUNT(*) FROM wechat_articles") or 0)
        out["articles"]["in_window"] = int(one(
            "SELECT COUNT(*) FROM wechat_articles WHERE created_at >= ?", (cut,)) or 0)
        out["articles"]["today"] = int(one(
            "SELECT COUNT(*) FROM wechat_articles WHERE date(created_at)=date('now','localtime')"
        ) or 0)
        latest = one("SELECT MAX(created_at) FROM wechat_articles")
        out["articles"]["latest"] = str(latest or "")
        out["articles"]["latest_age"] = human_age(latest)

        out["swapped"]["in_window"] = int(one(
            "SELECT COUNT(*) FROM wechat_articles WHERE created_at >= ? "
            "AND " + SWAPPED_SQL, (cut,)) or 0)
        out["swapped"]["pending"] = int(one(
            "SELECT COUNT(*) FROM wechat_articles WHERE created_at >= ? "
            "AND TRIM(COALESCE(my_pan_urls,'')) = ''", (cut,)) or 0)
        # "标了但链不能用"(如 "⚠️源分享已被封") 单独列出来 —— 它们既不算已换链,
        # 也不该算"待转存", 混进任一边都会让体检数字骗人
        out["swapped"]["unusable"] = int(one(
            "SELECT COUNT(*) FROM wechat_articles WHERE created_at >= ? "
            "AND TRIM(COALESCE(my_pan_urls,'')) <> '' AND NOT (" + SWAPPED_SQL + ")",
            (cut,)) or 0)
        out["benchmarks"] = int(one(
            "SELECT COUNT(DISTINCT benchmark_id) FROM wechat_articles "
            "WHERE COALESCE(benchmark_id,0) > 0") or 0)
        out["resources"] = int(one(
            "SELECT COUNT(DISTINCT pan_url) FROM wechat_pan_links") or 0)

        # ---- 公众号监控的三张"以前完全没用上"的表 ----
        # 它们的价值不只是数字: traffic_samples 为空 = 对标因子永远拿不到数据;
        # benchmarks 的活跃度 = 供给侧证据可不可信; candidates 的积压 = 有没有漏掉线索。
        out["monitor"] = {
            "traffic_samples": int(one("SELECT COUNT(*) FROM wechat_traffic_samples") or 0),
            "read_num_filled": int(one(
                "SELECT COUNT(*) FROM wechat_articles WHERE COALESCE(read_num,0) > 0 "
                "AND created_at >= ?", (cut,)) or 0),
            "bench_total": int(one("SELECT COUNT(*) FROM wechat_benchmarks") or 0),
            "bench_active": int(one(
                "SELECT COUNT(*) FROM wechat_benchmarks WHERE COALESCE(active,0)=1") or 0),
            "bench_fresh": int(one(
                "SELECT COUNT(*) FROM wechat_benchmarks WHERE last_item_at >= ?",
                (cut,)) or 0),
            "cand_pending": int(one(
                "SELECT COUNT(*) FROM wechat_candidates WHERE status='new' "
                "AND term LIKE '%资源号%'") or 0),
        }
        # ★ 告警必须建立在**两个条件同时成立**上。
        #   只看 traffic_samples 会误报: 实测这张表是 0 行, 但 wechat_articles.read_num
        #   已经在填了(近 7 天 362 篇有值) —— 那时候对标因子是**有数据**的,
        #   说它"拿不到数据"是假告警, 比不告警更糟(会让人以为系统坏了去瞎改)。
        if out["monitor"]["traffic_samples"] == 0 and out["monitor"]["read_num_filled"] == 0:
            out["warnings"].append(
                "redian 的阅读数采样表(wechat_traffic_samples)是空的, 且 wechat_articles.read_num "
                "也没有数据 —— 「对标验证」因子当前无数据, 已自动按低置信度降权。"
                "要让这个因子生效, 需在 redian 侧开启流量采样")

        # 需求侧表: 各自最新一条的时间 —— 这是"监控在不在跑"的最直接证据。
        # ★ 被关掉的需求源(如 DEMAND_XIANYU=0)不参与体检, 否则会一直报
        #   "某个源没更新"的假告警, 而它本来就不该被看。
        from sources.demand import active_sources

        enabled = {s[0] for s in active_sources()}
        for key, tbl, col, label in (
            ("xianyu", "xianyu_items", "created_at", "闲鱼在售"),
            ("xunlei", "xunlei_group_shares", "msg_time", "迅雷群分享"),
            ("bili_pan", "hot_source_items", "captured_at", "B站网盘榜"),
        ):
            if key not in enabled:
                continue
            ts = one(f"SELECT MAX({col}) FROM {tbl}")
            rows = int(one(f"SELECT COUNT(*) FROM {tbl} WHERE {col} >= ?", (cut,)) or 0)
            age_sec = None
            if ts:
                from core.timeutil import parse_local
                dt = parse_local(ts)
                if dt:
                    age_sec = (datetime.now() - dt).total_seconds()
            out["demand"].append({
                "label": label, "rows": rows, "latest": str(ts or ""),
                "age": human_age(ts), "stale": age_sec is None or age_sec > 6 * 3600,
            })
    finally:
        try:
            c.close()
        except Exception:  # noqa: BLE001
            pass

    # 选题雷达: redian 侧已经发现、本项目还没消化的高价值线索
    try:
        out["radar"] = radar(limit=8, days=days * 4)
    except Exception:  # noqa: BLE001
        out["radar"] = []

    # ---- 结论 ----
    a = out["articles"]
    if a["total"] == 0:
        out["warnings"].append("文章表是空的 —— redian 的公众号监听可能还没跑过")
    elif a["latest_age"] in ("未知",) or "天前" in a["latest_age"]:
        out["warnings"].append(
            f"最新一篇是 {a['latest_age']}, 数据源可能停更 —— 去 redian 看监听任务")
    if out["swapped"]["in_window"] == 0 and a["in_window"] > 0:
        out["warnings"].append(
            f"近 {days} 天有 {a['in_window']} 篇新文章但一篇都没换链 —— "
            f"本项目的候选池只吃「已换链」的, 会一直报无候选")
    if not out["demand"] or all(d["stale"] for d in out["demand"]):
        out["warnings"].append("启用的需求源都超过 6 小时没更新 —— 需求侧信号权重会失真")

    out["ok"] = a["total"] > 0 and not any("停更" in w for w in out["warnings"])
    return out


# ---------------------------------------------------------------- 同类文章(对标)
# "对标"不是打分, 是**找同类里跑得好的那批, 学它们的结构**。
# 这里只做检索与度量, 提炼成写作指令是 pipeline/benchmark.py 的事。

@dataclass
class Peer:
    article_id: int
    title: str
    author: str
    read_num: int = 0
    created_at: str = ""
    same_resource: bool = False
    sim: float = 0.0

    @property
    def is_hit(self) -> bool:
        """抓到了真实阅读数 —— 没阅读数的样本不能用来判断"什么样的标题跑得好"。"""
        return self.read_num > 0


def _title_bigrams(t: str) -> set[str]:
    s = norm_title(t)
    return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) > 2 else ({s} if s else set())


_PEER_CACHE: dict[str, tuple[float, list[Peer]]] = {}


def similar_articles(cd: Candidate, days: int = 60, limit: int = 40,
                     min_sim: float = 0.18, ttl: int = 300) -> list[Peer]:
    """找与 cd「同类」的文章。

    同类 = 满足任一:
      a) 同一个网盘资源(share id 相同) —— 最强, 说明是同一份货
      b) 标题 bigram Jaccard >= min_sim —— 换个说法发同一类东西
    同对标号(benchmark_id)只作为加分项, 不单独构成同类 ——
    同一个号发的东西未必是同一类, 靠"号"归一等于把所有文章都拉成同类。

    ★ 排序刻意是「相似度优先, 阅读数第二」: 先确保是同类, 再在同类型里找跑得好的。
      只按阅读排会把爆款但无关的文章塞进来, 学到的结构就是错的。
    """
    import time as _t

    key = f"{cd.res_key}|{norm_title(cd.title)}|{days}|{limit}"
    with _lock:
        hit = _PEER_CACHE.get(key)
    if hit and _t.time() - hit[0] < ttl:
        return hit[1]

    base_grams = _title_bigrams(cd.title)
    sql = ("SELECT id, title, COALESCE(author,''), COALESCE(read_num,0), "
           "COALESCE(created_at,''), COALESCE(pan_urls,''), COALESCE(benchmark_id,0) "
           "FROM wechat_articles WHERE created_at >= ? AND id <> ?")
    try:
        with connect_redian() as c:
            rows = c.execute(sql, (local_cutoff(days), cd.article_id)).fetchall()
    except Exception:  # noqa: BLE001
        return []

    out: list[Peer] = []
    for aid, title, author, read_num, created, pan_urls, bm in rows:
        same_res = bool(cd.res_key) and resource_key(pan_urls) == cd.res_key
        if same_res:
            sim = 1.0
        else:
            g = _title_bigrams(title or "")
            if not g or not base_grams:
                continue
            inter = len(g & base_grams)
            sim = inter / max(1, len(g | base_grams))
            if sim < min_sim:
                continue
            if bm and bm == cd.benchmark_id:
                sim = min(1.0, sim * 1.15)     # 同一个号更懂这个题材, 略加分
        out.append(Peer(article_id=aid, title=(title or "").strip(), author=author or "",
                        read_num=int(read_num or 0), created_at=created or "",
                        same_resource=same_res, sim=round(sim, 3)))

    out.sort(key=lambda p: (-p.sim, -p.read_num))
    out = out[:limit]
    with _lock:
        _PEER_CACHE[key] = (_t.time(), out)
    return out


def article_text(article_id: int) -> str:
    """取单篇正文(redian 已存的)。

    用途: 重扫原创度时的降级源 —— 抓不到原文页就用它。
    ★ 它可能只是摘要, 比全文短, 所以用它算出来的原创度会偏**高**,
      调用方应当知道这一点(见 main.py rescan 的日志)。
    """
    try:
        with connect_redian() as c:
            r = c.execute("SELECT COALESCE(content,'') FROM wechat_articles WHERE id=?",
                          (article_id,)).fetchone()
        return r[0] if r else ""
    except Exception:  # noqa: BLE001
        return ""
