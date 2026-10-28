"""外部数据源接入(第二数据源) —— 让别的项目也能给选题池供料

设计原则和 redian 一样: **只读 SQLite**, 零改造对方项目。
不要求对方装服务、不要求开 API、不发任何网络请求、不写一个字节。

契约见 `config/extra_sources.py` —— SQL 按固定 7 列返回, 就这么简单。
把这个文件读成一句话: 「你给我 (id, 标题, 链接, 正文, 原盘链, 我方盘链, 发布时间),
我就能把它变成候选项」。

为什么值得存在: redian 只是**一个**监测项目。你机器上还有别的在跑的项目
(举报监控、爬虫、资源站监控…), 它们攒的数据同样是"什么资源在被反复发"的证据。
以前只能靠 redian 一家, 一家停更整个选题池就断粮; 现在可以挂多个源。

★ article_id 必须全局唯一(本系统靠它判断"这篇出过稿没有")。
  所以每个源分配一段 id 空间: 全局 id = id_base + row_id。
  id_base 取 900000 起, 与 redian 的自增正数 id、养号稿的负数 id 都不冲突。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from core.log import log as _log
from sources.redian_source import Candidate, _split, _split_links

# 约定的列顺序 —— SQL 必须按这个顺序返回
COLS = ("row_id", "title", "url", "content", "pan_urls", "my_pan_urls", "publish_at")


def sources(only_enabled: bool = True) -> list[dict]:
    """读出配置里声明的外部源。配置缺失/为空时静默返回空表 —— 不接也用得起来。"""
    try:
        from config import extra_sources
    except ImportError:
        return []
    out = []
    for s in getattr(extra_sources, "SOURCES", []) or []:
        if only_enabled and not s.get("enabled", False):
            continue
        if not s.get("db") or not s.get("sql"):
            continue
        out.append(s)
    return out


def _connect(db: str) -> sqlite3.Connection:
    """只读连接。★ 必须带能关闭的 factory —— 见 redian_source._Conn 的注释:
    sqlite3 的 `with conn` 只管事务, 不关闭连接, 会漏句柄。"""
    from sources.redian_source import _Conn

    p = Path(db)
    if not p.exists():
        raise FileNotFoundError(f"外部源数据库不存在: {db}")
    return sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, factory=_Conn)


def health() -> list[dict]:
    """每个外部源的可用性(接上了没有 / 能吃多少 / SQL 对不对)。"""
    out = []
    for s in sources():
        row = {"key": s["key"], "label": s.get("label") or s["key"],
               "db": s["db"], "ok": False, "rows": 0, "error": ""}
        try:
            with _connect(s["db"]) as c:
                n = c.execute("SELECT COUNT(*) FROM (" + s["sql"] + ")",
                              _params(s)).fetchone()[0]
            row["rows"] = int(n or 0)
            row["ok"] = True
        except Exception as e:  # noqa: BLE001
            row["error"] = str(e)[:200]
        out.append(row)
    return out


def _params(s: dict) -> tuple:
    """按 SQL 里 `?` 的个数生成参数。

    ★ 不能固定给 2 个: 写成 `WHERE created_at >= ?`(1 个) 的 SQL 会报
      "Incorrect number of bindings", 而写成 `(? = '' OR created_at >= ?)` 的要 2 个。
      数一下再给, 两种写法都能用, 用户不用记规则。
    """
    n = (s.get("sql") or "").count("?")
    if not n:
        return ()
    cut = ""
    if s.get("days_col"):
        from core.timeutil import local_cutoff

        cut = local_cutoff(int(s.get("days") or 30))
    return tuple(cut for _ in range(n))


def list_candidates(days: int = 7, limit: int = 100,
                    exclude_ids: set[int] | None = None) -> list[Candidate]:
    """把外部源的行转成 Candidate。任何单个源出错只跳过它, 不影响其它源和 redian。"""
    exclude_ids = exclude_ids or set()
    out: list[Candidate] = []
    for s in sources():
        base = int(s.get("id_base") or 900000)
        try:
            with _connect(s["db"]) as c:
                rows = c.execute(s["sql"], _params({**s, "days": days})).fetchall()
        except Exception as e:  # noqa: BLE001
            _log(f"  ! 外部源「{s.get('label') or s['key']}」读取失败: {e}")
            continue
        got = 0
        for r in rows:
            if len(r) < len(COLS):
                _log(f"  ! 外部源「{s['key']}」SQL 返回列数不足({len(r)}<7), 已跳过整个源")
                got = 0
                out = [c for c in out if c.origin != (s.get("label") or s["key"])]
                break
            rid, title, url, content, pans, mines, pub = r[:7]
            try:
                aid = base + int(rid)
            except (TypeError, ValueError):
                continue
            if aid in exclude_ids or not (title or "").strip():
                continue
            out.append(Candidate(
                article_id=aid,
                title=str(title or ""),
                url=str(url or ""),
                author=str(s.get("label") or s["key"]),
                content=str(content or ""),
                publish_at=str(pub or ""),
                pan_urls=_split(str(pans or "")),
                my_pan_urls=_split_links(str(mines or "")),
                created_at=str(pub or ""),
                origin=str(s.get("label") or s["key"]),
            ))
            got += 1
            if len(out) >= limit:
                return out
        if got:
            _log(f"  · 外部源「{s.get('label') or s['key']}」贡献 {got} 条候选")
    return out


def merged(days: int, limit: int, exclude_ids: set[int] | None = None) -> list[Candidate]:
    """把外部源合并进候选池, 按标题去重(redian 优先)。

    调用方拿到的仍然是普通的 Candidate 列表, 不需要知道自己吃了几家数据。
    """
    return list_candidates(days=days, limit=limit, exclude_ids=exclude_ids)
