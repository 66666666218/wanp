"""SQLite 存储层。

选 SQLite 的理由：Phase 1 是单机采集分析，**零运维**比并发重要；
schema 与 repository 接口保持中立，将来换 PostgreSQL 只需替换本文件。

工程纪律（照抄 redian 的教训）：
    * **幂等**：所有写入都是 upsert，重复采集只更新不重复插入；
    * **原始留存**：`feed.raw_json` 保留采集时的原始响应，
      因为分析口径会迭代，没有原始数据就要重新采集；
    * **失败要留痕**：`collect_run` 记录限流次数，用于反推平台配额。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator

from qqdrive.models.entities import (
    Board,
    Channel,
    CollectRun,
    Feed,
    ResourceLink,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS channel (
    guild_id          TEXT PRIMARY KEY,
    name              TEXT NOT NULL DEFAULT '',
    profile           TEXT NOT NULL DEFAULT '',
    member_count      INTEGER NOT NULL DEFAULT 0,
    guild_number      TEXT NOT NULL DEFAULT '',
    share_url         TEXT NOT NULL DEFAULT '',
    joined            INTEGER NOT NULL DEFAULT 0,
    enabled           INTEGER NOT NULL DEFAULT 1,
    last_collected_at INTEGER,
    created_at        INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS board (
    guild_id   TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    name       TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (guild_id, channel_id)
);

CREATE TABLE IF NOT EXISTS feed (
    feed_id          TEXT PRIMARY KEY,
    guild_id         TEXT NOT NULL,
    author           TEXT NOT NULL DEFAULT '',
    author_id        TEXT NOT NULL DEFAULT '',
    title            TEXT NOT NULL DEFAULT '',
    content          TEXT NOT NULL DEFAULT '',
    feed_type        INTEGER NOT NULL DEFAULT 0,
    channel_id       TEXT NOT NULL DEFAULT '',
    channel_name     TEXT NOT NULL DEFAULT '',
    images           INTEGER NOT NULL DEFAULT 0,
    comment_count    INTEGER NOT NULL DEFAULT 0,
    prefer_count     INTEGER NOT NULL DEFAULT 0,
    create_time      INTEGER NOT NULL DEFAULT 0,
    create_time_str  TEXT NOT NULL DEFAULT '',
    share_url        TEXT NOT NULL DEFAULT '',
    detail_fetched   INTEGER NOT NULL DEFAULT 0,
    collected_at     INTEGER NOT NULL DEFAULT 0,
    raw_json         TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_feed_guild ON feed(guild_id, create_time DESC);
CREATE INDEX IF NOT EXISTS idx_feed_detail ON feed(detail_fetched);

CREATE TABLE IF NOT EXISTS resource_link (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    feed_id        TEXT NOT NULL,
    guild_id       TEXT NOT NULL,
    kind           TEXT NOT NULL,
    pan_type       TEXT NOT NULL DEFAULT 'unknown',
    display_text   TEXT NOT NULL DEFAULT '',
    raw            TEXT NOT NULL,
    resolve_status TEXT NOT NULL DEFAULT 'pending',
    pwd_id         TEXT NOT NULL DEFAULT '',
    share_url      TEXT NOT NULL DEFAULT '',
    resolve_reason TEXT NOT NULL DEFAULT '',
    resolved_at    INTEGER,
    UNIQUE (feed_id, kind, raw)
);
CREATE INDEX IF NOT EXISTS idx_link_status ON resource_link(resolve_status);
CREATE INDEX IF NOT EXISTS idx_link_guild ON resource_link(guild_id, pan_type);

CREATE TABLE IF NOT EXISTS publish_record (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id     TEXT NOT NULL,
    channel_id   TEXT NOT NULL,
    resource_key TEXT NOT NULL,
    resource_name TEXT NOT NULL DEFAULT '',
    feed_id      TEXT NOT NULL DEFAULT '',
    share_url    TEXT NOT NULL DEFAULT '',
    published_at INTEGER NOT NULL,
    UNIQUE (guild_id, channel_id, resource_key)
);
CREATE INDEX IF NOT EXISTS idx_pub_key ON publish_record(guild_id, channel_id);

CREATE TABLE IF NOT EXISTS publish_survival (
    guild_id     TEXT NOT NULL,
    channel_id   TEXT NOT NULL,
    resource_key TEXT NOT NULL,
    feed_id      TEXT NOT NULL DEFAULT '',
    resource_name TEXT NOT NULL DEFAULT '',
    alive        INTEGER NOT NULL DEFAULT 1,
    checked_at   INTEGER NOT NULL,
    PRIMARY KEY (guild_id, channel_id, resource_key)
);

CREATE TABLE IF NOT EXISTS publish_blocklist (
    guild_id   TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    reason     TEXT NOT NULL DEFAULT '',
    blocked_at INTEGER NOT NULL,
    PRIMARY KEY (guild_id, channel_id)
);

--: 「可发版块台账」—— **发成功过的版块**。
--:
--: 为什么需要它：`PUBLISH_ALLOWED_GUILDS` 是**静态**白名单（写在 .env 里），
--: 新发现的频道进不来。而版块接口**不返回权限信息**，只能"撞一次记一次"。
--: 于是把"撞成功"的那一次落库，daily 下次就能自动投到它 —— 这就是"每天发新的频道"。
--:
--: ⚠️ 它是**护栏的第二个来源，不是护栏的替代**：`PublishGuard` 仍然 fail-closed，
--:    只是放行集合 = 环境白名单 ∪ 本表 state='ok' 的频道。没记录 = 不放行。
CREATE TABLE IF NOT EXISTS publish_target (
    guild_id    TEXT NOT NULL,
    channel_id  TEXT NOT NULL,
    name        TEXT NOT NULL DEFAULT '',
    state       TEXT NOT NULL DEFAULT 'ok',   -- ok / retired
    ok_count    INTEGER NOT NULL DEFAULT 0,
    fail_count  INTEGER NOT NULL DEFAULT 0,
    note        TEXT NOT NULL DEFAULT '',
    first_ok_at INTEGER NOT NULL DEFAULT 0,
    last_ok_at  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, channel_id)
);

CREATE TABLE IF NOT EXISTS collect_run (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id        TEXT NOT NULL,
    started_at      INTEGER NOT NULL,
    finished_at     INTEGER,
    list_requests   INTEGER NOT NULL DEFAULT 0,
    detail_requests INTEGER NOT NULL DEFAULT 0,
    comment_requests INTEGER NOT NULL DEFAULT 0,
    feeds_new       INTEGER NOT NULL DEFAULT 0,
    feeds_updated   INTEGER NOT NULL DEFAULT 0,
    rate_limited    INTEGER NOT NULL DEFAULT 0,
    errors_json     TEXT NOT NULL DEFAULT '[]'
);
"""

