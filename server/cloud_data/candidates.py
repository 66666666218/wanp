"""云端候选池 —— 从 redian 快照挑出本轮值得洗的文章。

与 `sources/redian_source.list_candidates` 的口径一致：
- 只要已换我方盘链的文章；
- 按"已换链 > 有阅读 > 有热度标记 > 有正文 > 质量分"排序；
- 按资源身份/标题去重，避免同一资源反复消耗洗稿预算；
- 补同标题/同资源最高阅读，供对标因子使用。

差异：只返回候选，不做账号级配额/冷却/类目筛选；这些仍由客户端本地
`gzhzdfw.db` 处理，保证账号维度质量不下降。
"""
from __future__ import annotations

import re
import threading
import time
from datetime import datetime, timedelta

from .db import redian_conn, redian_path

_TITLE_NOISE = re.compile(
    r"[\s　【】\[\]（）()《》<>「」『』|｜·、,，。.！!？?~～\-—_*#&%+：:；;\"'“”‘’/\\]+")
_SHARE_RE = re.compile(r"/s/([A-Za-z0-9_\-]+)")
_PAN_HINT = ("://", "pan.", "lanzou", "123pan", "aliyundrive", "quark", "uc.cn")
_SWAPPED_SQL = (
    "TRIM(COALESCE(my_pan_urls,'')) <> '' "
    "AND my_pan_urls NOT LIKE '%⚠%' "
    "AND (my_pan_urls LIKE '%://%' OR my_pan_urls LIKE '%pan.%' "
    "OR my_pan_urls LIKE '%lanzou%' OR my_pan_urls LIKE '%123pan%')"
)
_LOCK = threading.Lock()
_CACHE: dict[str, tuple] = {}
_TTL = 120


