"""云端热度窗口 —— 从 redian 快照算资源生命周期位置、48h 加速比。

公式与 `pipeline/heat.py` 一致；服务端只读，缓存 5 分钟，按库文件 mtime 失效。
"""
from __future__ import annotations

import math
import os
import re
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from .db import redian_conn, redian_path

LIFECYCLE = (
    (0.0, 0.10), (1.0, 0.25), (2.0, 0.36), (3.0, 0.45), (4.0, 0.50),
    (5.0, 0.50), (7.0, 0.60), (10.0, 0.86), (14.0, 1.00),
)
MIN_CORPUS_48H = 20
MIN_DEGRADE_48H = 8
DEGRADE_CONF = 0.35
_SHARE_RE = re.compile(r"/s/([A-Za-z0-9_\-]+)")
_LOCK = threading.Lock()
_CACHE: dict[str, tuple] = {}
_TTL = 300


def resource_key(url: str) -> str:
    u = (url or "").strip().lower()
    m = _SHARE_RE.search(u)
    return m.group(1) if m else u


def cum_ratio(age_days: float) -> float:
    a = max(float(age_days or 0), 0.0)
    if a >= LIFECYCLE[-1][0]:
        return 1.0
    for (x0, y0), (x1, y1) in zip(LIFECYCLE, LIFECYCLE[1:]):
        if a <= x1:
            return y1 if x1 == x0 else y0 + (y1 - y0) * (a - x0) / (x1 - x0)
    return 1.0


@dataclass
class Heat:
    res_key: str = ""
    posts: int = 0
    authors: int = 0
    age_days: float = 0.0
    recent48: int = 0
    prior_rate: float = 0.0
    accel: float = 1.0
    remaining: float = 0.0
    demand_n: float = 0.0
    xianyu: int = 0
    score: float = 0.0
    stage: str = "未知"
    data_ok: bool = True
    conf: float = 1.0
    note: str = ""

    def __bool__(self) -> bool:
        return self.posts > 0


def _accel_factor(accel: float) -> float:
    if accel >= 1.5:
        return 1.0
    if accel >= 0.7:
        return 0.75
    return 0.40


def _demand_norm(n: int) -> float:
    try:
        n = max(int(n or 0), 0)
    except (TypeError, ValueError):
        return 0.0
    if n <= 0:
        return 0.0
    return min(1.0, math.log10(1 + n) / math.log10(1 + 300))


def stage_of(age_days: float, accel: float, posts: int,
             remaining: float | None = None) -> str:
    if remaining is not None and remaining <= 0.05:
        return "尾声"
    if posts < 2:
        if age_days <= 1.5:
            return "起势期"
        if age_days <= 3.0:
            return "平台期"
        return "孤帖停滞"
    if accel >= 1.5:
        return "加速期"
    if accel >= 0.7:
        return "平台期"
    return "衰退期"


def score_of(h: Heat) -> float:
    u = max(0.0, min(1.0, h.remaining))
    f = _accel_factor(h.accel)
    crowd = 1.0 / (1.0 + 0.30 * max(0, h.authors - 2))
    d = 0.6 + 0.4 * max(0.0, min(1.0, h.demand_n))
    return round(100.0 * u * f * crowd * d, 1)


def _parse(s: str) -> datetime | None:
    try:
        return datetime.strptime((s or "")[:19], "%Y-%m-%d %H:%M:%S")
    except Exception:  # noqa: BLE001
        return None


def _path_sig() -> tuple:
    p = redian_path()
    try:
        st = p.stat()
        return (str(p), st.st_mtime_ns, st.st_size)
    except OSError:
        return (str(p), 0, 0)