#: `channel.join_source` 的取值 —— 「已加入」这个状态是**怎么来的**。
#:
#: 为什么必须记：`sync_joined()` 是把云端「我加入的频道」当真相拉回来的，
#: 而多号之后**每个号的列表都不一样**（里面混着用户自己的个人订阅：
#: 相亲交友群、编程技术群……）。那些频道我们**从没主动加过**，却被并进了
#: 投放池，于是拿一个名额去换一次 `当前暂无权限`（2026-10-17 实测两条）。
#:
#: 三档语义：
#:   · `SELF` —— 我方 `join-guild` 成功（prospector 纳新 / tools/join_pool.py）
#:   · `SYNC` —— 只是**在某个号的云端列表里看到**，没走我方加入动作
#:   · `""`   —— 本列上线前的历史数据，**视同可信**（不静默缩小现有池子）
JOIN_SOURCE_SELF = "self"
JOIN_SOURCE_SYNC = "sync"


def midnight(ts: int | None = None) -> int:
    """某个时刻所在**当地日**的零点（"今天已发几条"要按本机日界算）。

    用本地时区而不是 UTC：运维看的是墙上的钟，"今天"就该是本地的一天。
    """
    lt = time.localtime(ts if ts is not None else time.time())
    return int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday,
                            0, 0, 0, 0, 0, -1)))


