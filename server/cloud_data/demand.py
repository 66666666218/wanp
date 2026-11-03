"""云端需求索引 —— 4-gram 倒排，数据来自 redian 只读快照。

规则与 `sources/demand.py` 保持一致；区别只在于数据连接和配置来源，
避免服务端依赖整个项目包（config/core/sources）。
"""
from __future__ import annotations

import math
import os
import re
import sqlite3
import statistics
import threading
import time
from datetime import datetime, timedelta

from .db import redian_conn, redian_path

SOURCE_TS = {"xianyu": "created_at", "xunlei": "msg_time", "bili_pan": "captured_at"}
SOURCES = [
    ("xianyu", "闲鱼在售",
     "SELECT title, COALESCE(price,'') FROM xianyu_items "
     "WHERE {ts} >= ? AND TRIM(COALESCE(title,'')) <> ''", 0.45),
    ("xunlei", "迅雷群分享",
     "SELECT title FROM xunlei_group_shares WHERE {ts} >= ? "
     "AND TRIM(COALESCE(title,'')) <> ''", 0.35),
    ("bili_pan", "B站网盘榜",
     "SELECT title FROM hot_source_items WHERE {ts} >= ? "
     "AND TRIM(COALESCE(title,'')) <> ''", 0.20),
]

_STOP_WORDS = (
    "免费", "限时", "优惠", "特价", "秒发", "秒拍", "自动发货", "拍下", "包邮",
    "神器", "福利", "必备", "推荐", "收藏", "限量", "内部", "速存", "自取", "拿走",
    "亲测", "速抢", "手慢无", "冲", "必看",
    "下载", "入口", "链接", "获取", "资源", "分享", "合集", "整理", "全套",
    "更新", "完结", "完整", "高清", "无水印", "可编辑", "电子版", "打印",
    "网盘", "百度", "夸克", "提取", "点击", "查看", "原文", "公众号", "推文", "文章",
)
_STOP_CHARS = set("的了是在有和与我你他她它们这那")
_CJK = re.compile(r"[一-鿿]+")
_ASCII = re.compile(r"[a-zA-Z][a-zA-Z0-9+#.]{2,}")
_ASCII_STOP = {
    "k8k", "4k", "8k", "2k", "1080p", "720p", "hd", "uhd", "pdf", "epub", "txt",
    "mp4", "mp3", "avi", "mkv", "zip", "rar", "vip", "svip", "app", "exe", "apk",
    "www", "com", "http", "https", "the", "and", "for", "with",
}
_GRAM = 4
_PRICE_RE = re.compile(r"(\d+(?:\.\d+)?)")
_TTL = 600
_LOCK = threading.Lock()
_INDEX: "_Index | None" = None
_INDEX_KEY: tuple = ()


