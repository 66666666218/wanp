"""数据记忆系统 —— 从高阅读文章里学习「什么样的标题/类目/资源更容易跑量」。

## 为什么要有它

决策引擎原本是**固定权重**：需求 0.26、对标 0.14……这些权重是人工定的，
不会因为"最近哪类标题跑得好"而变化。结果就是：
- 同一个题材反复发，系统不会自己发现"这个句式已经疲了"；
- 新材料/新标题模式跑出高阅读，系统也不会记住。

本模块把 redian 的高阅读资源稿（以及后续导入的**本号已发布阅读数**）
抽取成特征，按"相对基线的提升倍数"打分，形成可解释、会衰减的记忆：

    数据 → 特征 → 记忆(带样本量/置信度/半衰期) → 决策因子 + 写作提示 → 新数据

## 设计原则

1. **只学可泛化的模式**：标题长度/句式、类目、资源类型；不学"某个作者"或
   "原文阅读数"（后者已经是 decider 的 bench 因子，重复计分会放大）。
2. **小样本不生效**：n < 5 不参与打分；置信度 = min(1, n/20)。
3. **抗离群**：阅读数先按 p95 截尾，再取中位数，避免一篇 10w+ 带偏全局。
4. **会遗忘**：只统计最近 N 天；重建时整体覆盖，旧模式自然淘汰。
5. **可解释**：每条记忆都存 n / 中位阅读 / 基线 / 分数，`memory --explain` 可查。

## 表结构（data/memory.db）

- `feature_stats(dim, value, n, read_med, score, conf, updated_at)`
- `examples(article_id, title, read_num, category, features, ts)`
- `outcomes(task_id, account_id, title, read_num, category, ts)`  # 本号真实阅读
- `meta(key, value)`

## 用法

    python main.py memory                 # 看记忆摘要
    python main.py memory --rebuild       # 从 redian 重建（cron 每天自动跑）
    python main.py memory --explain 4461  # 看某篇候选命中了哪些模式
    python main.py memory --import-outcomes data/read_stats.csv
"""
from __future__ import annotations

import csv
import json
import math
import re
import sqlite3
import statistics
import time
from pathlib import Path

from core.log import log as _log

# 维度权重：类目/资源类型是"选什么"，标题句式是"怎么写"
DIM_WEIGHTS = {
    "topic": 0.22,            # 资源名/题材核心词（最强信号）
    "res_key": 0.18,          # 只在有本号数据时生效（同行数据没有资源身份）
    "category": 0.16,
    "resource_type": 0.12,
    "title_entry": 0.08,
    "title_urgency": 0.08,
    "title_question": 0.06,
    "title_len": 0.04,
    "title_bracket": 0.03,
    "title_number": 0.02,
    "title_year": 0.01,
}
OWN_PREFIX = "own_"
MIN_N = 5
HALF_LIFE_DAYS = 60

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


def _media_type(title: str) -> str:
    t = (title or "").lower()
    for name, kws in _MEDIA_RULES:
        if any(k.lower() in t for k in kws):
            return name
    return "其它"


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


def topic_key(title: str) -> str:
    """从标题抽资源名/题材核心词（去掉入口、最新、免费这类通用词）。"""
    t = re.sub(r"https?://\S+", "", title or "").lower()
    t = _GENERIC_RE.sub(" ", t)
    t = re.sub(r"[\s【】\[\]（）()《》<>「」『』|｜·、,，。.！!？?~～\-—_*#&%+：:；;\"'“”‘’/\\]+",
               " ", t)
    parts = [p for p in t.split() if len(p) >= 2]
    if not parts:
        return (title or "")[:12]
    return max(parts, key=len)[:16]
_ENTRY_RE = re.compile(r"(入口|直达|链接|获取|自取|教程|安装|领取|下载|地址)")
_URGENCY_RE = re.compile(r"(最新|限时|免费|速存|亲测|紧急|截止|刚刚|今日|本周|更新)")
_QUESTION_RE = re.compile(r"(怎么|如何|值不值|哪个|吗[？?]?|[？?])")
_YEAR_RE = re.compile(r"20\d{2}")
_BRACKET_RE = re.compile(r"[【】\[\]（）()]")