class Store:
    """数据访问层。"""

    #: 建库/迁移的**进程内**互斥锁。
    #:
    #: ⚠️ 不并发会真出问题（2026-10-17 实测，4 线程首建空库 12/12 必现）：
    #: `PRAGMA journal_mode=WAL` 要把库从 rollback 日志切到 WAL，需要短暂独占；
    #: 与此同时另一个连接正在跑 `executescript(SCHEMA)`，就会拿到
    #: `sqlite3.OperationalError: attempt to write a readonly database`
    #: —— **不是权限问题**，是日志模式切换与写事务撞在一起。
    #: 运营台每个 HTTP 请求都会新开一个 `Store`，首屏几个面板又是并行拉的，
    #: 于是"第一次打开页面就报错、刷新一下又好了"。
    _INIT_LOCK = threading.Lock()

    def __init__(self, path: str) -> None:
        self.path = path
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._conn = sqlite3.connect(path, timeout=10.0)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        """建表 + 补列。加锁重试 —— 跨进程（计划任务 vs 运营台）也不会撞。"""
        last: Exception | None = None
        for attempt in range(5):
            try:
                with self._INIT_LOCK:
                    self._conn.execute("PRAGMA busy_timeout=10000")
                    self._conn.execute("PRAGMA journal_mode=WAL")
                    self._conn.executescript(SCHEMA)
                    self._migrate()
                    self._conn.commit()
                return
            except sqlite3.OperationalError as exc:
                # 只对"抢锁/日志模式"这类瞬时错误重试；真坏了要立刻抛出去
                msg = str(exc).lower()
                if not any(k in msg for k in ("readonly", "locked", "busy")):
                    raise
                last = exc
                time.sleep(0.05 * (attempt + 1))
        if last is not None:
            raise last

    #: 后加的列 (表, 列名, 列定义) —— SQLite 不会自动补，必须显式 ADD COLUMN
    _LATER_COLUMNS: tuple[tuple[str, str, str], ...] = (
        ("collect_run", "comment_requests", "INTEGER NOT NULL DEFAULT 0"),
        ("channel", "join_error", "TEXT NOT NULL DEFAULT ''"),
        #: 加入时刻 —— 「每天最多加几个」的唯一依据（见 joined_today）
        ("channel", "joined_at", "INTEGER NOT NULL DEFAULT 0"),
        #: 「已加入」的**来源** —— 决定它算不算投放目标（见 `join_source`）。
        #: 空串 = 本列上线前就已在池里的历史数据，**视同可信**（不静默改变现有池子）。
        ("channel", "join_source", "TEXT NOT NULL DEFAULT ''"),
        #: 「同名异写」判重键 —— 同一个资源换了个前缀（编号/日期/版本）就是另一个
        #: `resource_key`，只按它判会**各发一次**。见 services/dedupe.py。
        ("publish_record", "dedupe_key", "TEXT NOT NULL DEFAULT ''"),
    )

    def _migrate(self) -> None:
        """给已存在的老库补上后加的列。

        不做版本表 —— 我们只加列、不改列，用 `PRAGMA table_info` 判断即可。
        """
        for table, column, decl in self._LATER_COLUMNS:
            cols = {r[1] for r in self._conn.execute(f"PRAGMA table_info({table})")}
            if column not in cols:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")

    # --- 生命周期 ---

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        try:
            yield self._conn
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    # --- channel ---

    def upsert_channel(self, ch: Channel, *, join_source: str = "") -> None:
        """写入/更新频道。

        ⚠️ **`joined` 只升不降**。实测踩过：`discover()` 会把搜索结果逐个 upsert，
        而搜索出来的 `Channel` 默认 `joined=False` —— 于是**把我们已加入的频道
        改回了"没加入"**（实测 29 → 23），后面"采集新频道 / 挑投放目标"全都
        看不见它们。
        **只看到过 ≠ 没加入**。要真正摘掉，走 `reconcile_joined()`（以云端列表为准）。

        Args:
            join_source: 这次 upsert 顺带把频道标成"已加入"时，**顺带记下来源**。
                `sync_joined()` 传 `JOIN_SOURCE_SYNC` —— 因为云端列表是先 upsert
                再 reconcile 的，0→1 这个瞬间发生在**这里**，reconcile 看不到。
                ⚠️ 只在**本来没加入 → 现在加入**时生效：已经在池里的频道不会被
                改标签（否则 `self` 会被下一次同步降级成 `sync`，从池子里消失）。
        """
        stamp = int(ch.joined) == 1 and bool(join_source)
        with self.tx() as c:
            c.execute(
                """INSERT INTO channel (guild_id,name,profile,member_count,guild_number,
                                        share_url,joined,enabled,last_collected_at,created_at,
                                        join_error,join_source)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(guild_id) DO UPDATE SET
                     name=excluded.name, profile=excluded.profile,
                     member_count=excluded.member_count, guild_number=excluded.guild_number,
                     share_url=excluded.share_url,
                     joined=CASE WHEN excluded.joined=1 THEN 1 ELSE channel.joined END,
                     join_source=CASE WHEN channel.joined=1 THEN channel.join_source
                                      WHEN excluded.joined=1 AND excluded.join_source<>''
                                      THEN excluded.join_source
                                      ELSE channel.join_source END""",
                (ch.guild_id, ch.name, ch.profile, ch.member_count, ch.guild_number,
                 ch.share_url, int(ch.joined), int(ch.enabled), ch.last_collected_at,
                 ch.created_at, ch.join_error, join_source if stamp else ""),
            )

    def reconcile_joined(self, joined_ids: set[str], *, demote: bool = True,
                         source: str = JOIN_SOURCE_SYNC) -> int:
        """以「我加入的频道」云端列表为准，双向校正 `joined`。

        返回被改成 0 的频道数（= 我们已经不在里面的）。

        Args:
            demote: 是否允许做"减"。调用方在**列表不完整**时必须传 False ——
                半个答案只加不减（详见 `Prospector.sync_joined`）。

        ⚠️ 这是**唯一**能把 `joined` 降回 0 的地方 —— 别的路径只升不降，
        因为"没在搜索结果里看到"不等于"退出了"。

        ⚠️ **`joined_ids` 必须是"所有号"的并集**，不能是某一个号的列表。
        多号之后每个号的列表各不相同（还混着各自的历史个人订阅），
        拿单号视角做双向校正会把**别的号能发的频道**判成"已退出"
        （2026-10-17 实测：65→66→85→86 来回荡）。见 `Prospector.sync_joined`。

        ⚠️ **空集合不许校正**：所有号都拉取失败时并集是空的，
        照做会把整个池子一次清空（fail-open 到了最坏的方向）。调用方必须先判空。
        """
        if not joined_ids:
            return 0
        cur = self._conn.execute("SELECT guild_id FROM channel WHERE joined=1")
        have = {str(r[0]) for r in cur}
        gone = (have - joined_ids) if demote else set()
        now = int(time.time())
        with self.tx() as c:
            for gid in joined_ids:
                # ⚠️ 判据必须是**旧的 `joined` 值**（SQLite 的 UPDATE 表达式取的是改前那行）。
                # ⚠️ `joined_at` 的 `OR joined_at>0` 分支是**额度保护**，不能删：
                #    多号下这里会来回改写 joined（降级 → 下一轮又被别的号并回来），
                #    少了它每次并回来都会被记成"今天加入的"，
                #    直接把 `今日已加入 X/10` 的入群额度吃光。
                # ⚠️ `join_source` 只在 **0→1 那一刻**定型：已经在池里的频道
                #    不能被"同步发现"这个动作重新贴标签（那会把 SELF 降级成 SYNC，
                #    下一轮它就从投放池里消失了）。
                c.execute(
                    """UPDATE channel
                          SET joined=1,
                              joined_at=CASE WHEN joined=1 OR joined_at>0
                                             THEN joined_at ELSE ? END,
                              join_source=CASE WHEN joined=1 THEN join_source ELSE ? END
                        WHERE guild_id=?""", (now, source, gid))
            for gid in gone:
                c.execute("UPDATE channel SET joined=0 WHERE guild_id=?", (gid,))
        return len(gone)

    def get_channel(self, guild_id: str) -> Channel | None:
        row = self._conn.execute(
            "SELECT * FROM channel WHERE guild_id=?", (guild_id,)
        ).fetchone()
        return _row_to_channel(row) if row else None

    def list_channels(self, *, enabled_only: bool = False) -> list[Channel]:
        sql = "SELECT * FROM channel"
        if enabled_only:
            sql += " WHERE enabled=1"
        sql += " ORDER BY member_count DESC"
        return [_row_to_channel(r) for r in self._conn.execute(sql)]

    def record_join_error(self, guild_id: str, error: str) -> None:
        """记下加入失败的原因（空串 = 清掉）。"""
        with self.tx() as c:
            c.execute("UPDATE channel SET join_error=? WHERE guild_id=?",
                      ((error or "")[:200], guild_id))

    def mark_collected(self, guild_id: str, ts: int | None = None) -> None:
        with self.tx() as c:
            c.execute("UPDATE channel SET last_collected_at=? WHERE guild_id=?",
                      (ts or int(time.time()), guild_id))

    def mark_joined(self, guild_id: str, ts: int | None = None, *,
                    source: str = JOIN_SOURCE_SELF) -> None:
        """标记"我们加入了它"并记下**时刻**。

        ⚠️ `joined_at` 是「每天最多加几个」这条上限的**唯一依据**（见 `joined_today`）。
        原先那条上限只作用在单轮里；改成一天跑几轮之后，它会被**静默放大几倍**
        （2 轮 × 10 = 20，4 轮 × 10 = 40）。
        ⚠️ 只在**从未加入 → 已加入**时写 `joined_at`，重复写会把"今天"越推越远。

        ⚠️ `source` 默认 `self`（我方 `join-guild` 成功）—— 凡是真的走了加入动作的
        路径**都**要调到本方法，否则下一轮 `reconcile_joined` 会把它判成 `sync`
        （= 仅"在某个号的列表里看到"），然后它就从投放池里消失了。
        `tools/join_pool.py` 就是踩这个坑的临界点，已同步改。
        """
        with self.tx() as c:
            c.execute(
                """UPDATE channel
                      SET joined=1, join_error='',
                          joined_at=CASE WHEN joined=1 AND joined_at>0
                                         THEN joined_at ELSE ? END,
                          join_source=CASE WHEN ?='self' THEN ?
                                           WHEN join_source='' THEN ?
                                           ELSE join_source END
                    WHERE guild_id=?""",
                (ts or int(time.time()), source, source, source, guild_id))

    def set_join_source(self, guild_id: str, source: str) -> bool:
        """改判某个频道的来源（运维用：把"其实不该投放"的频道降级）。

        ⚠️ 这是**人工判定**的入口，只改标签、不动 `joined` —— 降成 `sync` 之后
        `joined_guild_ids()` 与 `pool_channel_ids()` 都不再放行它。
        返回是否真的改到了行（不存在的频道返回 False）。
        """
        with self.tx() as c:
            cur = c.execute("UPDATE channel SET join_source=? WHERE guild_id=?",
                            ((source or "")[:16], guild_id))
        return cur.rowcount > 0

    def joined_today(self, ts: int | None = None) -> int:
        """**今天**加入了几个频道（跨进程有效 —— 这是日上限的意义所在）。"""
        return int(self._conn.execute(
            "SELECT COUNT(*) FROM channel WHERE joined=1 AND joined_at>=?",
            (midnight(ts),)).fetchone()[0])

    def published_keys_for(self, targets: list[tuple[str, str]]) -> set[str]:
        """这些目标已经发过的 `resource_key`。

        ⚠️ **选材时必须跳过它们**（2026-10-13 实测）：`pool()` 每轮从盘里
        **顺序取前 N 条**，而发布去重是**按目标**的 —— 第一轮把前 30 条用掉后，
        第二轮 `pi` 从头走全是重复，走到池子尽头就没了。
        **结果是"扩大取材范围"根本不产生新材料，只是反复拿同样那几条。**

        注意是**并集**（这些目标里任一个发过的都跳过），不是逐目标判断：
        这样池子里每一条对**每个**目标都是新的，一圈下来不会有空转。
        代价是同一个资源不会在同一轮里发给两个目标 —— 换来的是"每轮都有产出"。
        """
        out: set[str] = set()
        for gid, cid in targets:
            rows = self._conn.execute(
                "SELECT resource_key FROM publish_record WHERE guild_id=? AND channel_id=?",
                (gid, cid)).fetchall()
            out |= {str(r[0]) for r in rows}
        return out

    def published_dedupe_keys_for(self, targets: list[tuple[str, str]]) -> set[str]:
        """这些目标已经发过的 `dedupe_key`（**同名异写**那一层）。

        与 `published_keys_for` 成对使用：只判 `resource_key` 的话，
        `高性价比人生指南` 与 `高性价比人生指南（最新版）` 是两个键、
        会被各发一次。
        """
        out: set[str] = set()
        for gid, cid in targets:
            rows = self._conn.execute(
                "SELECT dedupe_key FROM publish_record WHERE guild_id=? AND channel_id=?",
                (gid, cid)).fetchall()
            out |= {str(r[0]) for r in rows if r[0]}
        return out

    def backfill_dedupe_keys(self, *, only_missing: bool = False) -> int:
        """给发布记录补 `dedupe_key`。

        ⚠️ 不补的后果：已发的那些记录的"另一种写法"仍会被判成新资源再发一次。
        `publish_record` 有 `resource_name`，所以能就地算出来，不用重新采集。

        ⚠️ 默认**重算全部**（`only_missing=False`）而不是只补空缺：
        `dedupe_key` 的算法是会改的（2026-10-14 就从"剥数字"改成"保留数字"
        以拆开分集），只补空缺的话老记录会一直留着**旧口径**的值，
        跟新算法对不上 —— 那等于去重只对老记录失效。
        每次启动重算 100 多行是微不足道的开销，换来的是口径永远一致。
        """
        from qqdrive.services.dedupe import dedupe_key

        sql = "SELECT id, resource_name FROM publish_record WHERE resource_name<>''"
        if only_missing:
            sql += " AND dedupe_key=''"
        rows = self._conn.execute(sql).fetchall()
        if not rows:
            return 0
        with self.tx() as c:
            for rid, name in rows:
                c.execute("UPDATE publish_record SET dedupe_key=? WHERE id=?",
                          (dedupe_key(str(name or "")), int(rid)))
        return len(rows)

    def published_today(self, guild_id: str, channel_id: str,
                        ts: int | None = None) -> int:
        """该目标**今天**已发成功几条。

        ⚠️ 必须查库，不能用进程内计数。实测踩过：`PublishGuard._counts` 是内存字典，
        **进程一退就清零** —— `PUBLISH_DAILY_LIMIT=3` 实际是"每轮 3 条"，
        2 轮就成了每频道每天 6 条。一天跑几轮的话，这个差值会成倍放大。
        """
        return int(self._conn.execute(
            """SELECT COUNT(*) FROM publish_record
                WHERE guild_id=? AND channel_id=? AND published_at>=?""",
            (guild_id, channel_id, midnight(ts))).fetchone()[0])

    def published_since(self, ts: int) -> int:
        """某个时刻之后发成功了多少条（**所有频道合计**）。

        用来算"今天这个号池还剩多少额度" —— 见 `DailyConfig.footprint_per_account`。
        ⚠️ 按账号统计做不到：`publish_record` 没记是哪个号发的（改表要迁移），
        所以这层只能按号池整体算，够用 —— 额度本来就是按号数乘出来的。
        """
        return int(self._conn.execute(
            "SELECT COUNT(*) FROM publish_record WHERE published_at>=?",
            (int(ts),)).fetchone()[0])

    # --- board ---

    def upsert_boards(self, boards: list[Board]) -> int:
        if not boards:
            return 0
        with self.tx() as c:
            c.executemany(
                """INSERT INTO board (guild_id,channel_id,name) VALUES (?,?,?)
                   ON CONFLICT(guild_id,channel_id) DO UPDATE SET name=excluded.name""",
                [(b.guild_id, b.channel_id, b.name) for b in boards],
            )
        return len(boards)

    def list_boards(self, guild_id: str) -> list[Board]:
        return [Board(guild_id=r["guild_id"], channel_id=r["channel_id"], name=r["name"])
                for r in self._conn.execute(
                    "SELECT * FROM board WHERE guild_id=? ORDER BY channel_id", (guild_id,))]

    # --- feed ---

    def upsert_feeds(self, feeds: list[Feed]) -> tuple[int, int]:
        """写入帖子。返回 (新增, 更新)。"""
        if not feeds:
            return (0, 0)
        ids = [f.feed_id for f in feeds]
        existing = {r[0] for r in self._conn.execute(
            f"SELECT feed_id FROM feed WHERE feed_id IN ({','.join('?' * len(ids))})", ids)}
        with self.tx() as c:
            c.executemany(
                """INSERT INTO feed (feed_id,guild_id,author,author_id,title,content,feed_type,
                        channel_id,channel_name,images,comment_count,prefer_count,create_time,
                        create_time_str,share_url,detail_fetched,collected_at,raw_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(feed_id) DO UPDATE SET
                     author=excluded.author, title=excluded.title,
                     content=CASE WHEN excluded.content<>'' THEN excluded.content ELSE feed.content END,
                     feed_type=CASE WHEN excluded.feed_type<>0 THEN excluded.feed_type ELSE feed.feed_type END,
                     channel_id=CASE WHEN excluded.channel_id<>'' THEN excluded.channel_id ELSE feed.channel_id END,
                     channel_name=CASE WHEN excluded.channel_name<>'' THEN excluded.channel_name ELSE feed.channel_name END,
                     images=excluded.images, comment_count=excluded.comment_count,
                     prefer_count=excluded.prefer_count, share_url=excluded.share_url,
                     detail_fetched=MAX(feed.detail_fetched, excluded.detail_fetched),
                     collected_at=excluded.collected_at, raw_json=excluded.raw_json""",
                [(_feed_row(f)) for f in feeds],
            )
        new = len([i for i in ids if i not in existing])
        return (new, len(ids) - new)

    def list_feeds(self, *, guild_id: str | None = None, need_detail: bool = False,
                   limit: int | None = None) -> list[Feed]:
        sql, args = "SELECT * FROM feed", []
        conds = []
        if guild_id:
            conds.append("guild_id=?")
            args.append(guild_id)
        if need_detail:
            conds.append("detail_fetched=0")
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY create_time DESC"
        if limit:
            sql += f" LIMIT {int(limit)}"
        return [_row_to_feed(r) for r in self._conn.execute(sql, args)]

    # --- resource_link ---

    def upsert_links(self, links: list[ResourceLink]) -> int:
        if not links:
            return 0
        with self.tx() as c:
            c.executemany(
                """INSERT INTO resource_link (feed_id,guild_id,kind,pan_type,display_text,raw,
                        resolve_status,pwd_id,share_url,resolve_reason,resolved_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(feed_id,kind,raw) DO UPDATE SET
                     pan_type=excluded.pan_type, display_text=excluded.display_text,
                     resolve_status=excluded.resolve_status, pwd_id=excluded.pwd_id,
                     share_url=excluded.share_url, resolve_reason=excluded.resolve_reason,
                     resolved_at=excluded.resolved_at""",
                [(l.feed_id, l.guild_id, l.kind, l.pan_type, l.display_text, l.raw,
                  l.resolve_status, l.pwd_id, l.share_url, l.resolve_reason, l.resolved_at)
                 for l in links],
            )
        return len(links)

    def list_links(self, *, status: str | None = None, guild_id: str | None = None,
                   limit: int | None = None) -> list[ResourceLink]:
        sql, args = "SELECT * FROM resource_link", []
        conds = []
        if status:
            conds.append("resolve_status=?")
            args.append(status)
        if guild_id:
            conds.append("guild_id=?")
            args.append(guild_id)
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY id DESC"
        if limit:
            sql += f" LIMIT {int(limit)}"
        return [_row_to_link(r) for r in self._conn.execute(sql, args)]

    async def _noop(self) -> None:  # 占位，保持接口形状稳定
        return None

    # --- 发布记录（去重用）---

    def was_published(self, guild_id: str, channel_id: str, resource_key: str) -> bool:
        """这条资源是否已经发到过这个目标。"""
        if not resource_key:
            return False
        row = self._conn.execute(
            "SELECT 1 FROM publish_record WHERE guild_id=? AND channel_id=? AND resource_key=?",
            (guild_id, channel_id, resource_key)).fetchone()
        return row is not None

    def record_publish(self, guild_id: str, channel_id: str, resource_key: str,
                       *, resource_name: str = "", feed_id: str = "",
                       share_url: str = "", dedupe_key: str = "",
                       at: int | None = None) -> None:
        with self.tx() as c:
            c.execute(
                """INSERT INTO publish_record
                     (guild_id,channel_id,resource_key,resource_name,feed_id,share_url,
                      dedupe_key,published_at)
                   VALUES (?,?,?,?,?,?,?,?)
                   ON CONFLICT(guild_id,channel_id,resource_key) DO UPDATE SET
                     resource_name=excluded.resource_name, feed_id=excluded.feed_id,
                     share_url=excluded.share_url, dedupe_key=excluded.dedupe_key,
                     published_at=excluded.published_at""",
                (guild_id, channel_id, resource_key, resource_name, feed_id,
                 share_url, dedupe_key, at or int(time.time())))

    def list_published(self, *, guild_id: str | None = None,
                       channel_id: str | None = None, limit: int = 100) -> list[dict]:
        sql = "SELECT * FROM publish_record"
        args: list[Any] = []
        conds = []
        if guild_id:
            conds.append("guild_id=?"); args.append(guild_id)
        if channel_id:
            conds.append("channel_id=?"); args.append(channel_id)
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in self._conn.execute(sql, args)]

    def record_survival(self, guild_id: str, channel_id: str, resource_key: str,
                        *, feed_id: str = "", resource_name: str = "",
                        alive: bool = True, at: int | None = None) -> None:
        """记录一条已发布帖子的存活状态。

        **这是本项目唯一拿得到的真实反馈** —— 平台不给点赞/评论数，
        但"帖子还在不在"可以查。它能回答"哪个频道愿意留我们的帖"。
        """
        with self.tx() as c:
            c.execute(
                """INSERT INTO publish_survival
                     (guild_id,channel_id,resource_key,feed_id,resource_name,alive,checked_at)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(guild_id,channel_id,resource_key) DO UPDATE SET
                     feed_id=excluded.feed_id, resource_name=excluded.resource_name,
                     alive=excluded.alive, checked_at=excluded.checked_at""",
                (guild_id, channel_id, resource_key, feed_id, resource_name,
                 int(alive), at or int(time.time())))

    def survival_report(self) -> list[dict]:
        """按频道汇总存活率。"""
        rows = self._conn.execute(
            """SELECT guild_id, channel_id, COUNT(*) total,
                      SUM(alive) alive
               FROM publish_survival GROUP BY guild_id, channel_id
               ORDER BY total DESC""").fetchall()
        out = []
        for r in rows:
            total, alive = r["total"] or 0, r["alive"] or 0
            out.append({"guild_id": r["guild_id"], "channel_id": r["channel_id"],
                        "total": total, "alive": alive,
                        "rate": round(alive / total, 3) if total else 0.0})
        return out

    def list_survival(self, *, alive_only: bool = False, limit: int = 500) -> list[dict]:
        sql = "SELECT * FROM publish_survival"
        if alive_only:
            sql += " WHERE alive=1"
        sql += " ORDER BY checked_at DESC LIMIT ?"
        return [dict(r) for r in self._conn.execute(sql, (limit,))]

    def is_blocked(self, guild_id: str, channel_id: str) -> str:
        """该版块是否已知不可发（返回原因，可发则返回空串）。"""
        row = self._conn.execute(
            "SELECT reason FROM publish_blocklist WHERE guild_id=? AND channel_id=?",
            (guild_id, channel_id)).fetchone()
        return str(row[0]) if row else ""

    def block_target(self, guild_id: str, channel_id: str, reason: str) -> None:
        """记下"这个版块发不了"，以后不再试。

        版块列表接口**不返回权限信息**，所以只能"撞一次记一次"。
        记下来是为了不再重复撞 —— 每次撞都是一次无谓的写请求。
        """
        with self.tx() as c:
            c.execute(
                """INSERT INTO publish_blocklist (guild_id,channel_id,reason,blocked_at)
                   VALUES (?,?,?,?)
                   ON CONFLICT(guild_id,channel_id) DO UPDATE SET
                     reason=excluded.reason, blocked_at=excluded.blocked_at""",
                (guild_id, channel_id, reason[:200], int(time.time())))

    def list_blocked(self) -> list[dict]:
        return [dict(r) for r in self._conn.execute(
            "SELECT * FROM publish_blocklist ORDER BY blocked_at DESC")]

    def unblock_target(self, guild_id: str, channel_id: str) -> bool:
        """撤销一条黑名单。返回**是否真的删掉了**。

        ⚠️ 为什么必须有撤销通道：黑名单是"撞一次记一辈子"的，
        而**误拉黑是会发生的** —— 2026-10-16 实测：QQ 对"版块永久不可发"和
        "你这个号没入群"回的是**同一句话**（`当前暂无权限`），于是轮换把两个
        未入群的号推上来时，一次误拉黑 9 个好版块。没有撤销通道 ⇒ 那些版块
        **永远**不会再被选中，且没人知道为什么变少了。
        """
        with self.tx() as c:
            cur = c.execute(
                "DELETE FROM publish_blocklist WHERE guild_id=? AND channel_id=?",
                (guild_id, channel_id))
            deleted = cur.rowcount > 0
        return deleted

    # --- publish_target（可发版块台账）---

    def mark_target_ok(self, guild_id: str, channel_id: str, *,
                       name: str = "", at: int | None = None) -> None:
        """记下"这个版块**发成功过**"。

        这就是"每天发新的频道"的来源：daily 每次发成功都登记一次，
        下一轮的放行集合自动包含它 —— 不再需要手工往 `.env` 里加。
        """
        now = at or int(time.time())
        with self.tx() as c:
            c.execute(
                """INSERT INTO publish_target
                     (guild_id,channel_id,name,state,ok_count,fail_count,
                      first_ok_at,last_ok_at)
                   VALUES (?,?,?,'ok',1,0,?,?)
                   ON CONFLICT(guild_id,channel_id) DO UPDATE SET
                     name=CASE WHEN excluded.name<>'' THEN excluded.name ELSE name END,
                     ok_count=ok_count+1, state='ok', fail_count=0,
                     first_ok_at=CASE WHEN first_ok_at=0 THEN excluded.first_ok_at
                                      ELSE first_ok_at END,
                     last_ok_at=excluded.last_ok_at""",
                (guild_id, channel_id, name, now, now))

    def mark_target_fail(self, guild_id: str, channel_id: str) -> None:
        """记一次失败（不退役，失败有各种临时原因）。"""
        with self.tx() as c:
            c.execute(
                """INSERT INTO publish_target (guild_id,channel_id,fail_count)
                   VALUES (?,?,1)
                   ON CONFLICT(guild_id,channel_id) DO UPDATE SET
                     fail_count=fail_count+1""", (guild_id, channel_id))

    def retire_target(self, guild_id: str, channel_id: str, reason: str = "") -> None:
        """把这个版块从自动投放里摘掉。

        两种触发：存活率被数据判定为 0（帖子被删光），或人工下线。
        **不删行** —— 留着才能回答"当初为什么把它摘了"。
        """
        with self.tx() as c:
            c.execute(
                """INSERT INTO publish_target (guild_id,channel_id,state,note)
                   VALUES (?,?,'retired',?)
                   ON CONFLICT(guild_id,channel_id) DO UPDATE SET
                     state='retired', note=excluded.note""",
                (guild_id, channel_id, reason[:200]))

    def allowed_guild_ids(self) -> set[str]:
        """台账里"还有可发版块"的频道 —— 并入发布白名单。

        ⚠️ 只看 `state='ok'`。已退役的频道不再放行（否则退役就没意义了）。
        """
        rows = self._conn.execute(
            "SELECT DISTINCT guild_id FROM publish_target WHERE state='ok'").fetchall()
        return {str(r[0]) for r in rows}

    def joined_guild_ids(self) -> set[str]:
        """我们**当前已加入**的频道 —— 任一账号在里面的都算。

        ⚠️ 这份数据必须由 `reconcile_joined()` 与云端对账（见 `Prospector.sync_joined`），
        因为"加入即授权"把**加入这个动作本身**当成了授权依据 ——
        如果 `joined` 是脏的，护栏放行的就是错的人。

        语义（需求方口径 2026-10-12）：我们主动加入过（每天限 10 个）的频道，
        就是打算投放的频道。在此之前护栏只认 `.env` 白名单 ∪ 台账，
        结果**18 个已加入的频道（130 个版块）永远发不出去** ——
        "每天发新的频道"对真正的新频道从未生效。

        ⚠️ 本方法**不筛来源**（`sync` 的也在内），它回答的是事实问题"在不在里面"。
        要问"能不能投放"用 `pool_channel_ids()` —— 两者别混用。
        """
        rows = self._conn.execute(
            "SELECT guild_id FROM channel WHERE joined=1").fetchall()
        return {str(r[0]) for r in rows}

    def pool_channel_ids(self) -> set[str]:
        """**可以拿去投放**的已加入频道 = 排掉"仅同步发现"的那批。

        为什么排：`sync` 的来源是"某个号的云端列表里有它"，而不是我方加入动作。
        多号之后这份列表里混着**各账号自己的个人订阅**（相亲交友群、编程技术群…），
        把它们当投放目标等于拿名额换 `当前暂无权限`
        （2026-10-17 实测：`84269661635401615`、`71059801639571581` 两条黑名单
        全是这么来的，两个频道都不在白名单里）。

        ⚠️ 空串（历史数据）**放行**：本列上线前池子里的频道都长这样，
        一律清掉会让投放池从 86 掉到个位数 —— 静默缩小比脏更危险。
        """
        rows = self._conn.execute(
            "SELECT guild_id FROM channel WHERE joined=1 AND join_source!='sync'"
        ).fetchall()
        return {str(r[0]) for r in rows}

    def list_targets(self, *, state: str | None = None) -> list[dict]:
        sql = "SELECT * FROM publish_target"
        args: list[Any] = []
        if state:
            sql += " WHERE state=?"
            args.append(state)
        sql += " ORDER BY last_ok_at DESC"
        return [dict(r) for r in self._conn.execute(sql, args)]

    def dead_targets(self, *, min_posts: int = 3, max_rate: float = 0.3) -> list[dict]:
        """**存活率低于 `max_rate`** 的目标 —— 该退役了。

        ⚠️ 判据是**比率**，不是"存活数 = 0"（2026-10-13 改）。
        实测有目标从 2/2（100%）掉到 **1/6（17%）** —— 那明显不该继续投，
        但"存活数 = 0"的规则**抓不到它**，它会一直被投下去。

        ⚠️ **样本不够不动手**（`min_posts`）：2 条帖子全被删也可能只是运气，
        拿它下架一个频道是过拟合。实测踩过 —— 「二次元动漫资源库」6 条全删
        才是可信信号，「全网影视」5 条全留则说明该留。

        ⚠️ **已经退役的不再返回**（2026-10-26 修）。
        判据来自 `publish_survival`，那张表**不含台账状态**；不排除已退役的，
        每一轮都会把同一批老目标重新退役一遍 —— 实测 2026-10-26 每轮日志都打
        同样 12 行「[退役] … 存活率 24%（5/21）」，日报「本轮退役目标：12 个」
        每轮都显示，等于**把"退役"变成一件每天发生 8 次的事**，
        真相是那 12 个早就是 `state='retired'` 了。假进度比没有进度更坏。
        """
        done = self.retired_target_keys()
        out = []
        for r in self.survival_report():
            if (r["guild_id"], r["channel_id"]) in done:
                continue
            if r["total"] >= min_posts and r["rate"] < max_rate:
                out.append(r)
        return out

    def retired_target_keys(self) -> set[tuple[str, str]]:
        """已经退役的目标 `{(guild_id, channel_id)}` —— 给 `dead_targets` 去重用。"""
        return {(str(r["guild_id"]), str(r["channel_id"]))
                for r in self._conn.execute(
                    "SELECT guild_id, channel_id FROM publish_target "
                    "WHERE state='retired'")}

    # --- collect_run ---

    def start_run(self, guild_id: str) -> CollectRun:
        run = CollectRun(guild_id=guild_id)
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO collect_run (guild_id,started_at) VALUES (?,?)",
                (guild_id, run.started_at))
            run.id = int(cur.lastrowid or 0)
        return run

    def finish_run(self, run: CollectRun) -> None:
        run.finished_at = int(time.time())
        with self.tx() as c:
            c.execute(
                """UPDATE collect_run SET finished_at=?,list_requests=?,detail_requests=?,
                       comment_requests=?,feeds_new=?,feeds_updated=?,rate_limited=?,
                       errors_json=? WHERE id=?""",
                (run.finished_at, run.list_requests, run.detail_requests,
                 run.comment_requests, run.feeds_new,
                 run.feeds_updated, run.rate_limited, json.dumps(run.errors, ensure_ascii=False),
                 run.id),
            )

    def rate_probe(self, *, guild_id: str | None = None, hours: int = 24) -> dict[str, Any]:
        """配额探测：用 `collect_run` 反推平台限流的真实阈值。"""
        since = int(time.time()) - hours * 3600
        sql = ("SELECT COUNT(*) n, COALESCE(SUM(list_requests+detail_requests+comment_requests),0) req,"
               " COALESCE(SUM(rate_limited),0) rl FROM collect_run WHERE started_at>=?")
        args: list[Any] = [since]
        if guild_id:
            sql += " AND guild_id=?"
            args.append(guild_id)
        row = self._conn.execute(sql, args).fetchone()
        total_req = row["req"] or 0
        return {
            "window_hours": hours,
            "runs": row["n"],
            "requests": total_req,
            "rate_limited_153": row["rl"],
            "suggested_qps": round(1.0 / max(2.0, total_req / max(1, hours * 3600)), 3),
        }