def _local_cutoff(days: float) -> str:
    return (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


def _xianyu_enabled(override=None) -> bool:
    if override is not None:
        return bool(override)
    return os.environ.get("DEMAND_XIANYU", "1").lower() not in ("0", "false", "no")


def active_sources(xianyu=None):
    return list(SOURCES) if _xianyu_enabled(xianyu) else [
        s for s in SOURCES if s[0] != "xianyu"]


def _parse_price(raw) -> float:
    if raw is None:
        return 0.0
    m = _PRICE_RE.search(str(raw).strip())
    if not m:
        return 0.0
    try:
        return float(m.group(1))
    except ValueError:
        return 0.0


def _noise(g: str) -> bool:
    if not g:
        return True
    if any(w in g for w in _STOP_WORDS):
        return True
    return bool(set(g) <= _STOP_CHARS)


def grams(text: str) -> list[str]:
    out: list[str] = []
    t = text or ""
    for run in _CJK.findall(t):
        if len(run) < _GRAM:
            if len(run) >= 2 and not _noise(run):
                out.append(run)
            continue
        for i in range(len(run) - _GRAM + 1):
            g = run[i:i + _GRAM]
            if not _noise(g):
                out.append(g)
    for w in _ASCII.findall(t):
        lw = w.lower()
        if lw not in _ASCII_STOP:
            out.append(lw)
    return list(dict.fromkeys(out))


class _Index:
    def __init__(self, days: int, db_path=None, xianyu=None):
        self.days = days
        self.db_path = str(db_path or redian_path())
        self.xianyu = xianyu
        self.postings: dict[str, list[tuple[str, str, float]]] = {}
        self.total = 0
        self.per_source: dict[str, int] = {}
        self.stale: list[str] = []
        self.built_at = 0.0

    def build(self) -> None:
        cut = _local_cutoff(self.days)
        try:
            conn = redian_conn(self.db_path)
        except Exception:  # noqa: BLE001
            return
        try:
            for name, label, sql, _w in active_sources(self.xianyu):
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
                    title = row[0]
                    price = _parse_price(row[1]) if len(row) > 1 else 0.0
                    self.total += 1
                    for g in grams(title):
                        self.postings.setdefault(g, []).append(
                            (name, str(title)[:80], price))
        finally:
            conn.close()
        self.built_at = time.time()


def _path_sig(path: str) -> tuple:
    try:
        st = os.stat(path)
        return (path, st.st_mtime_ns, st.st_size)
    except OSError:
        return (path, 0, 0)


def get_index(days: int = 14, db_path=None, xianyu=None) -> _Index:
    global _INDEX, _INDEX_KEY
    path = str(db_path or redian_path())
    key = (_path_sig(path), int(days), bool(_xianyu_enabled(xianyu)))
    with _LOCK:
        fresh = (_INDEX is not None and _INDEX_KEY == key
                 and time.time() - _INDEX.built_at < _TTL)
        if fresh:
            return _INDEX
        idx = _Index(int(days), path, xianyu)
        idx.build()
        _INDEX, _INDEX_KEY = idx, key
        return idx


def demand_score(title: str, days: int = 14, db_path=None,
                 xianyu=None) -> dict:
    """返回 {score, level, evidences, paid_n, price_p50, corpus_size}。"""
    idx = get_index(days, db_path, xianyu)
    out = {"score": 0.0, "level": "none", "evidences": [],
           "paid_n": 0, "price_p50": 0.0, "corpus_size": idx.total}
    if not idx.total:
        return out
    gs = grams(title)[:20]
    scored = []
    n = idx.total
    for g in gs:
        posts = idx.postings.get(g) or []
        if not posts:
            continue
        cnt = len(posts)
        if cnt / n > 0.02:          # 太常见，品类词而非特征词
            continue
        idf = math.log(1 + n / (1 + cnt))
        len_boost = min(len(g) / _GRAM, 1.6)
        srcs = {s for s, _, _ in posts}
        w = idf * len_boost * (1 + 0.15 * (len(srcs) - 1))
        prices = sorted(p for _, _, p in posts if p > 0)
        scored.append({
            "term": g, "count": cnt, "weight": round(w, 4),
            "paid_n": len(prices),
            "price_p50": float(statistics.median(prices)) if prices else 0.0,
        })
    scored.sort(key=lambda e: -e["weight"])
    out["evidences"] = scored[:6]
    if not scored:
        return out
    all_paid = [e["paid_n"] for e in scored if e["paid_n"]]
    out["paid_n"] = max(all_paid) if all_paid else 0
    paid_prices = [e["price_p50"] for e in scored if e["price_p50"] > 0]
    if paid_prices:
        out["price_p50"] = float(statistics.median(paid_prices))
    mass = sum(e["weight"] * math.log1p(e["count"]) for e in scored[:4])
    score = round(min(100.0, 100 * (1 - math.exp(-mass / 18.0))), 1)
    out["score"] = score
    out["level"] = ("strong" if score >= 55 else
                    "medium" if score >= 28 else "weak" if score > 0 else "none")
    return out