def memory_path() -> Path:
    from config.settings import settings
    return Path(settings.db_path).parent / "memory.db"


def _conn() -> sqlite3.Connection:
    p = memory_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(p)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript("""
    CREATE TABLE IF NOT EXISTS feature_stats(
      dim TEXT NOT NULL, value TEXT NOT NULL,
      n INTEGER NOT NULL DEFAULT 0,
      read_med REAL NOT NULL DEFAULT 0,
      score REAL NOT NULL DEFAULT 50,
      conf REAL NOT NULL DEFAULT 0,
      updated_at REAL NOT NULL DEFAULT 0,
      PRIMARY KEY(dim, value));
    CREATE TABLE IF NOT EXISTS examples(
      article_id INTEGER PRIMARY KEY, title TEXT, read_num INTEGER,
      category TEXT, features TEXT, ts REAL);
    CREATE TABLE IF NOT EXISTS outcomes(
      task_id INTEGER PRIMARY KEY, account_id INTEGER, title TEXT,
      read_num INTEGER, category TEXT, res_key TEXT, ts REAL);
    CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS read_snapshots(
      snap_date TEXT NOT NULL, account_id INTEGER NOT NULL,
      msg_id INTEGER NOT NULL, item_idx INTEGER NOT NULL,
      title TEXT, ref_date TEXT, total_reads INTEGER,
      channels TEXT, total_friend_cnt INTEGER, ts REAL,
      like_cnt INTEGER, zaikan_cnt INTEGER, share_cnt INTEGER,
      comment_cnt INTEGER, interaction_raw TEXT, daily_reads TEXT,
      PRIMARY KEY(snap_date, account_id, msg_id, item_idx));
    """)
    cols = [r[1] for r in c.execute("PRAGMA table_info(outcomes)")]
    if "res_key" not in cols:
        c.execute("ALTER TABLE outcomes ADD COLUMN res_key TEXT")
        c.commit()
    # 老库补 total_friend_cnt：粉丝量决定"这个号到底有没有推荐资格"，
    # 必须和阅读数同一个快照里，否则事后无法判断某篇的阅读是在几粉时拿到的。
    snap_cols = [r[1] for r in c.execute("PRAGMA table_info(read_snapshots)")]
    if "total_friend_cnt" not in snap_cols:
        c.execute("ALTER TABLE read_snapshots ADD COLUMN total_friend_cnt INTEGER")
        c.commit()
    # 老库补互动数据列：点赞(like) / 在看(zaikan) / 分享(share) / 留言(comment)。
    # 这四项**只能**从后台单篇详情页（SSR HTML 的 cgiData）拿到，没有 JSON 接口，
    # 所以采集成本高（一次一篇），必须和阅读数同快照，才能算互动率。
    # interaction_raw 存原始 JSON 片段：微信改字段名时不用重爬，直接回填解析。
    for col, typ in (("like_cnt", "INTEGER"), ("zaikan_cnt", "INTEGER"),
                     ("share_cnt", "INTEGER"), ("comment_cnt", "INTEGER"),
                     ("interaction_raw", "TEXT"), ("daily_reads", "TEXT")):
        if col not in snap_cols:
            c.execute(f"ALTER TABLE read_snapshots ADD COLUMN {col} {typ}")
            c.commit()
    # daily_reads：单篇的**每日阅读序列**（JSON: {"2026-10-23": 20, ...}）。
    # 详情页一次请求就带 `articleSummaryData.list`，但旧实现解析完直接丢了 ——
    # 文档承诺的"一次请求得到完整衰减曲线"实际没落库。单独成一列而不是塞进
    # interaction_raw：raw 只存 articleData，混进去会让"微信改版后离线重解析"
    # 时对不上原始结构。
    return c


def _category(title: str) -> str:
    t = (title or "").lower()
    for name, kws in _CATEGORY_RULES:
        if any(k.lower() in t for k in kws):
            return name
    return "其它"


