"""云端数据记忆 —— 从 memory.db 的 feature_stats 给标题打"数据记忆分"。

只读 feature_stats；不做 rebuild、不写库。账号维度默认不启用（不同客户的
account_id 会串号），只用全库同行模式；需要时可开 `MEMORY_USE_OWN=1`。
"""
from __future__ import annotations

import os
import re
import sqlite3
import time

from .db import memory_conn, memory_path

DIM_WEIGHTS = {
    "topic": 0.22, "res_key": 0.18, "category": 0.16, "resource_type": 0.12,
    "title_entry": 0.08, "title_urgency": 0.08, "title_question": 0.06,
    "title_len": 0.04, "title_bracket": 0.03, "title_number": 0.02,
    "title_year": 0.01,
}
MIN_N = 5
_STATS_CACHE: tuple[tuple, float, dict] = ((None, 0), 0.0, {})
_TTL = 60

_MEDIA_RULES = [
    ("文档", ("pdf", "epub", "doc", "word", "ppt", "excel", "表格", "电子书", "资料",
              "笔记", "讲义", "题库", "真题", "课件")),
    ("软件", ("软件", "工具", "插件", "安装包", "app", "客户端", "源码", "脚本",
              "模拟器", "破解", "激活")),
    ("视频", ("视频", "电影", "电视剧", "剧集", "动漫", "综艺", "网课", "课程视频",
              "教程视频", "短剧")),
    ("图片", ("壁纸", "图片", "头像", "表情包", "图集", "插画", "写真", "4k", "高清图")),
    ("音频", ("音乐", "歌曲", "有声书", "音频", "播客", "dj", "伴奏")),
    ("模板", ("模板", "素材", "源文件", "psd", "cdr", "ai格式", "字体", "笔刷",
              "预设", "lut")),
]
_CATEGORY_RULES = [
    ("课程教程", ("课程", "教程", "网课", "训练营", "真题", "题库", "讲义", "课件",
                  "考研", "英语", "四级", "六级", "雅思", "托福", "公开课")),
    ("模板素材", ("模板", "素材", "ppt", "excel", "表格", "简历", "字体", "笔刷",
                  "预设", "lut", "psd", "cdr", "源文件", "壁纸包")),
    ("软件工具", ("软件", "工具", "插件", "源码", "脚本", "安装包", "模拟器", "app",
                  "破解", "激活", "客户端", "助手")),
    ("壁纸图集", ("壁纸", "头像", "表情包", "背景图", "图片", "图集", "4k", "高清",
                  "插画", "写真")),
    ("游戏", ("游戏", "手游", "端游", "steam", "switch", "小游戏", "单机")),
    ("影视音频", ("电影", "电视剧", "剧集", "动漫", "综艺", "音乐", "歌曲", "有声书",
                  "电子书", "pdf", "epub", "kindle")),
]
_GENERIC_RE = re.compile(
    r"(入口|直达|链接|获取|自取|教程|安装|下载|领取|地址|最新|免费|限时|速存|"
    r"亲测|可保存|完整版|复活版|更新|口令|一键|无广|高清|超清|测试可用|"
    r"20\d{2}|[0-9]{1,2}[月.][0-9]{1,2}[日号]?|[附版])")
_ENTRY_RE = re.compile(r"(入口|直达|链接|获取|自取|教程|安装|领取|下载|地址)")
_URGENCY_RE = re.compile(r"(最新|限时|免费|速存|亲测|紧急|截止|刚刚|今日|本周|更新)")
_QUESTION_RE = re.compile(r"(怎么|如何|值不值|哪个|吗[？?]?|[？?])")
_YEAR_RE = re.compile(r"20\d{2}")
_BRACKET_RE = re.compile(r"[【】\[\]（）()]")


def _media_type(title: str) -> str:
    t = (title or "").lower()
    for name, kws in _MEDIA_RULES:
        if any(k.lower() in t for k in kws):
            return name
    return "其它"


def _category(title: str) -> str:
    t = (title or "").lower()
    for name, kws in _CATEGORY_RULES:
        if any(k.lower() in t for k in kws):
            return name
    return "其它"


def topic_key(title: str) -> str:
    t = re.sub(r"https?://\S+", "", title or "").lower()
    t = _GENERIC_RE.sub(" ", t)
    t = re.sub(r"[\s【】\[\]（）()《》<>「」『』|｜·、,，。.！!？?~～\-—_*#&%+：:；;\"'“”‘’/\\]+",
               " ", t)
    parts = [p for p in t.split() if len(p) >= 2]
    if not parts:
        return (title or "")[:12]
    return max(parts, key=len)[:16]


def _title_len_bucket(title: str) -> str:
    n = len(title or "")
    if n <= 14:
        return "<=14"
    if n <= 20:
        return "15-20"
    if n <= 30:
        return "21-30"
    return ">30"


def features(title: str) -> dict[str, str]:
    t = title or ""
    return {
        "topic": topic_key(t),
        "category": _category(t),
        "resource_type": _media_type(t),
        "title_len": _title_len_bucket(t),
        "title_entry": "1" if _ENTRY_RE.search(t) else "0",
        "title_urgency": "1" if _URGENCY_RE.search(t) else "0",
        "title_question": "1" if _QUESTION_RE.search(t) else "0",
        "title_number": "1" if re.search(r"\d", t) else "0",
        "title_bracket": "1" if _BRACKET_RE.search(t) else "0",
        "title_year": "1" if _YEAR_RE.search(t) else "0",
    }


def _load_stats(db_path=None) -> dict[tuple[str, str], dict]:
    global _STATS_CACHE
    p = memory_path() if db_path is None else db_path
    try:
        st = os.stat(p)
        key = (str(p), st.st_mtime_ns, st.st_size)
    except OSError:
        key = (str(p), 0, 0)
    now = time.time()
    if _STATS_CACHE[0] == key and now - _STATS_CACHE[1] < _TTL and _STATS_CACHE[2]:
        return _STATS_CACHE[2]
    try:
        with memory_conn(p) as c:
            rows = c.execute("SELECT * FROM feature_stats").fetchall()
            table = {(r["dim"], r["value"]): dict(r) for r in rows}
    except (sqlite3.Error, OSError):
        table = {}
    _STATS_CACHE = (key, now, table)
    return table


def score(title: str, pan_urls: list[str] | None = None,
          res_key: str = "", db_path=None) -> tuple[float, str, float]:
    """返回 (score, note, conf)；无样本时 (50, 说明, 0)。"""
    st = _load_stats(db_path)
    if not st:
        return 50.0, "云端无记忆样本", 0.0
    fs = features(title)
    if res_key:
        fs["res_key"] = str(res_key)
    parts, wsum, nsum = [], 0.0, 0
    for dim, val in fs.items():
        w = DIM_WEIGHTS.get(dim, 0.0)
        if w <= 0:
            continue
        row = st.get((dim, val))
        if not row or int(row.get("n") or 0) < MIN_N:
            continue
        parts.append((float(row["score"]), w, dim, val, int(row["n"]), "peer"))
        wsum += w
        nsum += int(row["n"])
    if not parts or wsum <= 0:
        return 50.0, "云端无记忆样本", 0.0
    sc = sum(p[0] * p[1] for p in parts) / wsum
    conf = min(1.0, nsum / 60.0)
    parts.sort(key=lambda x: x[1] * abs(x[0] - 50), reverse=True)
    note = "; ".join(f"{d}={v} {s:.0f}分(n={n},{tag})"
                     for s, _w, d, v, n, tag in parts[:3])
    return round(sc, 1), note, round(conf, 2)