def _post_index(db_path=None) -> tuple[dict[str, list], list[datetime]]:
    """返回 (res_key → [(publish_time, author)], 全库时间表)。"""
    path = str(db_path or redian_path())
    key = (path,)
    hit = _CACHE.get("idx")
    if (hit and hit[0] == key and time.time() - hit[1] < _TTL):
        return hit[2], hit[3]
    with _LOCK:
        hit = _CACHE.get("idx")
        if hit and hit[0] == key and time.time() - hit[1] < _TTL:
            return hit[2], hit[3]
        out: dict[str, list] = defaultdict(list)
        all_times: list[datetime] = []
        sql = ("SELECT p.pan_url, a.publish_at, COALESCE(a.author,''), a.created_at "
               "FROM wechat_pan_links p JOIN wechat_articles a ON a.id=p.article_id")
        try:
            with redian_conn(path) as c:
                rows = list(c.execute(sql))
        except Exception:  # noqa: BLE001
            rows = []
        for pan, pub, au, made in rows:
            t = _parse(pub) or _parse(made)
            k = resource_key(pan or "")
            if t and k:
                out[k].append((t, au))
                all_times.append(t)
        data = dict(out)
        _CACHE["idx"] = (key, time.time(), data, all_times)
        return data, all_times


def clear_cache() -> None:
    _CACHE.clear()


def _corpus(times: list[datetime], now: datetime) -> tuple[int, float]:
    if not times:
        return 0, 0.0
    recent = sum(1 for t in times if (now - t).total_seconds() <= 48 * 3600)
    base = [t for t in times
            if 2 * 86400 <= (now - t).total_seconds() < 14 * 86400]
    daily = len(base) / 12.0 if base else 0.0
    return recent, daily


def measure(res_key: str, xianyu: int = 0, now: datetime | None = None,
            demand_n: float | None = None, db_path=None) -> Heat:
    """算一个资源现在的热度窗口；无数据返回空 Heat（不编数）。"""
    if not res_key:
        return Heat()
    idx, all_times = _post_index(db_path)
    lst = idx.get(res_key) or []
    if not lst:
        return Heat()
    lst = sorted(lst)
    now = now or datetime.now()
    t0 = lst[0][0]
    age = max((now - t0).total_seconds() / 86400.0, 0.0)
    recent = sum(1 for t, _a in lst if (now - t).total_seconds() <= 48 * 3600)
    older = len(lst) - recent

    corpus_recent, corpus_rate = _corpus(all_times, now)
    expect48 = max(corpus_rate * 2.0, 1.0)
    data_ok = corpus_recent >= max(MIN_CORPUS_48H, 0.4 * expect48)
    if data_ok:
        conf = 1.0
    elif corpus_recent >= MIN_DEGRADE_48H:
        conf = DEGRADE_CONF
    else:
        conf = 0.0

    prior_span = max(age - 2.0, 0.5)
    prior_rate = older / prior_span
    if len(lst) < 2:
        accel = 1.0
    else:
        recent_per_day = recent / 2.0
        if corpus_rate > 0 and corpus_recent > 0:
            completeness = min(1.0, max(corpus_recent / 2.0, 0.1) / corpus_rate)
            recent_per_day = recent_per_day / completeness
        accel = min(recent_per_day / max(prior_rate, 0.15), 3.0)

    h = Heat(
        res_key=res_key, posts=len(lst),
        authors=len({a for _t, a in lst if a}),
        age_days=round(age, 2), recent48=recent,
        prior_rate=round(prior_rate, 2),
        accel=round(min(accel, 9.99), 2),
        remaining=round(1.0 - cum_ratio(age), 3),
        xianyu=int(xianyu or 0), data_ok=data_ok, conf=conf,
    )
    h.demand_n = (round(float(demand_n), 3) if demand_n is not None
                  else round(_demand_norm(h.xianyu), 3))
    h.stage = stage_of(age, h.accel, h.posts, h.remaining)
    h.score = score_of(h)
    if data_ok:
        gap = ""
    elif conf > 0:
        gap = (f" · ⚠采集塌方(近48h全库仅 {corpus_recent} 篇, 常规 "
               f"{corpus_rate * 2:.0f} 篇) → 降级参考")
    else:
        gap = f" · ⚠采集不足(近48h全库仅 {corpus_recent} 篇) → 本项不参与决策"
    demand_note = " · 需求信号已关闭(按中性 0.5 计)" if demand_n is not None else ""
    h.note = (f"{h.stage} · 首发后 {h.age_days:.1f} 天 · 已被 {h.posts} 篇/"
              f"{h.authors} 个号发过 · 近48h 新增 {h.recent48} 篇(加速比 {h.accel:g}) · "
              f"剩余窗口 {h.remaining:.0%} · 闲鱼 {h.xianyu} 条{gap}{demand_note}")
    return h