# --- 行 → 实体 ---

def _feed_row(f: Feed) -> tuple[Any, ...]:
    return (f.feed_id, f.guild_id, f.author, f.author_id, f.title, f.content, f.feed_type,
            f.channel_id, f.channel_name, f.images, f.comment_count, f.prefer_count,
            f.create_time, f.create_time_str, f.share_url, int(f.detail_fetched),
            f.collected_at, json.dumps(f.raw, ensure_ascii=False))


def _row_to_channel(r: sqlite3.Row) -> Channel:
    return Channel(guild_id=r["guild_id"], name=r["name"], profile=r["profile"],
                   member_count=r["member_count"], guild_number=r["guild_number"],
                   share_url=r["share_url"], joined=bool(r["joined"]),
                   enabled=bool(r["enabled"]), last_collected_at=r["last_collected_at"],
                   join_error=r["join_error"] if "join_error" in r.keys() else "",
                   created_at=r["created_at"])


def _row_to_feed(r: sqlite3.Row) -> Feed:
    return Feed(feed_id=r["feed_id"], guild_id=r["guild_id"], author=r["author"],
                author_id=r["author_id"], title=r["title"], content=r["content"],
                feed_type=r["feed_type"], channel_id=r["channel_id"],
                channel_name=r["channel_name"], images=r["images"],
                comment_count=r["comment_count"], prefer_count=r["prefer_count"],
                create_time=r["create_time"], create_time_str=r["create_time_str"],
                share_url=r["share_url"], detail_fetched=bool(r["detail_fetched"]),
                collected_at=r["collected_at"],
                raw=json.loads(r["raw_json"] or "{}"))


def _row_to_link(r: sqlite3.Row) -> ResourceLink:
    return ResourceLink(feed_id=r["feed_id"], guild_id=r["guild_id"], kind=r["kind"],
                        pan_type=r["pan_type"], display_text=r["display_text"],
                        raw=r["raw"], resolve_status=r["resolve_status"],
                        pwd_id=r["pwd_id"], share_url=r["share_url"],
                        resolve_reason=r["resolve_reason"], resolved_at=r["resolved_at"])