def _cutoff(days: float) -> str:
    return (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


def norm_title(t: str) -> str:
    return _TITLE_NOISE.sub("", (t or "")).lower()


def resource_key(url: str) -> str:
    u = (url or "").strip().lower()
    m = _SHARE_RE.search(u)
    return m.group(1) if m else u


def _split(raw: str) -> list[str]:
    if not raw:
        return []
    return [x.strip() for x in str(raw).replace("\r", "\n").split("\n") if x.strip()]


def _is_pan(url: str) -> bool:
    u = (url or "").lower()
    return "⚠" not in u and any(k in u for k in _PAN_HINT)


def _split_links(raw: str) -> list[str]:
    return [u for u in _split(raw) if _is_pan(u)]


def _base_score(c: dict) -> float:
    """候选本身的材料质量（换链/阅读/热度标记/正文/质量分）。"""
    s = 0.0
    s += 3.0 if c["my_pan_urls"] else 0.0
    s += min(int(c["read_num"] or 0) / 1000, 5.0)
    trend = str(c.get("trend_flag") or "")
    s += 2.0 if ("苗头" in trend or "爆" in trend) else 0.0
    s += min(len(c.get("content") or "") / 500, 2.0)
    s += float(c.get("quality") or 0) * 0.2
    if c["pan_urls"] and not c["my_pan_urls"]:
        s -= 1.0
    return round(s, 2)


#: 热度乘子下限（题材/资源剩余窗口为 0 时的分数折扣）。
#: ★ 不用 0: 完全归零会让"材料质量极好但周期走完"的候选连展示机会都没有，
#:   而运营偶尔确实要人工复采；0.15 是"排在最后但不消失"。
HEAT_FLOOR = 0.15


def _score(c: dict, heat_score: float | None = None) -> float:
    """基础分 × 热度乘子 —— 热度越高排越前，尾声排到最后。

    ★ 2026-11-24 事故：旧 `_score()` **完全不用 heat**，候选按阅读/质量排，
      前排大量 `remaining=0%` 的尾声。实测一轮 30 个候选里 14 个尾声排在前列，
      系统一直在吃尾巴。
    ★ 乘子用 `heat/100` 归一（heat 本身 0-100），再抬到 0.15-1.0：
      不改变同档材料的相对顺序，只把"过气"整体压到"能用"之后。
    """
    base = _base_score(c)
    if heat_score is None:
        return base
    factor = max(HEAT_FLOOR, min(1.0, float(heat_score) / 100.0))
    return round(base * factor, 2)


def _heat_of(c: dict, corpus) -> float | None:
    """候选的题材级热度分（0-100），拿不到返回 None（不参与乘子，保持原分）。

    ★ 用**题材级**而不是盘链级：一个热点被 15 个号各用自己的盘链追发时，
      盘链层每条链 authors=1、拥挤度惩罚失效。实测麦穗盘链层判"加速期"
      39.4 分，题材层 15 号/101 篇/加速比 0.59 判"衰退期"1.1 分。
    ★ 题材归不到（新资源、标题太碎）时退回盘链口径；两者都没有就返回 None。
    """
    try:
        from . import heat as _h

        h = _h.measure_topic(c.get("title") or "", corpus=corpus)
        if not h:
            h = _h.measure(str(c.get("res_key") or ""), corpus=corpus)
    except Exception:  # noqa: BLE001 - 热度算不出来不能拖垮候选池
        return None
    return h.score if h else None


def _maps(days: int) -> tuple[dict[str, int], dict[int, str], dict[str, int],
                              dict[str, int], dict[str, int]]:
    """同标题热度 / 文章资源身份 / 同资源引用数 / 同题&同资源最高阅读。"""
    cut = _cutoff(max(days, 7))
    title_n: dict[str, int] = {}
    art_res: dict[int, str] = {}
    res_n: dict[str, int] = {}
    read_title: dict[str, int] = {}
    read_res: dict[str, int] = {}
    try:
        with redian_conn() as c:
            for title, read in c.execute(
                    "SELECT COALESCE(title,''), COALESCE(read_num,0) "
                    "FROM wechat_articles WHERE created_at >= ?", (cut,)):
                nt = norm_title(title)
                if not nt:
                    continue
                title_n[nt] = title_n.get(nt, 0) + 1
                if int(read or 0) > 0:
                    read_title[nt] = max(read_title.get(nt, 0), int(read))
            rows = c.execute(
                "SELECT p.article_id, p.pan_url FROM wechat_pan_links p "
                "JOIN wechat_articles a ON a.id=p.article_id "
                "WHERE a.created_at >= ?", (cut,)).fetchall()
            for aid, pan in rows:
                rk = resource_key(pan or "")
                if not rk:
                    continue
                art_res[int(aid)] = rk
                res_n[rk] = res_n.get(rk, 0) + 1
            for title, pan, read in c.execute(
                    "SELECT COALESCE(title,''), COALESCE(pan_urls,''), "
                    "COALESCE(read_num,0) FROM wechat_articles "
                    "WHERE created_at >= ? AND COALESCE(read_num,0) > 0", (cut,)):
                r = int(read or 0)
                parts = _split(pan)
                if parts:
                    rk = resource_key(parts[0])
                    if rk:
                        read_res[rk] = max(read_res.get(rk, 0), r)
    except Exception:  # noqa: BLE001
        return {}, {}, {}, {}, {}
    return title_n, art_res, res_n, read_title, read_res


def list_candidates(days: int = 7, limit: int = 30, keyword: str = "",
                    min_read: int = 0,
                    exclude_ids: set[int] | None = None,
                    dedupe_title: bool = True) -> list[dict]:
    """返回候选 dict 列表；字段与本地 Candidate 对齐。"""
    days = max(1, min(int(days or 7), 30))
    limit = max(1, min(int(limit or 30), 50))
    exclude_ids = {int(x) for x in (exclude_ids or set()) if str(x).isdigit()}
    key = (str(redian_path()), days, limit, keyword.strip(), int(min_read),
           dedupe_title, frozenset(exclude_ids))
    hit = _CACHE.get("cand")
    if hit and hit[0] == key and time.time() - hit[1] < _TTL:
        return [dict(x) for x in hit[2]]
    with _LOCK:
        hit = _CACHE.get("cand")
        if hit and hit[0] == key and time.time() - hit[1] < _TTL:
            return [dict(x) for x in hit[2]]
        sql = ("SELECT id, title, url, author, content, publish_at, pan_urls, "
               "my_pan_urls, COALESCE(read_num,0), COALESCE(trend_flag,''), "
               "COALESCE(quality,0), COALESCE(created_at,''), "
               "COALESCE(benchmark_id,0), COALESCE(pushed_at,'') "
               "FROM wechat_articles WHERE created_at >= ? AND " + _SWAPPED_SQL)
        params: list = [_cutoff(days)]
        if keyword.strip():
            sql += " AND (title LIKE ? OR content LIKE ?)"
            k = f"%{keyword.strip()[:40]}%"
            params += [k, k]
        if min_read:
            sql += " AND COALESCE(read_num,0) >= ?"
            params.append(int(min_read))
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit * 6)
        try:
            with redian_conn() as c:
                rows = c.execute(sql, params).fetchall()
        except Exception:  # noqa: BLE001
            rows = []
        title_n, art_res, res_n, read_title, read_res = _maps(days)
        # 全库 (近48h篇数, 近期日均) 只算一次 —— 逐条算要重扫万级时间表。
        try:
            from . import heat as _h

            corpus = _h.corpus_of()
        except Exception:  # noqa: BLE001 - 没有热度就退回纯材料分
            corpus = None
        out: list[dict] = []
        for r in rows:
            if int(r[0]) in exclude_ids:
                continue
            cd = {
                "article_id": int(r[0]), "title": r[1] or "", "url": r[2] or "",
                "author": r[3] or "", "content": r[4] or "",
                "publish_at": r[5] or "", "pan_urls": _split(r[6]),
                "my_pan_urls": _split_links(r[7]), "read_num": int(r[8] or 0),
                "trend_flag": r[9] or "", "quality": int(r[10] or 0),
                "created_at": r[11] or "", "benchmark_id": int(r[12] or 0),
                "pushed_at": r[13] or "", "origin": "redian",
            }
            cd["repost"] = title_n.get(norm_title(cd["title"]), 0)
            cd["res_key"] = art_res.get(cd["article_id"]) or (
                resource_key(cd["pan_urls"][0]) if cd["pan_urls"] else "")
            cd["res_repost"] = res_n.get(cd["res_key"], 0) if cd["res_key"] else 0
            cd["peer_read"] = max(
                read_title.get(norm_title(cd["title"]), 0),
                read_res.get(cd["res_key"], 0) if cd["res_key"] else 0)
            # ★ 热度必须在 res_key 之后算（盘链口径要用它），且参与排序 ——
            #   旧实现按阅读/质量排，前排全是尾声（实测 30 个候选 14 个 remaining=0%）。
            heat = _heat_of(cd, corpus) if corpus is not None else None
            cd["heat"] = None if heat is None else round(float(heat), 1)
            cd["score"] = _score(cd, heat)
            out.append(cd)
        out.sort(key=lambda x: -x["score"])
        if dedupe_title:
            seen, uniq = set(), []
            for c in out:
                k = f"r:{c['res_key']}" if c["res_key"] else f"t:{norm_title(c['title'])}"
                if k in seen:
                    continue
                seen.add(k)
                uniq.append(c)
            out = uniq
        out = out[:limit]
        _CACHE["cand"] = (key, time.time(), out)
        return [dict(x) for x in out]


def reload() -> None:
    _CACHE.clear()