def _title_len_bucket(title: str) -> str:
    n = len(title or "")
    if n <= 14:
        return "<=14"
    if n <= 20:
        return "15-20"
    if n <= 30:
        return "21-30"
    return ">30"


def features(title: str, pan_urls: list[str] | None = None,
             content: str = "") -> dict[str, str]:
    """把标题/资源抽成离散特征（全部是"怎么写/选什么"层面的可泛化信号）。"""
    t = title or ""
    f = {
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
    return f


def _winsor(vals: list[float], p: float = 0.95) -> list[float]:
    if len(vals) < 20:
        return vals
    vals = sorted(vals)
    cap = vals[int(len(vals) * p)]
    return [min(v, cap) for v in vals]


def rebuild(days: int = 180, top_examples: int = 60) -> dict:
    """从 redian 的高阅读资源稿重建记忆。返回统计摘要。"""
    from sources.redian_source import connect_redian

    cutoff = time.time() - days * 86400
    rows = []
    try:
        with connect_redian() as c:
            c.row_factory = sqlite3.Row
            for r in c.execute(
                    "SELECT id, title, read_num, publish_at, pan_urls, created_at "
                    "FROM wechat_articles WHERE read_num>0 AND COALESCE(pan_urls,'')<>'' "
                    "AND title<>'' ORDER BY read_num DESC LIMIT 5000"):
                ts = 0.0
                try:
                    ts = float(r["created_at"] or 0)
                except Exception:  # noqa: BLE001
                    ts = 0.0
                if ts and ts < cutoff:
                    continue
                rows.append(dict(r))
    except Exception as e:  # noqa: BLE001
        _log(f"  ! 记忆重建读取 redian 失败: {e}")
        return {"ok": False, "error": str(e)}

    if len(rows) < 30:
        _log(f"  ! 记忆重建样本不足({len(rows)} 篇), 保留旧记忆")
        return {"ok": False, "error": f"样本不足({len(rows)})"}

    raw_reads = [float(r["read_num"] or 0) for r in rows]
    # ★ 用 log1p 的均值，不用中位数：这里要学的是"能不能跑出量"（上限），
    #   中位阅读只有 11，会让所有模式挤在 50 分附近失去区分度；
    #   log 均值既保留量级，又不会被单篇 10w+ 带偏。
    logs = [math.log1p(v) for v in raw_reads]
    base_log = statistics.mean(logs) if logs else 0.0
    base = statistics.median(raw_reads) or 1.0
    buckets: dict[tuple[str, str], list[tuple[float, float]]] = {}
    ex = []
    for r, read, lg in zip(rows, raw_reads, logs):
        fs = features(r["title"], (r["pan_urls"] or "").split(), "")
        for dim, val in fs.items():
            buckets.setdefault((dim, val), []).append((read, lg))
        ex.append({"article_id": r["id"], "title": r["title"],
                   "read_num": int(r["read_num"] or 0),
                   "category": fs["category"], "features": fs})

    now = time.time()
    stats = []
    for (dim, val), vals in buckets.items():
        n = len(vals)
        if n < 3:
            continue
        med = statistics.median(v for v, _ in vals)
        metric = statistics.mean(lg for _, lg in vals)
        lift = max(-2.0, min(2.0, metric - base_log))
        score = max(0.0, min(100.0, 50.0 + 25.0 * lift))
        conf = min(1.0, n / 20.0)
        stats.append((dim, val, n, med, score, conf, now))

    ex.sort(key=lambda x: -x["read_num"])
    seen_res, kept = set(), []
    for e in ex:
        key = re.sub(r"\s+", "", e["title"].lower())
        if key in seen_res:
            continue
        seen_res.add(key)
        kept.append(e)
        if len(kept) >= top_examples:
            break

    with _conn() as c:
        c.execute("DELETE FROM feature_stats")
        c.executemany(
            "INSERT INTO feature_stats(dim,value,n,read_med,score,conf,updated_at) "
            "VALUES (?,?,?,?,?,?,?)", stats)
        c.execute("DELETE FROM examples")
        c.executemany(
            "INSERT INTO examples(article_id,title,read_num,category,features,ts) "
            "VALUES (?,?,?,?,?,?)",
            [(e["article_id"], e["title"], e["read_num"], e["category"],
              json.dumps(e["features"], ensure_ascii=False), now) for e in kept])
        c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('last_rebuild',?)",
                  (str(now),))
        c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('baseline',?)",
                  (str(base),))
        c.commit()

    _log(f"  · 记忆已重建: {len(rows)} 篇样本 / {len(stats)} 条特征 / 基线中位 {base:.0f}")
    own = _recompute_own()
    return {"ok": True, "samples": len(rows), "features": len(stats) + own,
            "baseline": base, "examples": len(kept)}


_STATS_CACHE: tuple[tuple, float, dict] = ((None, 0), 0.0, {})


def _load_stats() -> dict[tuple[str, str], dict]:
    """读特征表；进程内缓存 60s —— 一次决策会为几十个候选反复查同一张表。

    ★ 缓存键带文件路径 + mtime：测试/多库切换时不会串味，重建后 mtime 变了自动失效。
    """
    global _STATS_CACHE
    p = memory_path()
    try:
        key = (str(p), p.stat().st_mtime)
    except Exception:  # noqa: BLE001
        key = (str(p), 0.0)
    now = time.time()
    if _STATS_CACHE[0] == key and now - _STATS_CACHE[1] < 60 and _STATS_CACHE[2]:
        return _STATS_CACHE[2]
    try:
        with _conn() as c:
            st = {(r["dim"], r["value"]): dict(r)
                  for r in c.execute("SELECT * FROM feature_stats")}
    except Exception:  # noqa: BLE001
        st = {}
    _STATS_CACHE = (key, now, st)
    return st


def _recompute_own() -> int:
    """把本号真实阅读数据也学成 `own_` 特征（n>=5 才生效；res_key 允许 n>=2）。"""
    with _conn() as c:
        rows = list(c.execute(
            "SELECT title, read_num, COALESCE(res_key,'') AS res_key, "
            "COALESCE(account_id,0) AS account_id "
            "FROM outcomes WHERE read_num>0"))
        c.execute("DELETE FROM feature_stats WHERE dim LIKE 'own_%'")
    if len(rows) < 5:
        return 0
    logs = [math.log1p(r["read_num"] or 0) for r in rows]
    base_log = statistics.mean(logs)
    buckets: dict[tuple[str, str], list[tuple[float, float]]] = {}
    for r, lg in zip(rows, logs):
        fs = features(r["title"])
        if r["res_key"]:
            fs["res_key"] = str(r["res_key"])
        aid = int(r["account_id"] or 0)
        if aid:
            # 账号×类目/题材/资源：同题材在哪个号跑得动，这是分配选题的关键信号
            fs[f"acct_{aid}_category"] = fs["category"]
            fs[f"acct_{aid}_resource_type"] = fs["resource_type"]
            fs[f"acct_{aid}_topic"] = fs["topic"]
            if r["res_key"]:
                fs[f"acct_{aid}_res_key"] = str(r["res_key"])
        for dim, val in fs.items():
            buckets.setdefault((dim, val), []).append((float(r["read_num"] or 0), lg))
    stats = []
    now = time.time()
    for (dim, val), vals in buckets.items():
        n = len(vals)
        if "res_key" in dim or dim.endswith("_topic") or dim == "topic":
            min_n = 2
        elif dim.endswith("_category") or dim.endswith("_resource_type") or dim in ("category", "resource_type"):
            min_n = 3
        else:
            min_n = 5
        if n < min_n:
            continue
        med = statistics.median(v for v, _ in vals)
        metric = statistics.mean(lg for _, lg in vals)
        lift = max(-2.0, min(2.0, metric - base_log))
        score = max(0.0, min(100.0, 50.0 + 25.0 * lift))
        conf = min(1.0, n / (5.0 if ("res_key" in dim or "topic" in dim) else 20.0))
        stats.append(("own_" + dim, val, n, med, score, conf, now))
    with _conn() as c:
        c.executemany(
            "INSERT OR REPLACE INTO feature_stats"
            "(dim,value,n,read_med,score,conf,updated_at) VALUES (?,?,?,?,?,?,?)", stats)
        c.commit()
    return len(stats)


def score(title: str, pan_urls: list[str] | None = None,
          account_id: int | None = None, res_key: str = "") -> tuple[float, str, float]:
    """给一个候选标题打"数据记忆分" 0-100，返回 (score, note, conf)。

    有本号真实阅读数据（`own_` 特征）时，按 0.6/0.4 与同行模式混合；
    `res_key` 只查本号历史（同一个网盘资源跑出过量 = 最强信号）。
    没有足够样本时返回 (50, "无记忆样本", 0) —— 调用方应把 conf=0 的因子降权。
    """
    st = _load_stats()
    if not st:
        return 50.0, "无记忆样本(先跑 memory --rebuild)", 0.0
    fs = features(title, pan_urls)
    if res_key:
        fs["res_key"] = str(res_key)
    parts, wsum, nsum = [], 0.0, 0
    for dim, val in fs.items():
        w = DIM_WEIGHTS.get(dim, 0.0)
        if w <= 0:
            continue
        peer = st.get((dim, val)) if dim != "res_key" else None
        own = st.get((OWN_PREFIX + dim, val))
        # 账号×类目/资源：优先用"这个号自己的历史"，没有再用全号汇总
        acct_own = None
        if account_id and dim in ("category", "resource_type", "topic", "res_key"):
            adim = f"acct_{int(account_id)}_{dim}"
            acct_own = st.get((OWN_PREFIX + adim, val))
            need = 2 if dim in ("res_key", "topic") else 3
            if not (acct_own and acct_own["n"] >= need):
                acct_own = None
        use = []
        if peer and peer["n"] >= MIN_N:
            use.append((peer, 0.4))
        chosen = acct_own or own
        if chosen and chosen["n"] >= (2 if dim in ("res_key", "topic") else MIN_N):
            # 本号样本少时按置信度衰减，避免 2~3 篇就把分数拉死
            use.append((chosen, 0.6 * float(chosen["conf"] or 0)))
        if not use:
            continue
        tw = sum(x[1] for x in use) or 1.0
        s = sum(row["score"] * wt for row, wt in use) / tw
        n = max(int(row["n"]) for row, _ in use)
        tag = ("own@" + str(account_id)) if chosen is acct_own else (
            "own" if chosen else "peer")
        parts.append((s, w, dim, val, n, tag))
        wsum += w
        nsum += n
    if not parts or wsum <= 0:
        return 50.0, "无记忆样本", 0.0
    sc = sum(p[0] * p[1] for p in parts) / wsum
    conf = min(1.0, nsum / 60.0)
    parts.sort(key=lambda x: x[1] * abs(x[0] - 50), reverse=True)
    note = "; ".join(f"{d}={v} {s:.0f}分(n={n},{tag})"
                     for s, w, d, v, n, tag in parts[:3])
    return round(sc, 1), note, round(conf, 2)


def explain(title: str, pan_urls: list[str] | None = None) -> list[dict]:
    """逐维列出匹配到的记忆，供 CLI 展示。"""
    st = _load_stats()
    fs = features(title, pan_urls)
    out = []
    for dim, val in fs.items():
        row = st.get((dim, val))
        out.append({"dim": dim, "value": val,
                    "n": int(row["n"]) if row else 0,
                    "score": round(float(row["score"]), 1) if row else None,
                    "read_med": round(float(row["read_med"]), 0) if row else None})
    return out


def prompt_hints(title: str, pan_urls: list[str] | None = None,
                 limit: int = 3) -> str:
    """给洗稿 prompt 的"同类高阅读标题模式"提示（只学句式，不照抄）。"""
    cat = _category(title)
    try:
        with _conn() as c:
            rows = list(c.execute(
                "SELECT title, read_num FROM examples WHERE category=? "
                "ORDER BY read_num DESC LIMIT ?", (cat, limit)))
            if not rows:
                rows = list(c.execute(
                    "SELECT title, read_num FROM examples ORDER BY read_num DESC LIMIT ?",
                    (limit,)))
    except Exception:  # noqa: BLE001
        return ""
    if not rows:
        return ""
    titles = "；".join(f"「{r['title'][:30]}」" for r in rows)
    return (f"同类高阅读标题示例（只学句式和节奏，禁止照抄）：{titles}。"
            f"标题控制在 15-22 字，优先把「资源名+用途+入口」说清楚。")


def record_outcomes(rows: list[dict]) -> int:
    """批量写入本号阅读数据（dict: task_id/account_id/title/read_num/category）。"""
    n = 0
    with _conn() as c:
        for r in rows:
            try:
                tid = int(r.get("task_id") or 0)
                read = int(r.get("read_num") or 0)
            except Exception:  # noqa: BLE001
                continue
            title = (r.get("title") or "").strip()
            if not tid or not title:
                continue
            cat = (r.get("category") or _category(title)).strip()
            c.execute("INSERT OR REPLACE INTO outcomes"
                      "(task_id,account_id,title,read_num,category,res_key,ts) "
                      "VALUES (?,?,?,?,?,?,?)",
                      (tid, int(r.get("account_id") or 0), title, read, cat,
                       r.get("res_key") or "", time.time()))
            n += 1
        c.commit()
    _recompute_own()
    _log(f"  · 已写入 {n} 条本号阅读数据")
    return n


def import_outcomes(csv_path: str) -> int:
    """导入本号真实阅读数据：task_id,account_id,title,read_num[,category]。

    有真实数据后，后续可把 `own_` 前缀的统计混入 score；当前先落库，
    避免"没有发布数据就假装在学习"。
    """
    n = 0
    with open(csv_path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            try:
                tid = int(float(row.get("task_id") or 0))
                read = int(float(row.get("read_num") or 0))
            except Exception:  # noqa: BLE001
                continue
            title = (row.get("title") or "").strip()
            if not tid or not title:
                continue
            cat = (row.get("category") or _category(title)).strip()
            with _conn() as c:
                c.execute("INSERT OR REPLACE INTO outcomes"
                          "(task_id,account_id,title,read_num,category,res_key,ts) "
                          "VALUES (?,?,?,?,?,?,?)",
                          (tid, int(float(row.get("account_id") or 0)), title,
                           read, cat, row.get("res_key") or "", time.time()))
                c.commit()
            n += 1
    _recompute_own()
    _log(f"  · 已导入 {n} 条本号阅读数据")
    return n


def maybe_rebuild(max_age_h: float = 20.0) -> bool:
    """cron 每天调一次：距上次重建超过 max_age_h 才重建。"""
    try:
        with _conn() as c:
            row = c.execute("SELECT value FROM meta WHERE key='last_rebuild'").fetchone()
        last = float(row["value"]) if row else 0.0
    except Exception:  # noqa: BLE001
        last = 0.0
    if time.time() - last < max_age_h * 3600:
        return False
    res = rebuild()
    return bool(res.get("ok"))


def summary(top: int = 8) -> dict:
    st = _load_stats()
    with _conn() as c:
        last = c.execute("SELECT value FROM meta WHERE key='last_rebuild'").fetchone()
        base = c.execute("SELECT value FROM meta WHERE key='baseline'").fetchone()
        ex = list(c.execute("SELECT title,read_num,category FROM examples "
                            "ORDER BY read_num DESC LIMIT ?", (top,)))
        own = c.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0]
    rows = [r for r in st.values() if r["n"] >= MIN_N]
    rows.sort(key=lambda r: (r["score"], r["n"]), reverse=True)
    return {"last_rebuild": float(last["value"]) if last else 0.0,
            "baseline": float(base["value"]) if base else 0.0,
            "features": len(rows), "examples": [dict(r) for r in ex],
            "outcomes": own,
            "top": [dict(r) for r in rows[:top]]}
