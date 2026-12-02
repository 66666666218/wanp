"""本项目自有 DB(与 redian 库物理隔离, 只写自己的表)

rewrite_tasks: 每篇选题的每个版本一条记录(article_id + variant_no 唯一),
防止重复洗稿/重复投草稿, 并支持"同一篇出多版供挑选"。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections.abc import Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from config.settings import settings

SCHEMA = """
-- 多账号: 一行一个公众号。
-- ★ id=0 是虚拟账号, 代表 .env 里的 WX_APPID/WX_APPSECRET(不落库),
--   这样老配置零迁移照旧能用, 新账号再加行。
CREATE TABLE IF NOT EXISTS accounts (
    id              INTEGER PRIMARY KEY,
    name            TEXT NOT NULL DEFAULT '',
    appid           TEXT DEFAULT '',
    appsecret       TEXT DEFAULT '',
    author          TEXT DEFAULT '',
    enabled         INTEGER DEFAULT 1,
    is_default      INTEGER DEFAULT 0,
    note            TEXT DEFAULT '',
    created_at      REAL
);

CREATE TABLE IF NOT EXISTS rewrite_tasks (
    id              INTEGER PRIMARY KEY,
    article_id      INTEGER NOT NULL,
    variant_no      INTEGER NOT NULL DEFAULT 1,
    account_id      INTEGER DEFAULT 0,          -- 目标公众号(0 = .env 默认账号)
    kind            TEXT DEFAULT 'resource',    -- resource(资源稿) / nurture(养号原创稿)
    style           TEXT DEFAULT '',            -- 风格: practical/hype/deep/auto
    theme           TEXT DEFAULT '',            -- 排版主题: green/blue/warm
    src_title       TEXT DEFAULT '',
    src_url         TEXT DEFAULT '',
    src_author      TEXT DEFAULT '',
    src_chars       INTEGER DEFAULT 0,          -- 原文基准字数(0 = 无原文/不可比)
    src_kind        TEXT DEFAULT '',            -- mp/redian/douyin/redian缓存
    mode            TEXT DEFAULT '',            -- rewrite(改写) / expand(扩写) / original(原创)
    new_title       TEXT DEFAULT '',
    digest          TEXT DEFAULT '',
    swap_count      INTEGER DEFAULT 0,
    image_count     INTEGER DEFAULT 0,          -- 成稿中实际插入的配图数
    word_count      INTEGER DEFAULT 0,
    orig_score      INTEGER DEFAULT 0,          -- 原创度 0-100
    orig_level      TEXT DEFAULT '',            -- safe / review / risk
    flavor_score    INTEGER DEFAULT 0,          -- 文风分 100=自然(AI味检测)
    tokens          INTEGER DEFAULT 0,          -- 本次洗稿消耗 tokens
    compliance      TEXT DEFAULT '',            -- clean/warn/block(广告法/诱导)
    dup             TEXT DEFAULT '',            -- 与历史成稿撞车: 'article_id:重合度'
    my_links        TEXT DEFAULT '',            -- 我方网盘链接(换行分隔), 投草稿前审计用
    res_key         TEXT DEFAULT '',            -- 资源身份(盘链 share id), 用于同资源冷却
    cover_url       TEXT DEFAULT '',            -- 出稿时定下的封面(mp CDN/本地路径), 投放直接复用
    facts           TEXT DEFAULT '',            -- 事实核对: 成稿有、原文没有的硬事实(逗号分隔)
    facts_missing   TEXT DEFAULT '',            -- 事实核对: 原文有、成稿没提的硬事实
    status          TEXT DEFAULT 'pending',     -- pending/rewritten/drafted/failed/dup
    picked          INTEGER DEFAULT 0,          -- 1 = 用户选定这一版
    md_path         TEXT DEFAULT '',
    html_path       TEXT DEFAULT '',
    draft_media_id  TEXT DEFAULT '',
    error           TEXT DEFAULT '',
    created_at      REAL,
    updated_at      REAL,
    drafted_at      REAL DEFAULT 0,             -- 首次进草稿箱时间(养号稿每日额度按它计数)
    UNIQUE(article_id, variant_no)
);

-- 自研 mp 后台投放层: 一个公众号的登录态(加密 cookie)。
-- ★ 与 accounts 表的分工: accounts 存的是**官方 API** 凭证(AppID/AppSecret, 需管理员启用);
--   本表存的是 **mp 后台登录态**(扫码即可, 运营者身份也够用)。
--   cookie 等同账号控制权, 必须加密落盘(见 publishers/mp_session.py)。
CREATE TABLE IF NOT EXISTS mp_accounts (
    id           INTEGER PRIMARY KEY,
    name         TEXT NOT NULL DEFAULT '',
    bizuin       TEXT DEFAULT '',
    nickname     TEXT DEFAULT '',
    cookies_blob TEXT DEFAULT '',          -- Fernet 加密的 cookie json
    token        TEXT DEFAULT '',
    note         TEXT DEFAULT '',
    tags         TEXT DEFAULT '',           -- 账号标签/分组，逗号分隔（项目A,矩阵1）
    enabled      INTEGER DEFAULT 1,
    is_default   INTEGER DEFAULT 0,
    updated_at   REAL,
    created_at   REAL
);

-- 决策审计: 每次"该不该发"的判断都留痕, 便于事后复盘"当时为什么发/没发"
-- 与 rewrite_tasks 分开: 判断可能做很多次(信号会变), 出稿只做一次
CREATE TABLE IF NOT EXISTS decisions (
    id              INTEGER PRIMARY KEY,
    article_id      INTEGER NOT NULL,
    account_id      INTEGER DEFAULT 0,          -- 这个判断是给哪个号做的
    title           TEXT DEFAULT '',
    res_key         TEXT DEFAULT '',            -- 资源身份, 用于同资源冷却
    score           REAL DEFAULT 0,
    action          TEXT DEFAULT '',            -- publish / hold / skip
    factors         TEXT DEFAULT '',            -- json: [{key,label,score,weight,note}]
    reasons         TEXT DEFAULT '',            -- 理由链(换行分隔)
    blocks          TEXT DEFAULT '',            -- 硬性拦截原因(换行分隔)
    variants        INTEGER DEFAULT 0,
    style           TEXT DEFAULT '',
    theme           TEXT DEFAULT '',
    acted           INTEGER DEFAULT 0,          -- 1 = 该判断已被执行(真去洗稿了)
    created_at      REAL
);

-- 趋势观测: 登记"我们预测这条路会热"的对象, 之后隔一段时间回来看它扩散得怎么样。
-- ★ 观测的是**别人号的扩散速度**, 不是阅读数 —— 阅读数拿不到(见 pipeline/trend.py 顶部)。
CREATE TABLE IF NOT EXISTS trend_watch (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    article_id      INTEGER NOT NULL,
    res_key         TEXT DEFAULT '',            -- 资源身份(盘链 share id)
    title           TEXT DEFAULT '',
    author          TEXT DEFAULT '',
    score           REAL DEFAULT 0,             -- 登记时的决策分
    band            TEXT DEFAULT '',            -- 预测档 A/B/C(由分数切)
    base_posts      INTEGER DEFAULT 0,          -- 基线: 引用该资源的文章数
    base_authors    INTEGER DEFAULT 0,          -- 基线: 发过该资源的号数
    base_xianyu     INTEGER DEFAULT 0,          -- 基线: 闲鱼在卖条数
    base_read       INTEGER DEFAULT 0,          -- 基线: 该资源下最高的阅读数(redian 采到的)
    ours_read       INTEGER DEFAULT 0,          -- 我们自己的稿子发出去后的阅读数(手工/后台回填)
    samples         INTEGER DEFAULT 0,
    registered_at   REAL,
    last_sampled_at REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_tw_article ON trend_watch(article_id);

-- 每次采样一行 —— 时间序列在这里, 不在 trend_watch 里(那只是最新状态)。
CREATE TABLE IF NOT EXISTS trend_samples (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    watch_id        INTEGER NOT NULL,
    posts           INTEGER DEFAULT 0,          -- 累计引用文章数
    authors         INTEGER DEFAULT 0,          -- 累计发过的号数
    xianyu          INTEGER DEFAULT 0,
    read_med        INTEGER DEFAULT 0,
    new_posts       INTEGER DEFAULT 0,          -- 相对上一采样的增量
    new_authors     INTEGER DEFAULT 0,
    d_xianyu        INTEGER DEFAULT 0,
    hours           REAL DEFAULT 0,             -- 距上一次采样的小时数(第一次=距登记)
    rate            REAL DEFAULT 0,             -- 新增文章 / 天
    sampled_at      REAL
);
CREATE INDEX IF NOT EXISTS ix_ts_watch ON trend_samples(watch_id, sampled_at);

-- 续期流水: 每次 probe/switch/qr 一行。
-- ★ 为什么单独建表: 以前只把"最后一次成功"写进 mp_renew_state.json,
--   没法回答"这个号到底能活多久 / switch 成功率多少 / 扫码为什么失败"。
--   有了这张表，续期策略才能用真实数据调，而不是拍脑袋按 4 天。
CREATE TABLE IF NOT EXISTS renew_attempts (
    id              INTEGER PRIMARY KEY,
    account_id      INTEGER NOT NULL,
    account_label   TEXT DEFAULT '',
    action          TEXT DEFAULT '',            -- renew / qr / import
    ok              INTEGER DEFAULT 0,
    reason          TEXT DEFAULT '',            -- ok/dead/not_permitted/home_sync_failed/...
    permit          INTEGER DEFAULT 0,
    ret             INTEGER DEFAULT 0,          -- 服务端返回码(200003/201501/0)
    last_login_ts   REAL DEFAULT 0,             -- 服务端 last_login_time
    age_h           REAL,                       -- 本次检查时"登录多久了"
    days_left       REAL,                       -- 按策略算出的剩余天数
    write_ok        INTEGER DEFAULT 0,
    switched        INTEGER DEFAULT 0,
    changed         INTEGER DEFAULT 0,          -- cookie 是否有更新
    duration_ms     INTEGER DEFAULT 0,
    note            TEXT DEFAULT '',
    created_at      REAL
);
CREATE INDEX IF NOT EXISTS ix_ra_acct ON renew_attempts(account_id, created_at);

-- 代理池：每个号固定一个出口，记录健康/延迟/exit IP（号续同款治理）
CREATE TABLE IF NOT EXISTS mp_proxies (
    id          INTEGER PRIMARY KEY,
    label       TEXT DEFAULT '',
    url         TEXT NOT NULL UNIQUE,          -- socks5://user:pass@host:port
    group_name  TEXT DEFAULT '',               -- 代理分组（按项目/账号组隔离）
    status      TEXT DEFAULT 'unknown',        -- healthy / slow / failed / unknown
    latency_ms  INTEGER DEFAULT 0,
    exit_ip     TEXT DEFAULT '',
    last_check  REAL DEFAULT 0,
    enabled     INTEGER DEFAULT 1,
    note        TEXT DEFAULT '',
    expires_on  TEXT DEFAULT '',               -- YYYY-MM-DD；空 = 不过期
    extract_url TEXT DEFAULT '',               -- 代理服务商的提取/续期链接（含 token，不返回前端）
    created_at  REAL
);
CREATE INDEX IF NOT EXISTS ix_mp_proxy_status ON mp_proxies(status, enabled);

-- 团队版：本地账号与登录会话（不接外部 IdP，装在哪台机器就只服务哪台）
CREATE TABLE IF NOT EXISTS team_users (
    id           INTEGER PRIMARY KEY,
    username     TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name TEXT DEFAULT '',
    role         TEXT NOT NULL DEFAULT 'operator',   -- admin / operator / viewer
    password_hash TEXT NOT NULL,
    enabled      INTEGER DEFAULT 1,
    created_at   REAL,
    last_login   REAL,
    note         TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS team_sessions (
    id          INTEGER PRIMARY KEY,
    user_id     INTEGER NOT NULL,
    token_hash  TEXT NOT NULL UNIQUE,               -- 只存令牌哈希，不存明文
    created_at  REAL,
    expires_at  REAL,
    last_seen   REAL,
    ip          TEXT DEFAULT '',
    ua          TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_ts_user ON team_sessions(user_id, expires_at);

-- 审计：谁在什么时候动了什么（续期/投放/代理/账号/团队成员）
CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY,
    actor       TEXT DEFAULT '',
    action      TEXT NOT NULL,
    target      TEXT DEFAULT '',
    detail      TEXT DEFAULT '',
    ip          TEXT DEFAULT '',
    created_at  REAL
);
CREATE INDEX IF NOT EXISTS ix_audit_time ON audit_log(created_at);

-- 告警中心：从账号/续期/代理/授权状态派生，按 dedupe_key 幂等同步
CREATE TABLE IF NOT EXISTS alerts (
    id           INTEGER PRIMARY KEY,
    dedupe_key   TEXT NOT NULL,
    level        TEXT DEFAULT 'warn',          -- info / warn / err
    kind         TEXT DEFAULT '',              -- renewal / proxy / identity / license
    title        TEXT DEFAULT '',
    detail       TEXT DEFAULT '',
    account_id   INTEGER DEFAULT 0,
    proxy_id     INTEGER DEFAULT 0,
    status       TEXT DEFAULT 'open',          -- open / acked / resolved
    muted_until  REAL DEFAULT 0,
    acked_by     TEXT DEFAULT '',
    acked_at     REAL DEFAULT 0,
    last_seen    REAL DEFAULT 0,               -- 最近一次同步仍看到该问题；0=条件已消失
    created_at   REAL,
    updated_at   REAL
);
CREATE INDEX IF NOT EXISTS ix_alerts_status ON alerts(status, level, updated_at);
CREATE INDEX IF NOT EXISTS ix_alerts_key ON alerts(dedupe_key, status);

-- 定时发表: 一条 = 一个草稿在某个时间点自动「发表」或「群发」。
-- ★ 这是全项目唯一允许"真正发出去"的调度表。默认不启用（WX_ALLOW_FREEPUBLISH=0），
--   群发还要第二把钥匙（PUBLISH_ALLOW_MASS=1）+ 逐条 confirm_mass。
-- ★ clicked_at 是幂等的关键: 一旦点过提交, 无论结果如何都不自动重试 ——
--   "不确定有没有发出去"时重发一次 = 同一篇推两遍, 是比漏发严重得多的事故。
CREATE TABLE IF NOT EXISTS publish_schedules (
    id            INTEGER PRIMARY KEY,
    account_id    INTEGER NOT NULL DEFAULT 0,
    appmsgid      TEXT NOT NULL DEFAULT '',      -- 草稿箱里的 appmsgid
    task_id       INTEGER DEFAULT 0,             -- rewrite_tasks.id（0=手工登记的草稿）
    article_id    INTEGER DEFAULT 0,             -- 卡密令牌绑定用
    html_path     TEXT DEFAULT '',               -- 发表前内容 SHA 用
    title         TEXT DEFAULT '',               -- 入表快照, 执行前比对
    mode          TEXT DEFAULT 'publish',        -- publish(发表) / mass(群发)
    confirm_mass  INTEGER DEFAULT 0,             -- 群发必须逐条显式确认
    notify        INTEGER DEFAULT 0,             -- 发表时勾「群发通知」(仅 publish 有意义)
    source_task_ids TEXT DEFAULT '',             -- 多图文: 被合并的 rewrite_tasks.id, 逗号分隔
    due_at        REAL NOT NULL,
    status        TEXT DEFAULT 'pending',        -- pending/running/sent/failed/unknown/canceled
    attempts      INTEGER DEFAULT 0,
    next_try_at   REAL DEFAULT 0,
    clicked_at    REAL DEFAULT 0,                -- 点过提交就不再自动重试
    lease_until   REAL DEFAULT 0,                -- running 租约, 防进程崩溃卡死
    last_error    TEXT DEFAULT '',
    result        TEXT DEFAULT '',
    sent_at       REAL DEFAULT 0,
    created_by    TEXT DEFAULT '',
    created_at    REAL,
    updated_at    REAL
);
CREATE INDEX IF NOT EXISTS ix_publish_due ON publish_schedules(status, due_at);
-- 同一个号里的同一个草稿, 同时只允许一条在途 —— 否则两个调度周期会各发一次
CREATE UNIQUE INDEX IF NOT EXISTS ux_publish_active
    ON publish_schedules(account_id, appmsgid)
    WHERE status IN ('pending', 'running');

-- 每日多图文合并批次: 一个号的同一天只允许合并一次。
-- ★ 幂等的第一道保险。调度器一天会扫很多轮, 没有这条唯一约束,
--   同一批稿子会被反复合进不同的多图文草稿, 原稿还会被删掉, 无法恢复。
-- ★ source_appmsgids 存原单篇草稿 id 清单, 是"删了哪些"的唯一账本 ——
--   删除动作不可逆, 事后只能靠它去后台核对。
CREATE TABLE IF NOT EXISTS merge_batches (
    id               INTEGER PRIMARY KEY,
    account_id       INTEGER NOT NULL,
    merge_date       TEXT NOT NULL,              -- 本地 YYYY-MM-DD
    item_count       INTEGER DEFAULT 0,
    source_task_ids  TEXT DEFAULT '',            -- 逗号分隔 rewrite_tasks.id
    source_appmsgids TEXT DEFAULT '',            -- 逗号分隔原草稿 appmsgid
    merged_appmsgid  TEXT DEFAULT '',            -- 合并后新草稿 id
    item_binding     TEXT NOT NULL DEFAULT '',   -- 已核实的有序逐篇摘要；历史批次留空
    schedule_id      INTEGER DEFAULT 0,          -- publish_schedules.id
    status           TEXT DEFAULT 'pending',     -- pending/merged/scheduled/sent/failed/unknown/skipped
    error            TEXT DEFAULT '',
    created_at       REAL,
    updated_at       REAL,
    UNIQUE(account_id, merge_date)
);
CREATE INDEX IF NOT EXISTS ix_merge_date ON merge_batches(merge_date, status);
CREATE INDEX IF NOT EXISTS ix_merge_draft ON merge_batches(account_id, merged_appmsgid);

-- 原创声明去重: 一个成稿（rewrite_tasks.id）全库只允许声明一次。
-- 同一篇即使被投到多个号，也只有第一个号能拿到原创，避免同一作品重复声明。
CREATE TABLE IF NOT EXISTS orig_declarations (
    task_id    INTEGER PRIMARY KEY,
    article_id INTEGER DEFAULT 0,
    account_id INTEGER DEFAULT 0,
    merge_date TEXT DEFAULT '',
    appmsgid   TEXT DEFAULT '',
    created_at REAL
);
"""


#: 明确表示"服务端会话已死"的返回码（续期流水用它算真实寿命）
DEAD_RETS = (200003, 45166, 412)


#: 表结构版本。改动 SCHEMA/迁移逻辑时 +1，老库连接时会自动跑一次。
#: v2: 新增 publish_schedules（定时发表）
#: v3: 新增 merge_batches（每日多图文合并）+ publish_schedules 两列
#: v4: 合并批次保存已核实的有序逐篇摘要
#: v5: 新增 orig_declarations（同一成稿全局只声明一次原创）
#: v6: rewrite_tasks 新增 drafted_at（首次进草稿箱时间；养号稿每日投放额度按它计数）
SCHEMA_VERSION = 6


def connect() -> sqlite3.Connection:
    p = Path(settings.db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(p), timeout=15)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    # ★ 每次连接都 executescript 整个 SCHEMA 太浪费：告警/鉴权等一次请求会开
    #   好几次连接。用 user_version 标记已初始化，之后只读一个 pragma。
    version = int(c.execute("PRAGMA user_version").fetchone()[0] or 0)
    if version < SCHEMA_VERSION:
        c.executescript(SCHEMA)
        _migrate(c)
        c.execute("CREATE INDEX IF NOT EXISTS ix_rt_status ON rewrite_tasks(status)")
        c.execute("CREATE INDEX IF NOT EXISTS ix_rt_article ON rewrite_tasks(article_id)")
        c.execute("CREATE INDEX IF NOT EXISTS ix_dc_article ON decisions(article_id)")
        c.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        c.commit()
    return c


def _migrate(c: sqlite3.Connection) -> None:
    """旧库(v1, 无 variant_no / 单列唯一)平滑升级。"""
    cols = {r[1] for r in c.execute("PRAGMA table_info(rewrite_tasks)")}
    if "variant_no" not in cols:
        # v1 → v2: 重建表并迁移(唯一约束 sqlite 无法 ALTER, 只能重建)
        c.execute("ALTER TABLE rewrite_tasks RENAME TO rewrite_tasks_v1")
        c.executescript(SCHEMA)
        try:
            c.execute("""
                INSERT INTO rewrite_tasks
                  (id, article_id, variant_no, src_title, src_url, src_author, mode,
                   new_title, digest, swap_count, status, md_path, html_path,
                   draft_media_id, error, created_at, updated_at)
                SELECT id, article_id, 1, src_title, src_url, src_author, mode,
                       new_title, digest, swap_count, status, md_path, html_path,
                       draft_media_id, error, created_at, updated_at
                FROM rewrite_tasks_v1
            """)
        except Exception:  # noqa: BLE001
            pass
        c.execute("DROP TABLE IF EXISTS rewrite_tasks_v1")

    # 后加的列(老库补齐): 与 SCHEMA 保持同步
    cols = {r[1] for r in c.execute("PRAGMA table_info(rewrite_tasks)")}
    for col, ddl in (("orig_score", "INTEGER DEFAULT 0"), ("orig_level", "TEXT DEFAULT ''"),
                     ("flavor_score", "INTEGER DEFAULT 0"), ("tokens", "INTEGER DEFAULT 0"),
                     ("compliance", "TEXT DEFAULT ''"), ("theme", "TEXT DEFAULT ''"),
                     ("dup", "TEXT DEFAULT ''"), ("my_links", "TEXT DEFAULT ''"),
                     ("res_key", "TEXT DEFAULT ''"),
                     # ★ 封面必须在出稿时定下来并落库。以前投放时用
                     #   resolve_cover(html) 反解"正文首图"当封面, 首图是广告横幅/
                     #   二维码/从别处借来的配图时, 封面和文章就对不上。
                     ("cover_url", "TEXT DEFAULT ''"),
                     # 原文基准与事实核对结果: 选稿时能一眼看出"这篇是不是拿摘要洗的"
                     ("src_chars", "INTEGER DEFAULT 0"),
                     ("src_kind", "TEXT DEFAULT ''"),
                     ("facts", "TEXT DEFAULT ''"),
                     ("facts_missing", "TEXT DEFAULT ''"),
                     # 多账号 / 双内容形态: 老库补齐后按 0 + resource 解释, 行为不变
                     ("account_id", "INTEGER DEFAULT 0"),
                     ("kind", "TEXT DEFAULT 'resource'"),
                     # 首次进草稿箱时间: 养号稿的每日投放额度按它计数, 不能靠
                     # updated_at(任何一次改标题/回填封面都会把它刷新成"今天")。
                     ("drafted_at", "REAL DEFAULT 0"),
                     # 这一版成稿投过哪些号(逗号分隔)。★ 只记 account_id 会被覆盖:
                     # 同一篇投 A 号再投 B 号, account_id 变成 B, A 号的投放事实就丢了。
                     ("pushed_accounts", "TEXT DEFAULT ''")):
        if col not in cols:
            c.execute(f"ALTER TABLE rewrite_tasks ADD COLUMN {col} {ddl}")

    # decisions 也要能按号复盘(老库补列, 历史行按 0 解释)
    dcols = {r[1] for r in c.execute("PRAGMA table_info(decisions)")}
    if "account_id" not in dcols:
        c.execute("ALTER TABLE decisions ADD COLUMN account_id INTEGER DEFAULT 0")

    # 续期流水后加的列（老库补齐）
    rcols = {r[1] for r in c.execute("PRAGMA table_info(renew_attempts)")}
    if rcols and "reason" not in rcols:
        c.execute("ALTER TABLE renew_attempts ADD COLUMN reason TEXT DEFAULT ''")

    # 代理池后加的列（老库补齐）
    pcols = {r[1] for r in c.execute("PRAGMA table_info(mp_proxies)")}
    if pcols and "group_name" not in pcols:
        c.execute("ALTER TABLE mp_proxies ADD COLUMN group_name TEXT DEFAULT ''")
    if pcols and "expires_on" not in pcols:
        c.execute("ALTER TABLE mp_proxies ADD COLUMN expires_on TEXT DEFAULT ''")
    if pcols and "extract_url" not in pcols:
        c.execute("ALTER TABLE mp_proxies ADD COLUMN extract_url TEXT DEFAULT ''")

    # 账号标签（老库补齐）
    acols = {r[1] for r in c.execute("PRAGMA table_info(mp_accounts)")}
    if acols and "tags" not in acols:
        c.execute("ALTER TABLE mp_accounts ADD COLUMN tags TEXT DEFAULT ''")

    # 告警后加的列（老库补齐）
    alcols = {r[1] for r in c.execute("PRAGMA table_info(alerts)")}
    if alcols and "last_seen" not in alcols:
        c.execute("ALTER TABLE alerts ADD COLUMN last_seen REAL DEFAULT 0")

    # 定时发表后加的列（老库补齐）—— v2 库升级到 v3 时走这里
    scols = {r[1] for r in c.execute("PRAGMA table_info(publish_schedules)")}
    for col, ddl in (("notify", "INTEGER DEFAULT 0"),
                     ("source_task_ids", "TEXT DEFAULT ''")):
        if scols and col not in scols:
            c.execute(f"ALTER TABLE publish_schedules ADD COLUMN {col} {ddl}")

    mcols = {r[1] for r in c.execute("PRAGMA table_info(merge_batches)")}
    if "item_binding" not in mcols:
        c.execute("ALTER TABLE merge_batches ADD COLUMN item_binding TEXT NOT NULL DEFAULT ''")


@contextmanager
def session():
    """事务会话: 退出时自动提交并**关闭连接**(sqlite 的 with 只管事务, 不关连接)。"""
    c = connect()
    try:
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


@dataclass
class Task:
    article_id: int
    variant_no: int = 1
    account_id: int = 0
    kind: str = "resource"
    style: str = "auto"
    theme: str = ""
    src_title: str = ""
    src_url: str = ""
    src_author: str = ""
    src_chars: int = 0
    src_kind: str = ""
    mode: str = ""
    new_title: str = ""
    digest: str = ""
    swap_count: int = 0
    image_count: int = 0
    word_count: int = 0
    orig_score: int = 0
    orig_level: str = ""
    flavor_score: int = 0
    tokens: int = 0
    compliance: str = ""
    dup: str = ""
    my_links: str = ""
    res_key: str = ""
    cover_url: str = ""
    facts: str = ""
    facts_missing: str = ""
    status: str = "pending"
    picked: bool = False
    md_path: str = ""
    html_path: str = ""
    draft_media_id: str = ""
    error: str = ""
    id: int | None = None


_COLS = ("variant_no", "account_id", "kind", "style", "theme", "src_title", "src_url", "src_author",
         "src_chars", "src_kind",
         "mode", "new_title",
         "digest", "swap_count", "image_count", "word_count", "orig_score", "orig_level", "flavor_score", "tokens", "compliance", "dup",
         "my_links", "res_key", "cover_url", "facts", "facts_missing", "status", "picked",
         "md_path", "html_path", "draft_media_id", "error")


def upsert_task(t: Task) -> int:
    now = time.time()
    with closing(connect()) as c:
        row = c.execute(
            "SELECT id FROM rewrite_tasks WHERE article_id=? AND variant_no=?",
            (t.article_id, t.variant_no),
        ).fetchone()
        vals = [getattr(t, k) for k in _COLS]
        vals[_COLS.index("picked")] = 1 if t.picked else 0
        if row:
            sets = ", ".join(f"{k}=?" for k in _COLS)
            c.execute(f"UPDATE rewrite_tasks SET {sets}, updated_at=? WHERE id=?",
                      (*vals, now, row["id"]))
            c.commit()
            t.id = int(row["id"])
            return t.id
        cur = c.execute(
            f"INSERT INTO rewrite_tasks (article_id, {', '.join(_COLS)}, created_at, updated_at) "
            f"VALUES (?, {', '.join('?' * len(_COLS))}, ?, ?)",
            (t.article_id, *vals, now, now),
        )
        c.commit()
        t.id = int(cur.lastrowid)
        return t.id


def _acct_clause(account_id: int | None, col: str = "account_id") -> tuple[str, list]:
    """拼"按账号过滤"的 SQL 片段。None = 不限账号(全局视角)。

    旧记录 account_id 可能是 NULL(迁移前写入的)，统一按 0 解释 —— 与
    `.env` 默认账号的 id 一致，不会把老数据漏掉。
    """
    if account_id is None:
        return "", []
    return f" AND COALESCE({col},0)=?", [int(account_id)]


def processed_ids(account_id: int | None = None) -> set[int]:
    """已出过稿的 article_id(任一版本成功即算处理过)。

    account_id: None = 全局(任何号出过稿都算)；给值 = 只看这个号。
    ★ 多账号下必须按号算：否则 A 号发过的资源，B 号永远轮不到 ——
      两个号就变成了"一个号 + 一个摆设"。
    """
    cond, args = _acct_clause(account_id)
    with closing(connect()) as c:
        return {int(r[0]) for r in c.execute(
            "SELECT DISTINCT article_id FROM rewrite_tasks WHERE status IN ('rewritten','drafted')"
            + cond, args)}


def attempted_ids(account_id: int | None = None) -> set[int]:
    """"已经花过钱试过"的 article_id —— 比 processed_ids 多算上 `dup`。

    为什么要单独一个: 撞车作废的稿子**已经消耗过一轮 LLM**。如果自动流程还把它当
    没处理过, cron 每小时可能把同一篇反复洗、反复撞车, 一路烧 token 而不产出。
    (人工在候选页勾选仍然能重跑 —— 那条路径不查这个集合。)
    """
    cond, args = _acct_clause(account_id)
    with closing(connect()) as c:
        return {int(r[0]) for r in c.execute(
            "SELECT DISTINCT article_id FROM rewrite_tasks "
            "WHERE status IN ('rewritten','drafted','dup')" + cond, args)}


def same_resource_history(res_key: str = "", title: str = "",
                          exclude_account: int | None = None,
                          limit: int = 5) -> list[sqlite3.Row]:
    """同一资源/标题在**其它号**的历史成稿。

    ★ 用途: 同一资源允许多号发时，给写稿模型一段"别人已经用过的标题"，
      要求换标题/换开头/换结构。只取标题/摘要/风格，不给正文，避免诱发照抄。
    """
    conds, args = [], []
    if res_key:
        conds.append("res_key=?")
        args.append(str(res_key))
    if title:
        conds.append("src_title=?")
        args.append(str(title))
    if not conds:
        return []
    sql = ("SELECT new_title, digest, style, account_id, src_title FROM rewrite_tasks "
           "WHERE status IN ('rewritten','drafted') AND (" + " OR ".join(conds) + ")")
    if exclude_account is not None:
        sql += " AND COALESCE(account_id,0)<>?"
        args.append(int(exclude_account))
    sql += " AND TRIM(COALESCE(new_title,''))<>'' ORDER BY updated_at DESC LIMIT ?"
    args.append(max(1, int(limit)))
    with closing(connect()) as c:
        return list(c.execute(sql, args))


def content_blocked_ids(days: int = 30) -> set[int]:
    """因为**内容红线**失败的 article_id —— 全局排除, 不按号算。

    ★ 实测: 一个文档搬运类资源(#3935《高性价比人生指南》388页)在每个号上
      都会重洗 3 版 × 2 次, 最后全部因"成稿标题命中内容红线"失败。
      failed 不进 attempted_ids(那是给网络抖动留的重试机会), 于是 5 个号
      会轮流烧同一篇的 token。这里单独把"红线失败"拎出来全局排除。
    """
    cut = time.time() - max(1, int(days)) * 86400
    with closing(connect()) as c:
        return {int(r[0]) for r in c.execute(
            "SELECT DISTINCT article_id FROM rewrite_tasks "
            "WHERE status='failed' AND error LIKE '%内容红线%' "
            "AND COALESCE(updated_at,0) >= ?", (cut,))}


def list_tasks(limit: int = 100, article_id: int | None = None,
               kind: str | None = None, account_id: int | None = None,
               status: str | None = None) -> list[sqlite3.Row]:
    """查成稿记录。

    kind: resource / nurture / None(全部)。★ 资源稿页面必须传 'resource'，
          否则养号稿(负数 article_id)会混进选题列表最前面。
    account_id: None = 不限账号(全部账号的稿子都能看到)。
    """
    sql = "SELECT * FROM rewrite_tasks"
    where, args = [], []
    if article_id:
        where.append("article_id=?")
        args.append(article_id)
    if kind:
        where.append("COALESCE(kind,'resource')=?")
        args.append(kind)
    if account_id is not None:
        where.append("COALESCE(account_id,0)=?")
        args.append(int(account_id))
    if status:
        where.append("status=?")
        args.append(status)
    if where:
        sql += " WHERE " + " AND ".join(where)
    if article_id:
        sql += " ORDER BY variant_no"
    else:
        sql += " ORDER BY article_id DESC, variant_no ASC LIMIT ?"
        args.append(limit)
    with closing(connect()) as c:
        return list(c.execute(sql, args))


def get_task(article_id: int, variant_no: int) -> sqlite3.Row | None:
    with closing(connect()) as c:
        return c.execute(
            "SELECT * FROM rewrite_tasks WHERE article_id=? AND variant_no=?",
            (article_id, variant_no)).fetchone()


def task_by_id(task_id: int) -> sqlite3.Row | None:
    """按 rewrite_tasks.id 取一行，用于核对草稿所属任务和我方链接。"""
    with closing(connect()) as c:
        return c.execute("SELECT * FROM rewrite_tasks WHERE id=?",
                         (int(task_id),)).fetchone()


def task_by_html_path(html_path) -> sqlite3.Row | None:
    """按 HTML 路径取完整任务行(带 my_links / article_id, 投放前审计要用)。

    ★ 路径存的是绝对路径, 但调用方可能给相对路径或不同盘符/分隔符,
      所以再按文件名兜底匹配。入参既可能是 Path 也可能是 str。
    ★ 为什么需要完整行: `my_links_of()` 要读 my_links 列才能审链接;
      只有 (id, draft_media_id) 的话, 它拿不到白名单, 审计会被整个跳过。
    """
    name = str(html_path).replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    with closing(connect()) as c:
        row = c.execute("SELECT * FROM rewrite_tasks WHERE html_path=? "
                        "ORDER BY id DESC LIMIT 1", (str(html_path),)).fetchone()
        if row is None:
            row = c.execute("SELECT * FROM rewrite_tasks WHERE html_path LIKE ? "
                            "ORDER BY id DESC LIMIT 1", (f"%{name}",)).fetchone()
    return row


def pick(article_id: int, variant_no: int, account_id: int | None = None) -> None:
    """选定某一版(同一**账号**下同篇其他版本自动取消选定)。

    ★ 同资源多号分发时, `picked` 必须按号隔离: 号A 选 v1、号B 选 v4，
      如果全局取消, 后选的会把先选的清掉, 下次不带 --variant 投递就换了版本。
      account_id=None 保留老的全局语义(人工 CLI 指定版本时用)。
    """
    with closing(connect()) as c:
        if account_id is None:
            c.execute("UPDATE rewrite_tasks SET picked=0 WHERE article_id=?", (article_id,))
            c.execute("UPDATE rewrite_tasks SET picked=1 WHERE article_id=? AND variant_no=?",
                      (article_id, variant_no))
        else:
            acct = int(account_id)
            c.execute("UPDATE rewrite_tasks SET picked=0 WHERE article_id=? "
                      "AND COALESCE(account_id,0)=?", (article_id, acct))
            c.execute("UPDATE rewrite_tasks SET picked=1 WHERE article_id=? "
                      "AND variant_no=? AND COALESCE(account_id,0)=?",
                      (article_id, variant_no, acct))
        c.commit()


def parse_pushed(raw: str) -> dict[int, str]:
    """把 `pushed_accounts` 解析成 {号id: 草稿id}。

    *** 这里历史上出现过两种写法, 库里现在两种都还有 ***
        裸 id:      "1" / "1,2"
        带草稿 id:  "1:100000051,2:100000847"
    带草稿 id 是更早的写法(多号矩阵下每号各有一个草稿 id), 后来的 CLI / Web
    只写了裸 id。**两种都必须认** —— 只认裸 id 的读取器会把 "1:100000051"
    整条丢掉, 那两条历史记录的"已投过"事实就等于不存在, 防重复直接失效。
    (实测: `SELECT DISTINCT pushed_accounts` 六个非空值里就有两条是带冒号的。)

    冒号右边拿不到时记空串, 不要编一个 id 出来。
    """
    out: dict[int, str] = {}
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        a, _, m = part.partition(":")
        try:
            out[int(a)] = m.strip()
        except ValueError:
            continue
    return out


def pushed_ids(raw: str) -> set[int]:
    """只要"投过哪些号", 不要草稿 id。"""
    return set(parse_pushed(raw))


def format_pushed(d: dict[int, str]) -> str:
    """把 {号id: 草稿id} 写回存储格式。统一口径, 别让调用点各拼各的。"""
    return ",".join(f"{k}:{v}" if v else str(k) for k, v in sorted(d.items()))


def mark_pushed(task_id: int, account_id: int, media_id: str,
                html_path: str = "") -> str:
    """登记"这一版已经投到某个号", 返回写进去的 pushed_accounts 原文。

    ★ 为什么必须收敛成一个函数: 这个字段原先有 **三处**各自拼字符串
      (`main.cmd_push`、`server/routers/tasks._push_one`、`mpscan`), 结果库里
      同时躺着 `"1"`(裸 id) 和 `"1:100000051"`(带草稿 id) 两种写法,
      而读取端只认其中一种 ⇒ 另一类记录对防重复完全隐形。
      拼接逻辑只留一份, 这类不一致就不可能再出现。

    幂等: 同一个号重复登记只更新草稿 id, 不会写两遍。
    """
    with session() as c:
        row = c.execute("SELECT pushed_accounts FROM rewrite_tasks WHERE id=?",
                        (int(task_id),)).fetchone()
        got = parse_pushed(row[0] if row else "")
        got[int(account_id)] = (media_id or "").strip()
        raw = format_pushed(got)
        c.execute(
            "UPDATE rewrite_tasks SET pushed_accounts=?, "
            "draft_media_id=COALESCE(NULLIF(?,''), draft_media_id), "
            "status='drafted', error='', account_id=?, "
            # ★ 首次进草稿箱时间只写一次: 养号稿每日额度按它计数,
            #   重复登记(同号再投/换号重投)不能把它刷新成"今天"。
            "drafted_at=CASE WHEN COALESCE(drafted_at,0)=0 THEN ? "
            "                ELSE drafted_at END "
            "WHERE id=?",
            (raw, (media_id or "").strip(), int(account_id), time.time(), int(task_id)))
        c.commit()
    return raw


def my_links_of(row) -> list[str] | None:
    """从任务行取我方网盘链接白名单(投放前审计用)。

    三级兜底, 因为"白名单为空"和"不知道白名单"是两件事:
      1. 行里记了 my_links        → 用它(新数据都有);
      2. 没记但能拿到 article_id  → 回 redian 按文章取 my_pan_urls;
         ★ 旧实现到这里直接返回 None, 调用方于是**跳过整个审计**——
           等于历史稿的链接归属完全没人管。补上回源查询, 旧数据也能审。
      3. 都拿不到                 → None(调用方跳过, 而不是把空列表当"一个都没有"
         去误杀所有投放)。
    """
    try:
        raw = row["my_links"] if "my_links" in row.keys() else ""
    except Exception:  # noqa: BLE001
        raw = ""
    vals = [x.strip() for x in (raw or "").split("\n") if x.strip()]
    if vals:
        return vals
    try:
        aid = int(row["article_id"])
    except Exception:  # noqa: BLE001
        return None
    if aid <= 0:                       # 养号稿(article_id 为负)本来就没有链接
        return None
    try:
        from sources.redian_source import my_pan_links

        got = my_pan_links(aid)
    except Exception:  # noqa: BLE001
        return None
    return got or None


@dataclass(frozen=True)
class DraftSource:
    task_id: int
    appmsgid: str
    article_id: int
    links: tuple[str, ...]


class DraftSourceChanged(ValueError):
    """原稿来源与只读检查时的记录不一致。"""


def draft_source(account_id: int, appmsgid: str, task_id: int, *,
                 conn: sqlite3.Connection | None = None) -> DraftSource | None:
    """只接受全库唯一的号内草稿归属，并从同一行取得白名单。"""
    if not appmsgid or account_id <= 0 or task_id <= 0:
        return None
    if conn is None:
        with closing(connect()) as c:
            return draft_source(account_id, appmsgid, task_id, conn=c)
    owner = None
    for row in conn.execute(
        "SELECT id, article_id, my_links, pushed_accounts FROM rewrite_tasks "
        "WHERE instr(pushed_accounts, ?) > 0", (appmsgid,),
    ):
        # 查每段而不是整行 parse：重复号的前一次认领不能被后一次盖掉。
        parts = map(parse_pushed, row["pushed_accounts"].split(","))
        claims = [part[account_id] for part in parts if account_id in part]
        if appmsgid not in claims:
            continue
        if owner is not None or row["id"] != task_id or claims != [appmsgid]:
            return None
        owner = row
    if owner is None:
        return None
    return DraftSource(task_id, appmsgid, int(owner["article_id"] or 0),
                       tuple(my_links_of(owner) or ()))


def _draft_sources_match(c: sqlite3.Connection, account_id: int,
                         sources: Sequence[DraftSource]) -> bool:
    return all(draft_source(account_id, src.appmsgid, src.task_id, conn=c) == src
               for src in sources)


def next_variant_no(article_id: int) -> int:
    with closing(connect()) as c:
        r = c.execute("SELECT MAX(variant_no) FROM rewrite_tasks WHERE article_id=?",
                      (article_id,)).fetchone()
    return int(r[0] or 0) + 1


def stats() -> dict:
    with closing(connect()) as c:
        rows = list(c.execute(
            "SELECT status, picked, COALESCE(tokens,0), COALESCE(kind,'resource') FROM rewrite_tasks"))
    return {
        "tokens": sum(r[2] for r in rows),
        "total": len(rows),
        "rewritten": sum(1 for r in rows if r[0] == "rewritten"),
        "drafted": sum(1 for r in rows if r[0] == "drafted"),
        "failed": sum(1 for r in rows if r[0] == "failed"),
        "picked": sum(1 for r in rows if r[1]),
        # 养号稿单独计数: 它不占资源稿配额, 混在一起看会误判"今天发了多少资源"
        "nurture": sum(1 for r in rows if r[3] == "nurture"),
        "nurture_drafted": sum(1 for r in rows if r[3] == "nurture" and r[0] == "drafted"),
    }


# ---------------------------------------------------------------- 养号稿
def last_nurture_at(account_id: int | None = None) -> float:
    """最近一次养号稿出稿时间(0 = 从没出过)。

    ★ 必须按号查：两个号的养号节奏是各自独立的。A 号昨天出了，B 号今天该出；
      如果共用一条"上次时间"，B 号就要白等 3 天。
    """
    cond, args = _acct_clause(account_id)
    with closing(connect()) as c:
        r = c.execute(
            "SELECT MAX(COALESCE(updated_at, created_at, 0)) FROM rewrite_tasks "
            "WHERE kind='nurture' AND status IN ('rewritten','drafted')" + cond, args).fetchone()
    return float(r[0] or 0) if r else 0.0


def next_nurture_id() -> int:
    """养号稿没有 redian article_id, 用**负数**当主键。

    负数不会和 redian 的正数 id 撞, UNIQUE(article_id, variant_no) 照旧生效,
    UI 上一眼就能看出是养号稿(-1 就是第 1 篇)。
    """
    with closing(connect()) as c:
        r = c.execute("SELECT MIN(article_id) FROM rewrite_tasks WHERE kind='nurture'").fetchone()
    m = r[0] if r else None
    return -1 if m is None else min(-1, int(m) - 1)


def nurture_tasks(limit: int = 30, account_id: int | None = None) -> list[sqlite3.Row]:
    cond, args = _acct_clause(account_id)
    with closing(connect()) as c:
        return list(c.execute(
            "SELECT * FROM rewrite_tasks WHERE kind='nurture'" + cond +
            " ORDER BY article_id DESC, variant_no ASC LIMIT ?", (*args, limit)))


def nurture_pushed_today(account_id: int) -> int:
    """该号今天已新建进草稿箱的养号稿篇数(每日额度用)。

    ★ 按 `drafted_at` 而不是 `updated_at`: 后者任何一次改动(回填封面、改标题)
      都会把它刷新, 额度会被历史稿反复占用。
    老数据迁移前 drafted_at=0, 用 updated_at 兜底 —— 宁可少投一天,
    也不能因为历史稿没有 drafted_at 就判成"今天一篇都没投"而一口气补投十几篇。
    """
    with closing(connect()) as c:
        r = c.execute(
            "SELECT COUNT(*) FROM rewrite_tasks "
            "WHERE kind='nurture' AND status='drafted' AND COALESCE(account_id,0)=? "
            "  AND COALESCE(NULLIF(drafted_at,0), updated_at, 0) >= ?",
            (int(account_id), today_start())).fetchone()
    return int(r[0] or 0)


def nurture_backlog(account_id: int, limit: int = 10) -> list[sqlite3.Row]:
    """该号待投的养号稿(只出稿未投), 按出稿时间从早到晚。

    ★ 先出先投: 积压的都是几个月前生成的, 让最老的一篇先动,
      而不是每次挑最新那篇 —— 否则老稿永远轮不到, 草稿箱里全是新稿。
    """
    with closing(connect()) as c:
        return list(c.execute(
            "SELECT * FROM rewrite_tasks "
            "WHERE kind='nurture' AND status='rewritten' AND COALESCE(account_id,0)=? "
            "ORDER BY COALESCE(created_at, updated_at, 0) ASC, id ASC LIMIT ?",
            (int(account_id), max(1, int(limit)))))


def nurture_scheduled_today(account_id: int) -> bool:
    """该号今天是否已由养号定时器排过发表任务（每天每号最多一条）。

    ★ 按 `due_at` 的本地日判断而不是 created_at: 排程时间点固定在当天，
      重排/取消后同日再跑仍算"今天已经排过"，不会因为状态变化而重复建任务。
    """
    day = time.strftime("%Y-%m-%d", time.localtime())
    start = time.mktime(time.strptime(day, "%Y-%m-%d"))
    with closing(connect()) as c:
        return c.execute(
            "SELECT 1 FROM publish_schedules WHERE account_id=? "
            "AND created_by='nurture_scheduler' AND status<>'canceled' "
            "AND due_at>=? AND due_at<? LIMIT 1",
            (int(account_id), start, start + 86400)).fetchone() is not None


def nurture_drafted(account_id: int, *, exclude_appmsgid: str = "",
                    limit: int = 50) -> list[sqlite3.Row]:
    """该号草稿箱里**还没发表**的养号稿（供养号定时发表挑选）。

    ★ 只认 `pushed_accounts` 里带草稿 id 的（`号id:草稿id`）: 裸号记录拿不到
      appmsgid 就没法定位草稿，宁可跳过也不能猜一个 id。
    ★ 排除已有过**未取消**发表任务（任意状态）的稿：发表不改变
      `rewrite_tasks.status`（仍是 drafted），不过滤的话每天都会挑回同一篇。
      每篇最多自动试一次 —— 发成功的不该再发；被拦截/失败的那篇留在草稿箱
      转人工，不能让整个队列每天卡在同一篇上（limit=1 时后面的永远轮不到）。
    """
    with closing(connect()) as c:
        rows = list(c.execute(
            "SELECT * FROM rewrite_tasks t "
            "WHERE t.kind='nurture' AND t.status='drafted' "
            "AND COALESCE(t.account_id,0)=? AND instr(t.pushed_accounts, ?) > 0 "
            "AND NOT EXISTS (SELECT 1 FROM publish_schedules s "
            "  WHERE s.task_id=t.id AND s.account_id=t.account_id "
            "  AND s.created_by='nurture_scheduler' AND s.status<>'canceled') "
            "ORDER BY COALESCE(t.drafted_at, t.updated_at, 0) ASC, t.id ASC LIMIT ?",
            (int(account_id), f"{int(account_id)}:", max(1, int(limit)))))
    # 带草稿 id 的记录一定含冒号；裸号记录 parse 出来是空串，直接跳过。
    return [row for row in rows
            if parse_pushed(row["pushed_accounts"] or "").get(int(account_id), "")]


def set_task_account(task_id: int, account_id: int) -> None:
    with closing(connect()) as c:
        c.execute("UPDATE rewrite_tasks SET account_id=?, updated_at=? WHERE id=?",
                  (int(account_id), time.time(), int(task_id)))
        c.commit()


def set_task_cover(task_id: int, cover_url: str) -> None:
    """改一版的封面来源（只动封面字段，不碰状态/评分）。

    给「封面补正」用：历史成稿里存着 1:1 方图封面或干脆没封面，重挑一张
    合格封面后回写。投放时 `dispatch._cover_url` 会把它转成微信 CDN 链接，
    所以这里存本地路径或 http 链接都行。
    """
    with closing(connect()) as c:
        c.execute("UPDATE rewrite_tasks SET cover_url=?, updated_at=? WHERE id=?",
                  ((cover_url or "").strip(), time.time(), int(task_id)))
        c.commit()


def account_stats(account_id: int) -> dict:
    """单个账号的产出概览(账号切换时顶栏显示)。"""
    with closing(connect()) as c:
        rows = list(c.execute(
            "SELECT status, COALESCE(kind,'resource') FROM rewrite_tasks WHERE account_id=?",
            (int(account_id),)))
    return {
        "rewritten": sum(1 for r in rows if r[0] == "rewritten"),
        "drafted": sum(1 for r in rows if r[0] == "drafted"),
        "nurture": sum(1 for r in rows if r[1] == "nurture"),
    }


# ---------------------------------------------------------------- 决策审计
def today_start() -> float:
    """今天 0 点的时间戳(本地时区)。

    ★ 不能用 time.time() - 86400 之类近似 —— 配额是"每天几篇",
      24 小时滚动窗口会在临界点多放一批出去。
    """
    now = time.localtime()
    return time.mktime((now.tm_year, now.tm_mon, now.tm_mday, 0, 0, 0, 0, 0, -1))


def drafted_today(account_id: int | None = None) -> int:
    """今天已经投进草稿箱的篇数(按 article_id 去重)。仅用于展示。"""
    cond, args = _acct_clause(account_id)
    with closing(connect()) as c:
        r = c.execute(
            "SELECT COUNT(DISTINCT article_id) FROM rewrite_tasks "
            "WHERE status='drafted' AND COALESCE(updated_at,0) >= ?" + cond,
            (today_start(), *args)).fetchone()
    return int(r[0] or 0)


def advanced_today(account_id: int | None = None) -> int:
    """今天已推进的篇数(**洗稿出稿或投草稿都算**) —— 这才是每日配额的消耗量。

    ★ 配额如果只统计 status='drafted', 在"不自动投草稿"的默认模式下永远不消耗,
      调度每小时一轮就会每轮再产 3 篇, 一天下来几十篇, 配额形同虚设。

    account_id: None = 全局累计; 给值 = 这个号今天推进了几篇。
                多账号下配额本来就该**每个号各自算**(3 篇/天/号)，
                一个号被配额卡住不该连累另一个号。
    """
    cond, args = _acct_clause(account_id)
    with closing(connect()) as c:
        r = c.execute(
            "SELECT COUNT(DISTINCT article_id) FROM rewrite_tasks "
            "WHERE status IN ('rewritten','drafted') AND COALESCE(updated_at,0) >= ?" + cond,
            (today_start(), *args)).fetchone()
    return int(r[0] or 0)


def today_titles(account_id: int | None = None) -> list[str]:
    """今天已推进(出稿/投草稿)的源标题 —— 供类目多样性约束"记住今天发过什么"。

    ★ 为什么需要它: 类目多样性如果只看**本批候选**, 那约束就是个摆设 ——
      调度每小时跑一轮, 每轮各自看到"本批没有重复类目", 一天下来照样全是招聘公告。
      必须把今天已经发出去的类目也占上坑位。
    """
    cond, args = _acct_clause(account_id)
    with closing(connect()) as c:
        return [r[0] for r in c.execute(
            "SELECT DISTINCT src_title FROM rewrite_tasks "
            "WHERE status IN ('rewritten','drafted') AND COALESCE(updated_at,0) >= ?"
            " AND TRIM(COALESCE(src_title,''))<>''" + cond,
            (today_start(), *args)) if r[0]]


def today_resource_accounts() -> list[tuple[str, int, int]]:
    """今天已推进的 (res_key, article_id, account_id) —— 供"每资源每天几个号"判断。

    ★ 为什么按"今天"而不是"当前这一批": 调度每小时一轮、每个号各自 evaluate,
      只看本批等于没有约束 —— 一个资源在一轮里被 8 个号铺完后, 下一轮又从 0 开始数。
    ★ res_key 对早期记录是空串(这一列后加), 调用方要用 redian 的 resource_map()
      按 article_id 反查兜底, 否则老数据统计不到。
    """
    with closing(connect()) as c:
        return [(str(r[0] or ""), int(r[1] or 0), int(r[2] or 0)) for r in c.execute(
            "SELECT COALESCE(res_key,''), COALESCE(article_id,0), COALESCE(account_id,0) "
            "FROM rewrite_tasks WHERE status IN ('rewritten','drafted') "
            "AND COALESCE(updated_at,0) >= ?", (today_start(),))]


def today_account_targets() -> list[tuple[int, str, int]]:
    """今天已推进的 (account_id, src_title, article_id) —— 供"每实体每天几个号"判断。

    ★ 与 today_resource_accounts 的区别: 那个按**盘链**统计(一个资源 = 一条盘链),
      这个按**源标题**统计。同一篇资源在不同号上转存会得到不同 share id ——
      盘链层面看着是几个资源, 在搜一搜里却是**同一个词**在互相抢排名, 那才是要限的东西。
    """
    with closing(connect()) as c:
        return [(int(r[0] or 0), str(r[1] or ""), int(r[2] or 0)) for r in c.execute(
            "SELECT COALESCE(account_id,0), COALESCE(src_title,''), "
            "COALESCE(article_id,0) FROM rewrite_tasks "
            "WHERE status IN ('rewritten','drafted') AND COALESCE(updated_at,0) >= ?",
            (today_start(),))]


def own_titles(limit: int = 300, account_id: int | None = None) -> list[str]:
    """已出过稿的源标题(用于"账号匹配"因子 —— 判断类目垂直度)。"""
    cond, args = _acct_clause(account_id)
    with closing(connect()) as c:
        return [r[0] for r in c.execute(
            "SELECT DISTINCT src_title FROM rewrite_tasks "
            "WHERE status IN ('rewritten','drafted') AND TRIM(COALESCE(src_title,''))<>''"
            + cond + " ORDER BY id DESC LIMIT ?", (*args, limit)) if r[0]]


def history_articles(days: int, account_id: int | None = None) -> list[tuple[int, str, float]]:
    """冷却期内出过稿的 (article_id, src_title, updated_at) —— 供同资源冷却判断。"""
    cut = time.time() - days * 86400
    cond, args = _acct_clause(account_id)
    with closing(connect()) as c:
        return [(int(r[0]), r[1] or "", float(r[2] or 0)) for r in c.execute(
            "SELECT article_id, src_title, updated_at FROM rewrite_tasks "
            "WHERE status IN ('rewritten','drafted') AND COALESCE(updated_at,0) >= ?"
            + cond, (cut, *args))]


def save_decision(d: dict) -> int:
    with closing(connect()) as c:
        cur = c.execute(
            "INSERT INTO decisions (article_id, account_id, title, res_key, score, action, factors,"
            " reasons, blocks, variants, style, theme, acted, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (d.get("article_id", 0), int(d.get("account_id", 0) or 0), d.get("title", ""),
             d.get("res_key", ""),
             float(d.get("score", 0)), d.get("action", ""), d.get("factors", ""),
             d.get("reasons", ""), d.get("blocks", ""), int(d.get("variants", 0)),
             d.get("style", ""), d.get("theme", ""), 1 if d.get("acted") else 0, time.time()))
        c.commit()
        return int(cur.lastrowid)


def mark_decision(decision_id: int, acted: bool = True) -> None:
    with closing(connect()) as c:
        c.execute("UPDATE decisions SET acted=? WHERE id=?", (1 if acted else 0, decision_id))
        c.commit()


def recent_decisions(limit: int = 100, since_hours: int = 0,
                     account_id: int | None = None) -> list[sqlite3.Row]:
    cond, args = _acct_clause(account_id)
    with closing(connect()) as c:
        if since_hours:
            cut = time.time() - since_hours * 3600
            return list(c.execute(
                "SELECT * FROM decisions WHERE created_at >= ?" + cond +
                " ORDER BY id DESC LIMIT ?", (cut, *args, limit)))
        return list(c.execute("SELECT * FROM decisions WHERE 1=1" + cond +
                              " ORDER BY id DESC LIMIT ?", (*args, limit)))


def latest_decision_map(account_id: int | None = None,
                        limit: int = 5000) -> dict[int, sqlite3.Row]:
    """每个 article_id 的**最新一条**决策，供 record() 判断"这轮结论变没变"。

    ★ 为什么要它: evaluate 每小时给整池(约 260 条)各写一行, 一天 6 千行、
      30 天约 200MB。绝大多数候选的结论(hold/skip)一天都不变, 重复写没有信息量。
      只记"变了的"和 publish, 审计能力不降, 体量降一个数量级。
    limit: 最多回看多少行。超出时个别文章会被当成"没有历史"再记一次, 不影响正确性。
    """
    cond, args = _acct_clause(account_id)
    with closing(connect()) as c:
        rows = c.execute(
            "SELECT * FROM decisions WHERE 1=1" + cond + " ORDER BY id DESC LIMIT ?",
            (*args, int(limit)))
        out: dict[int, sqlite3.Row] = {}
        for r in rows:
            out.setdefault(int(r["article_id"]), r)
        return out


def decision_summary(since_hours: int = 24, account_id: int | None = None) -> dict:
    rows = recent_decisions(limit=2000, since_hours=since_hours, account_id=account_id)
    out = {"total": len(rows), "publish": 0, "hold": 0, "skip": 0, "acted": 0}
    for r in rows:
        a = r["action"] or ""
        if a in out:
            out[a] += 1
        out["acted"] += 1 if r["acted"] else 0
    return out


def prune_decisions(days: int = 30) -> int:
    """清掉过老的决策流水。

    每轮 evaluate 会给整池(60 条)各写一行, 小时级 cron 一天就是上千行;
    不设保留期, 这张只写不读的审计表会无限膨胀。
    """
    cut = time.time() - days * 86400
    with closing(connect()) as c:
        n = int(c.execute("DELETE FROM decisions WHERE created_at < ?", (cut,)).rowcount)
        # ★ closing() 只负责关连接, **不会提交事务** —— 不显式 commit, DELETE 会被
        #   静默回滚(实测 rowcount 报 118, 表里一行没少)。
        c.commit()
        return n


# ---------------------------------------------------------------- 续期流水
def log_renew(*, account_id: int, account_label: str = "", action: str = "renew",
              ok: bool = False, reason: str = "", permit: bool = False, ret: int = 0,
              last_login_ts: float = 0.0, age_h: float | None = None,
              days_left: float | None = None, write_ok: bool = False,
              switched: bool = False, changed: bool = False,
              duration_ms: int = 0, note: str = "") -> None:
    """追加一条续期流水。写失败不影响续期主流程（流水不是业务依赖）。"""
    with closing(connect()) as c:
        c.execute(
            "INSERT INTO renew_attempts (account_id, account_label, action, ok, "
            "reason, permit, ret, last_login_ts, age_h, days_left, write_ok, switched, "
            "changed, duration_ms, note, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (int(account_id or 0), account_label or "", action or "",
             1 if ok else 0, (reason or "")[:40], 1 if permit else 0, int(ret or 0),
             float(last_login_ts or 0),
             None if age_h is None else float(age_h),
             None if days_left is None else float(days_left),
             1 if write_ok else 0, 1 if switched else 0, 1 if changed else 0,
             int(duration_ms or 0), (note or "")[:500], time.time()))
        c.commit()


def renew_attempts(days: int = 14, account_id: int | None = None,
                   limit: int = 5000) -> list[sqlite3.Row]:
    """最近的续期流水（默认 14 天），按时间升序，方便直接算间隔。"""
    cut = time.time() - max(1, int(days)) * 86400
    sql = "SELECT * FROM renew_attempts WHERE created_at >= ?"
    args: list = [cut]
    if account_id is not None:
        sql += " AND account_id=?"
        args.append(int(account_id))
    sql += " ORDER BY created_at ASC LIMIT ?"
    args.append(int(limit))
    with closing(connect()) as c:
        return list(c.execute(sql, tuple(args)))


# ---------------------------------------------------------------- 代理池
def _enc_proxy_url(url: str) -> str:
    """代理 URL 里通常带 user:pass，落库前用与 cookie 同一把 Fernet 加密。"""
    value = (url or "").strip()
    if not value or value.startswith("enc:"):
        return value
    from publishers.mp_session import _encrypt

    return "enc:" + _encrypt(value)


def _dec_proxy_url(value: str) -> str:
    text = str(value or "")
    if not text.startswith("enc:"):
        return text  # 老库/手工插入的明文
    from publishers.mp_session import _decrypt

    plain = _decrypt(text[4:])
    return plain if isinstance(plain, str) else ""


def add_proxy(label: str, url: str, note: str = "", group_name: str = "",
              expires_on: str = "", extract_url: str = "") -> int:
    """新增/复用一个代理（按 url 去重）。"""
    pid, _ = add_proxy_ex(label, url, note=note, group_name=group_name,
                          expires_on=expires_on, extract_url=extract_url)
    return pid


def add_proxy_ex(label: str, url: str, note: str = "", group_name: str = "",
                 expires_on: str = "", extract_url: str = "") -> tuple[int, bool]:
    """返回 (id, 是否新建)。批量导入时用 created 区分新增/更新。"""
    plain = (url or "").strip()
    enc = _enc_proxy_url(plain)
    with closing(connect()) as c:
        # Fernet 带随机 IV：同一明文每次密文不同，不能按密文查重。
        # 代理池规模很小，逐行解密找同一 URL 即可（同时兼容老库明文）。
        row = None
        for r in c.execute("SELECT id, url FROM mp_proxies").fetchall():
            if _dec_proxy_url(r["url"]) == plain:
                row = r
                break
        if row:
            c.execute(
                "UPDATE mp_proxies SET url=?, label=?, note=?, group_name=?, enabled=1, "
                "expires_on=COALESCE(NULLIF(?, ''), expires_on), "
                "extract_url=COALESCE(NULLIF(?, ''), extract_url) WHERE id=?",
                (enc, label or "", note or "", group_name or "", expires_on or "",
                 _enc_proxy_url(extract_url) if extract_url else "", int(row[0])))
            c.commit()
            return int(row[0]), False
        cur = c.execute(
            "INSERT INTO mp_proxies (label, url, group_name, note, expires_on, "
            "extract_url, created_at) VALUES (?,?,?,?,?,?,?)",
            (label or "", enc, group_name or "", note or "", expires_on or "",
             _enc_proxy_url(extract_url) if extract_url else "", time.time()))
        c.commit()
        return int(cur.lastrowid), True


def update_proxy_meta(proxy_id: int, *, expires_on: str | None = None,
                      extract_url: str | None = None,
                      note: str | None = None) -> bool:
    fields: list[str] = []
    args: list = []
    for col, val in (("expires_on", expires_on), ("extract_url", extract_url),
                     ("note", note)):
        if val is not None:
            fields.append(f"{col}=?")
            args.append(_enc_proxy_url(val) if col == "extract_url" and val else val)
    if not fields:
        return False
    args.append(int(proxy_id))
    with closing(connect()) as c:
        cur = c.execute(f"UPDATE mp_proxies SET {', '.join(fields)} WHERE id=?", args)
        c.commit()
        return cur.rowcount > 0


def list_proxies(enabled_only: bool = False,
                 group_name: str | None = None) -> list[dict]:
    """返回代理行（url 已解密）。写库时 url 是 Fernet 密文。"""
    sql = "SELECT * FROM mp_proxies WHERE 1=1"
    args: list = []
    if enabled_only:
        sql += " AND enabled=1"
    if group_name is not None:
        sql += " AND COALESCE(group_name,'')=?"
        args.append(group_name)
    sql += " ORDER BY status='healthy' DESC, latency_ms ASC, id"
    with closing(connect()) as c:
        rows = list(c.execute(sql, tuple(args)))
    out: list[dict] = []
    for r in rows:
        item = dict(r)
        item["url"] = _dec_proxy_url(item.get("url", ""))
        item["extract_url"] = _dec_proxy_url(item.get("extract_url", ""))
        out.append(item)
    return out


def update_proxy_check(proxy_id: int, status: str, latency_ms: int = 0,
                       exit_ip: str = "", ts: float | None = None) -> None:
    with closing(connect()) as c:
        c.execute(
            "UPDATE mp_proxies SET status=?, latency_ms=?, exit_ip=?, last_check=? "
            "WHERE id=?",
            (status or "unknown", int(latency_ms or 0), exit_ip or "",
             float(ts or time.time()), int(proxy_id)))
        c.commit()


def delete_proxy(proxy_id: int) -> bool:
    with closing(connect()) as c:
        cur = c.execute("DELETE FROM mp_proxies WHERE id=?", (int(proxy_id),))
        c.commit()
        return cur.rowcount > 0


def pick_proxy(seed: str, group_name: str = "") -> str:
    """按 seed 稳定选一个可用代理：优先 healthy，其次 slow/unknown。

    ★ 失败代理（status=failed）**永不分配**；已过期的代理也不会分配；
      全组都不可用时返回空（宁可本机 IP，也不要把请求打到坏代理上）。
    """
    rows = list_proxies(enabled_only=True, group_name=group_name or None)
    if not rows:
        return ""
    today = time.strftime("%Y-%m-%d")
    usable = [
        r for r in rows
        if (r["status"] or "unknown") in ("healthy", "slow", "unknown", "")
        and (not r["expires_on"] or str(r["expires_on"]) >= today)
    ]
    if not usable:
        return ""
    healthy = [r for r in usable if (r["status"] or "") == "healthy"]
    pool = healthy or usable
    n = int(hashlib.md5((seed or "default").encode("utf-8")).hexdigest()[:8], 16)
    return str(pool[n % len(pool)]["url"])


# ---------------------------------------------------------------- 定时发表
#: 这些状态算"已终结"，不再被调度器扫描
PUBLISH_DONE = ("sent", "failed", "unknown", "canceled")


def _mass_on_day(c: sqlite3.Connection, account_id: int, ts: float) -> bool:
    """该号在 ts 所在的本地日是否已有未取消的群发任务。"""
    day = time.strftime("%Y-%m-%d", time.localtime(float(ts)))
    start = time.mktime(time.strptime(day, "%Y-%m-%d"))
    return c.execute(
        "SELECT 1 FROM publish_schedules WHERE account_id=? AND mode='mass' "
        "AND status<>'canceled' AND due_at>=? AND due_at<? LIMIT 1",
        (int(account_id or 0), start, start + 86400),
    ).fetchone() is not None


def mass_on_day(account_id: int, ts: float) -> bool:
    with closing(connect()) as c:
        return _mass_on_day(c, int(account_id or 0), float(ts))


def _insert_schedule(c: sqlite3.Connection, *, account_id: int, appmsgid: str,
                     due_at: float, task_id: int = 0, article_id: int = 0,
                     html_path: str = "", title: str = "", mode: str = "publish",
                     confirm_mass: bool = False, notify: bool = False,
                     source_task_ids: str = "", created_by: str = "",
                     allow_second_mass: bool = False) -> int:
    mode = mode or "publish"
    # 每个号每天只能群发一次（本机实测，以账号实际权限为准）；
    # 同号同本地日已有群发时直接拒绝，避免到点才发现。
    # ★ 唯一的例外是显式补发（`create_resend_schedule`）：原任务结果未知且
    #   今天确实没发出去，才允许同号同日再建一条。自动合并和普通建任务
    #   永远走默认值，不会被放宽。
    if (mode == "mass" and not allow_second_mass
            and _mass_on_day(c, int(account_id or 0), float(due_at))):
        raise sqlite3.IntegrityError("同号当天已有群发任务")
    now = time.time()
    cur = c.execute(
        "INSERT INTO publish_schedules "
        "(account_id, appmsgid, task_id, article_id, html_path, title, "
        " mode, confirm_mass, notify, source_task_ids, due_at, status, "
        " created_by, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,'pending',?,?,?)",
        (int(account_id or 0), str(appmsgid or ""), int(task_id or 0),
         int(article_id or 0), html_path or "", title or "", mode or "publish",
         int(bool(confirm_mass)), int(bool(notify)), source_task_ids or "",
         float(due_at), created_by or "", now, now),
    )
    return int(cur.lastrowid or 0)


def create_schedule(*, account_id: int, appmsgid: str, due_at: float,
                    task_id: int = 0, article_id: int = 0, html_path: str = "",
                    title: str = "", mode: str = "publish",
                    confirm_mass: bool = False, notify: bool = False,
                    source_task_ids: str = "", created_by: str = "") -> int:
    """建一条定时发表。返回新行 id；同一草稿已有在途记录时返回 0。"""
    try:
        with session() as c:
            return _insert_schedule(
                c, account_id=account_id, appmsgid=appmsgid, due_at=due_at,
                task_id=task_id, article_id=article_id, html_path=html_path, title=title,
                mode=mode, confirm_mass=confirm_mass, notify=notify,
                source_task_ids=source_task_ids, created_by=created_by)
    except sqlite3.IntegrityError:
        return 0


def list_schedules(*, status: str = "", account_id: int | None = None,
                   limit: int = 100, offset: int = 0) -> list[sqlite3.Row]:
    """列出定时发表。status 可传单值或逗号分隔。"""
    sql = "SELECT * FROM publish_schedules WHERE 1=1"
    args: list = []
    if status:
        parts = [s.strip() for s in status.split(",") if s.strip()]
        if parts:
            sql += f" AND status IN ({','.join('?' * len(parts))})"
            args.extend(parts)
    if account_id is not None:
        sql += " AND account_id=?"
        args.append(int(account_id))
    sql += " ORDER BY due_at DESC, id DESC LIMIT ? OFFSET ?"
    args.extend([max(1, int(limit)), max(0, int(offset))])
    with closing(connect()) as c:
        return c.execute(sql, args).fetchall()


def get_schedule(schedule_id: int, *, conn: sqlite3.Connection | None = None
                 ) -> sqlite3.Row | None:
    if conn is None:
        with closing(connect()) as c:
            return get_schedule(schedule_id, conn=c)
    return conn.execute("SELECT * FROM publish_schedules WHERE id=?",
                        (int(schedule_id),)).fetchone()


_DUE_SCHEDULE = "status='pending' AND due_at<=? AND COALESCE(next_try_at,0)<=?"


def _claim_schedule(c: sqlite3.Connection, schedule_id: int, now: float, lease_sec: int, *,
                    immediate: bool = False) -> sqlite3.Row | None:
    eligible = "status IN ('pending','failed')" if immediate else _DUE_SCHEDULE
    times = () if immediate else (now, now)
    cur = c.execute(
        "UPDATE publish_schedules SET status='running', lease_until=?, updated_at=?, "
        "attempts=COALESCE(attempts,0)+1 WHERE id=? AND COALESCE(clicked_at,0)=0 "
        f"AND {eligible}", (now + max(60, int(lease_sec)), now, schedule_id, *times),
    )
    return get_schedule(schedule_id, conn=c) if cur.rowcount else None


def claim_due(limit: int = 5, lease_sec: int = 900) -> list[sqlite3.Row]:
    """只抢未标记提交且已到期的任务；选中和抢占在同一事务内。"""
    claimed = []
    with session() as c:
        c.execute("BEGIN IMMEDIATE")
        now = time.time()
        rows = c.execute(
            f"SELECT id FROM publish_schedules WHERE {_DUE_SCHEDULE} "
            "AND COALESCE(clicked_at,0)=0 ORDER BY due_at, id LIMIT ?",
            (now, now, max(1, int(limit))),
        ).fetchall()
        for row in rows:
            claimed_row = _claim_schedule(c, row["id"], now, lease_sec)
            if claimed_row is not None:
                claimed.append(claimed_row)
    return claimed


def claim_schedule_now(schedule_id: int, lease_sec: int = 900) -> sqlite3.Row | None:
    """立即执行忽略到期与退避；不抢已标记、在途或结果不确定的任务。"""
    try:
        with session() as c:
            c.execute("BEGIN IMMEDIATE")
            return _claim_schedule(c, int(schedule_id), time.time(), lease_sec, immediate=True)
    except sqlite3.IntegrityError:
        return None  # ux_publish_active：同号同稿另有在途任务


def recover_stale() -> int:
    """回收崩溃遗留的 running（租约过期）→ **一律落 unknown**，绝不重排。

    ★ 崩溃时浏览器可能已经点过提交了。重排 = 可能发两遍。宁可转人工核对。
    """
    now = time.time()
    with session() as c:
        cur = c.execute(
            "UPDATE publish_schedules SET status='unknown', "
            "last_error='进程在发表过程中退出，已点过提交时可能已发出，请人工核对', "
            "result='stale-recovered', lease_until=0, next_try_at=0, updated_at=? "
            "WHERE status='running' AND COALESCE(lease_until,0)<=?",
            (now, now),
        )
        return int(cur.rowcount or 0)


_LIVE_SCHEDULE = "id=? AND status='running' AND attempts=? AND lease_until=? AND lease_until>?"


def _follow_merge_batch(c: sqlite3.Connection, claim: sqlite3.Row, status: str,
                        now: float) -> None:
    """把本次发表结果同步到这条排程归属的合并批次。

    2026-12-02 实测：批次建好后一直是 `scheduled`，`/publish/merge/status`
    的「仅合并」恒为 0。这里只做**跟随**：必须同号、同合并稿、批次正指向本条
    排程，且批次停在 `scheduled` / `unknown` —— 任何一项不符都不改批次。只在
    终态（sent/failed/unknown）跟随；可重试的失败保持原状态，排程自己退避。
    `unknown` 是补发场景：结果未知的旧排程 → 补建新排程（批次改指新排程、
    仍是 `unknown`），新排程发出后这里才能把它推到 `sent`。
    """
    if str(claim["created_by"] or "") != "merge_scheduler":
        return
    cur = c.execute(
        "UPDATE merge_batches SET status=?, updated_at=? "
        "WHERE account_id=? AND merged_appmsgid=? AND schedule_id=? "
        "AND status IN ('scheduled','unknown')",
        (status, now, int(claim["account_id"] or 0), str(claim["appmsgid"] or ""),
         int(claim["id"])))
    if not cur.rowcount:
        return
    # 已发出但批次还挂着清理说明（`merge_cleanup_ready` 的 posted 分支写入），
    # 结果已确定，这条说明不再需要（原稿留在箱里是事实，批次状态已说明结果）。
    if status == "sent":
        c.execute(
            "UPDATE merge_batches SET error='', updated_at=? "
            "WHERE account_id=? AND merged_appmsgid=? AND schedule_id=? "
            "AND status='sent' AND error<>''",
            (now, int(claim["account_id"] or 0), str(claim["appmsgid"] or ""),
             int(claim["id"])))


def backfill_merge_batch_status() -> int:
    """把历史上停在 `scheduled`、但排程早已终结的批次按排程结果对账。

    2026-12-02 之前 `finish_schedule` 从不推进批次，线上 9 条今日批次与 12-01
    所有批次都卡在 `scheduled`。只补「本条排程确已终态」的批次：`sent`/`failed`/
    `unknown` 三种，`pending`/`running`/`canceled` 一律不动（还在途的批次保持
    `scheduled`，由 `finish_schedule` 正常跟随）。返回更新行数，只读追加。
    """
    now = time.time()
    with session() as c:
        cur = c.execute(
            "UPDATE merge_batches SET status="
            "COALESCE((SELECT s.status FROM publish_schedules s "
            "          WHERE s.id=merge_batches.schedule_id "
            "            AND s.account_id=merge_batches.account_id "
            "            AND s.appmsgid=merge_batches.merged_appmsgid "
            "            AND s.created_by='merge_scheduler' "
            "            AND s.status IN ('sent','failed','unknown')), 'scheduled'), "
            "updated_at=? "
            "WHERE status='scheduled' AND EXISTS ("
            "  SELECT 1 FROM publish_schedules s "
            "  WHERE s.id=merge_batches.schedule_id "
            "    AND s.account_id=merge_batches.account_id "
            "    AND s.appmsgid=merge_batches.merged_appmsgid "
            "    AND s.created_by='merge_scheduler' "
            "    AND s.status IN ('sent','failed','unknown'))",
            (now,))
        return int(cur.rowcount or 0)


def _lease_args(claim: sqlite3.Row, now: float) -> tuple[int, int, float, float]:
    return claim["id"], claim["attempts"], claim["lease_until"], now


def record_schedule_click(claim: sqlite3.Row, *,
                          sources: Sequence[DraftSource] = ()) -> bool:
    """持有有效租约且此前未标记才能首次写入；本篇来源在同一事务内复核。"""
    with session() as c:
        c.execute("BEGIN IMMEDIATE")
        now = time.time()
        if sources and not _draft_sources_match(c, int(claim["account_id"]), sources):
            return False
        cur = c.execute(
            "UPDATE publish_schedules SET clicked_at=?, updated_at=? "
            f"WHERE {_LIVE_SCHEDULE} AND COALESCE(clicked_at,0)=0",
            (now, now, *_lease_args(claim, now)),
        )
        return cur.rowcount == 1


def finish_schedule(claim: sqlite3.Row, *, verdict: str, clicked: bool = False,
                    retry_at: float = 0, last_error: str = "", result: str = "") -> bool:
    """提交本次结果；只能由当前租约持有人收尾，退避以库内点击标记为准。"""
    with session() as c:
        c.execute("BEGIN IMMEDIATE")
        now = time.time()
        row = c.execute(f"SELECT clicked_at FROM publish_schedules WHERE {_LIVE_SCHEDULE}",
                        _lease_args(claim, now)).fetchone()
        if row is None:
            return False
        # 浏览器报告点过而库内还没有标记时，保守地补写，绝不重排。
        clicked_at = float(row["clicked_at"] or 0) or (now if clicked else 0)
        if verdict == "sent":
            status = "sent"
        elif verdict == "failed":
            status = "pending" if retry_at and not clicked_at else "failed"
        elif verdict == "blocked" and not clicked_at:
            status = "failed"
        else:
            status = "unknown"
        c.execute(
            "UPDATE publish_schedules SET status=?, clicked_at=?, lease_until=0, "
            "next_try_at=?, sent_at=?, last_error=?, result=?, updated_at=? WHERE id=?",
            (status, clicked_at, retry_at if status == "pending" else 0,
             now if status == "sent" else 0, last_error[:2000], result[:2000], now, claim["id"]),
        )
        if status in {"sent", "failed", "unknown"}:
            _follow_merge_batch(c, claim, status, now)
        return True


def cancel_schedule(schedule_id: int) -> bool:
    """取消一条还没跑的定时。已经在跑/已经终结的不动。"""
    with session() as c:
        cur = c.execute(
            "UPDATE publish_schedules SET status='canceled', updated_at=? "
            "WHERE id=? AND status='pending'",
            (time.time(), int(schedule_id)),
        )
        return cur.rowcount > 0


def publish_stats() -> dict:
    """定时发表概况：各状态计数 + 累计已群发数（不是剩余额度）。"""
    out = {"pending": 0, "running": 0, "sent": 0, "failed": 0,
           "unknown": 0, "canceled": 0, "mass_sent": 0, "next_due": 0.0}
    with closing(connect()) as c:
        for r in c.execute("SELECT status, COUNT(*) n FROM publish_schedules "
                           "GROUP BY status"):
            if r["status"] in out:
                out[r["status"]] = int(r["n"])
        row = c.execute(
            "SELECT COUNT(*) n FROM publish_schedules WHERE status='sent' AND mode='mass'"
        ).fetchone()
        out["mass_sent"] = int(row["n"] if row else 0)
        row = c.execute(
            "SELECT MIN(due_at) t FROM publish_schedules WHERE status='pending'"
        ).fetchone()
        out["next_due"] = float(row["t"] or 0) if row else 0.0
    return out


# ---------------------------------------------------------------- 多图文合并
#: 合并批次里这些状态算"已终结"
MERGE_DONE = ("merged", "sent", "failed", "unknown", "skipped")


def create_merge_batch(*, account_id: int, merge_date: str, item_count: int = 0,
                       source_task_ids: str = "", source_appmsgids: str = "",
                       merged_appmsgid: str = "", schedule_id: int = 0,
                       status: str = "pending") -> int:
    """登记一条合并批次。同号同日已有记录时返回 0（UNIQUE 约束兜底）。

    ★ 这条唯一约束是"一天只合并一次"的第一道保险：调度器每 5 分钟扫一轮，
      没有它同一批稿子会被反复合进不同的多图文草稿，而原稿已被删掉。
    """
    now = time.time()
    try:
        with session() as c:
            cur = c.execute(
                "INSERT INTO merge_batches "
                "(account_id, merge_date, item_count, source_task_ids, "
                " source_appmsgids, merged_appmsgid, schedule_id, status, "
                " created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (int(account_id or 0), str(merge_date or ""), int(item_count or 0),
                 source_task_ids or "", source_appmsgids or "",
                 str(merged_appmsgid or ""), int(schedule_id or 0),
                 status or "pending", now, now),
            )
            return int(cur.lastrowid or 0)
    except sqlite3.IntegrityError:
        return 0


def get_merge_batch(account_id: int, merge_date: str) -> sqlite3.Row | None:
    with closing(connect()) as c:
        return c.execute(
            "SELECT * FROM merge_batches WHERE account_id=? AND merge_date=?",
            (int(account_id), str(merge_date))).fetchone()


def get_merge_batch_by_id(batch_id: int) -> sqlite3.Row | None:
    with closing(connect()) as c:
        return c.execute("SELECT * FROM merge_batches WHERE id=?",
                         (int(batch_id),)).fetchone()


def merge_batches_for_draft(account_id: int, appmsgid: str, *,
                            conn: sqlite3.Connection | None = None) -> list[sqlite3.Row]:
    """按号查稿；两行就足以判定绑定不唯一。"""
    if conn is None:
        with closing(connect()) as c:
            return merge_batches_for_draft(account_id, appmsgid, conn=c)
    return conn.execute(
        "SELECT * FROM merge_batches WHERE account_id=? AND merged_appmsgid=? LIMIT 2",
        (account_id, appmsgid)).fetchall()


def claim_original(task_id: int, *, article_id: int = 0, account_id: int = 0,
                   merge_date: str = "") -> bool:
    """全局认领一次原创声明；同一成稿重复认领返回 False。"""
    if int(task_id or 0) <= 0:
        return False
    with session() as c:
        cur = c.execute(
            "INSERT OR IGNORE INTO orig_declarations "
            "(task_id, article_id, account_id, merge_date, appmsgid, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (int(task_id), int(article_id or 0), int(account_id or 0),
             merge_date or "", "", time.time()),
        )
        return int(cur.rowcount or 0) == 1


def _mass_sent_on_day(c: sqlite3.Connection, account_id: int, ts: float) -> bool:
    """该号在 ts 所在本地日是否已经有**真的发出去**的群发。"""
    day = time.strftime("%Y-%m-%d", time.localtime(float(ts)))
    start = time.mktime(time.strptime(day, "%Y-%m-%d"))
    return c.execute(
        "SELECT 1 FROM publish_schedules WHERE account_id=? AND mode='mass' "
        "AND status='sent' AND due_at>=? AND due_at<? LIMIT 1",
        (int(account_id or 0), start, start + 86400),
    ).fetchone() is not None


def create_resend_schedule(*, account_id: int, appmsgid: str, due_at: float,
                           previous_schedule_id: int) -> int:
    """给「结果未知且已核实今天没发出去」的群发补一条同稿新任务。

    ★ 这是同号同日第二条群发的**唯一**入口。三个条件缺一不可：
      1. 上一条是同号同稿、状态 `unknown`、已点过提交（否则应走普通重试）；
      2. 该号今天没有任何 `sent` 的群发（真发出去过就绝不能再发）；
      3. 该稿仍唯一绑定在一个 `scheduled` 合并批次上，篇数与来源任务一致。
    成功后把批次的 `schedule_id` 指向新任务 —— 发表时的逐篇审计因此继续
    按新排程核对合并稿来源，旧任务的 unknown 记录原样保留作为账本。

    任一条件不满足返回 0（不建任何行）。
    """
    with session() as c:
        c.execute("BEGIN IMMEDIATE")
        prev = get_schedule(previous_schedule_id, conn=c)
        if (prev is None or int(prev["account_id"] or 0) != int(account_id)
                or prev["appmsgid"] != str(appmsgid)
                or prev["mode"] != "mass" or prev["status"] != "unknown"
                or not float(prev["clicked_at"] or 0)):
            return 0
        if _mass_sent_on_day(c, int(account_id), float(due_at)):
            return 0
        batches = merge_batches_for_draft(int(account_id), str(appmsgid), conn=c)
        if len(batches) != 1:
            return 0
        batch = batches[0]
        # 结果未知的批次允许补发：`finish_schedule` 会把它的状态跟随成
        # `unknown`（见 `_follow_merge_batch`），这里同步放宽；补建成功后
        # 批次被重新指到新排程（`status` 不变，仍是 `unknown`）。
        if (batch["status"] not in ("scheduled", "unknown")
                or int(batch["schedule_id"] or 0) != int(prev["id"])
                or str(batch["source_task_ids"] or "") != str(prev["source_task_ids"] or "")
                or not batch["item_binding"]):
            return 0
        sid = _insert_schedule(
            c, account_id=int(account_id), appmsgid=str(appmsgid), due_at=float(due_at),
            task_id=int(prev["task_id"] or 0), article_id=int(prev["article_id"] or 0),
            html_path=str(prev["html_path"] or ""), title=str(prev["title"] or ""),
            mode="mass", confirm_mass=bool(prev["confirm_mass"]),
            notify=bool(prev["notify"]), source_task_ids=str(prev["source_task_ids"] or ""),
            created_by="merge_scheduler", allow_second_mass=True,
        )
        now = time.time()
        c.execute(
            "UPDATE merge_batches SET schedule_id=?, updated_at=? "
            "WHERE id=? AND schedule_id=? AND status IN ('scheduled','unknown')",
            (int(sid), now, int(batch["id"]), int(prev["id"])),
        )
        return int(sid)


def create_bound_merge_schedule(*, account_id: int, merge_date: str, appmsgid: str,
                                due_at: float, title: str, notify: bool,
                                sources: Sequence[DraftSource], item_binding: str,
                                mode: str = "publish",
                                confirm_mass: bool = False) -> int:
    """同一写事务内确认原稿来源未变，再一起登记绑定与排程。

    来源已变化时抛 `DraftSourceChanged`；其余唯一约束冲突回滚并返回 0。
    """
    tasks = [src.task_id for src in sources]
    drafts = [src.appmsgid for src in sources]
    if (not item_binding or not tasks or not appmsgid or appmsgid in drafts
            or len(set(tasks)) != len(tasks) or len(set(drafts)) != len(drafts)):
        return 0
    task_ids = ",".join(map(str, tasks))
    try:
        with session() as c:
            c.execute("BEGIN IMMEDIATE")
            if not _draft_sources_match(c, account_id, sources):
                raise DraftSourceChanged("合并回读后原稿的归属或白名单已变化")
            sid = _insert_schedule(
                c, account_id=account_id, appmsgid=appmsgid, due_at=due_at,
                task_id=tasks[0], title=title, mode=mode,
                confirm_mass=bool(confirm_mass), notify=notify,
                source_task_ids=task_ids, created_by="merge_scheduler")
            if merge_batches_for_draft(account_id, appmsgid, conn=c):
                raise sqlite3.IntegrityError("草稿已绑定其他批次")
            now = time.time()
            c.execute(
                "INSERT INTO merge_batches "
                "(account_id, merge_date, item_count, source_task_ids, source_appmsgids, "
                " merged_appmsgid, item_binding, schedule_id, status, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,'scheduled',?,?)",
                (account_id, merge_date, len(tasks), task_ids, ",".join(drafts),
                 appmsgid, item_binding, sid, now, now),
            )
            return sid
    except sqlite3.IntegrityError:
        return 0


def merge_cleanup_ready(account_id: int, appmsgid: str, schedule_id: int, *,
                        sources: Sequence[DraftSource], item_binding: str) -> str:
    """清理原稿前复核整批。返回 `pending`（排程还没被领取）、`posted`（已点击/
    已发出/在途）或 `""`（不可清理，调用方必须整批中止）。

    2026-12-02 实测（手动补跑 7/13/16 号）：`send_due_of_today()` 在发表时间已过
    时只顺延 5 分钟，清理原稿要逐篇回读（每篇几十秒），群发线程常常在清理过程中
    就领取了排程。旧条件要求 `status='pending'` 且 `clicked_at=0`，于是排程一被
    领取就中止清理、把「排程已变化」写进告警 —— 但内容已经真发出去了，逐篇绑定
    也完全一致，原稿留在草稿箱只是垃圾。改为：排程**尚未被领取**时按原来的方式
    复核并在绑定失效时取消；排程**已点击或已发出**时只删原稿，不再取消、不改
    排程状态。绑定对不上时照旧整批中止（没有任何删除）。

    2026-12-02 起 `finish_schedule` 会把批次跟随成 sent/failed/unknown（见
    `_follow_merge_batch`）。已发出的批次不再要求 `status='scheduled'`，改认
    sent；其余条件（批次条目绑定、篇数、来源任务与草稿、号内归属）照旧复核。
    """
    if not sources or not item_binding:
        return ""
    with session() as c:
        c.execute("BEGIN IMMEDIATE")
        schedule = get_schedule(schedule_id, conn=c)
        if schedule is None or schedule["account_id"] != account_id \
                or schedule["appmsgid"] != appmsgid or schedule["created_by"] != "merge_scheduler":
            return ""
        posted = (float(schedule["clicked_at"] or 0) > 0
                  or str(schedule["status"]) in {"sent", "unknown", "running"})
        if not posted and str(schedule["status"]) != "pending":
            return ""
        batches = merge_batches_for_draft(account_id, appmsgid, conn=c)
        tasks = ",".join(str(src.task_id) for src in sources)
        drafts = ",".join(src.appmsgid for src in sources)
        ok_statuses = ("scheduled", "sent") if posted else ("scheduled",)
        if (len(batches) == 1 and batches[0]["schedule_id"] == schedule_id
                and batches[0]["status"] in ok_statuses and batches[0]["item_binding"] == item_binding
                and batches[0]["item_count"] == len(sources) and schedule["task_id"] == sources[0].task_id
                and batches[0]["source_appmsgids"] == drafts
                and batches[0]["source_task_ids"] == schedule["source_task_ids"] == tasks
                and _draft_sources_match(c, account_id, sources)):
            return "posted" if posted else "pending"
        if posted:
            # 已经发出去了：删原稿只是清理，不能因此把已发出的任务改判失败。
            # 批次可能已被 `finish_schedule` 跟随成 unknown：结果未定时连说明
            # 都不写，留在 scheduled/sent 的才附上清理中止原因。
            now = time.time()
            c.execute("UPDATE merge_batches SET error=?, updated_at=? "
                      "WHERE account_id=? AND merged_appmsgid=? AND schedule_id=? "
                      "AND status IN ('scheduled','sent')",
                      ("合并稿已发出，但原稿归属已变化，停止清理", now,
                       account_id, appmsgid, schedule_id))
            return ""
        reason = "合并原稿归属或排程绑定已变化，停止清理及自动发表"
        now = time.time()
        c.execute("UPDATE publish_schedules SET status='canceled', last_error=?, updated_at=? WHERE id=?",
                  (reason, now, schedule_id))
        c.execute("UPDATE merge_batches SET status='failed', error=?, updated_at=? "
                  "WHERE account_id=? AND merged_appmsgid=? AND schedule_id=? AND status='scheduled'",
                  (reason, now, account_id, appmsgid, schedule_id))
        return ""


def list_merge_batches(*, date: str = "", status: str = "",
                       limit: int = 50) -> list[sqlite3.Row]:
    """列出合并批次。date 传本地 `YYYY-MM-DD`，status 可传逗号分隔多值。"""
    sql = "SELECT * FROM merge_batches WHERE 1=1"
    args: list = []
    if date:
        sql += " AND merge_date=?"
        args.append(str(date))
    if status:
        parts = [s.strip() for s in status.split(",") if s.strip()]
        if parts:
            sql += f" AND status IN ({','.join('?' * len(parts))})"
            args.extend(parts)
    sql += " ORDER BY merge_date DESC, id DESC LIMIT ?"
    args.append(max(1, int(limit)))
    with closing(connect()) as c:
        return c.execute(sql, args).fetchall()


def mark_merge_batch(batch_id: int, *, status: str | None = None,
                     schedule_id: int | None = None,
                     error: str | None = None) -> None:
    """更新合并批次（只改传进来的项）。"""
    sets: list[str] = []
    args: list = []
    if status is not None:
        sets.append("status=?")
        args.append(status)
    if schedule_id is not None:
        sets.append("schedule_id=?")
        args.append(int(schedule_id))
    if error is not None:
        sets.append("error=?")
        args.append(error[:1000])
    if not sets:
        return
    sets.append("updated_at=?")
    args.append(time.time())
    args.append(int(batch_id))
    with session() as c:
        c.execute(f"UPDATE merge_batches SET {', '.join(sets)} WHERE id=?", args)


def drafted_for_merge(*, window_days: int = 3) -> list[sqlite3.Row]:
    """可参与多图文合并的成稿行（已进草稿箱、非重复稿、非养号稿、窗口期内）。

    不做"是否已合并"过滤 —— 那要解析 `merge_batches.source_task_ids`，
    由 `merged_task_ids()` 单独提供，调用方用集合差集排除，避免 SQL 里拼字符串。
    按稿件分数降序：第 0 篇是多图文的头条，应该是最好的那篇。

    ★ 养号稿**永不进合并**：它是"零链接、单独一篇、慢慢养"的内容，
    并进带链接的多图文里既违和，合并成功后还会把它的单稿草稿删掉。
    用户 2026-11-30 口径：「先发完带链接的，再发一篇养号稿」。
    """
    since = time.time() - max(1, int(window_days)) * 86400
    with closing(connect()) as c:
        return c.execute(
            "SELECT * FROM rewrite_tasks "
            "WHERE status='drafted' AND COALESCE(pushed_accounts,'') <> '' "
            "  AND COALESCE(dup,'') = '' AND COALESCE(kind,'resource') <> 'nurture' "
            "  AND COALESCE(updated_at,0) >= ? "
            "ORDER BY COALESCE(orig_score,0) DESC, COALESCE(flavor_score,0) DESC, "
            "         id ASC",
            (since,)).fetchall()


def merged_task_ids(days: int = 7) -> set[int]:
    """已被合并过的 rewrite_tasks.id 集合（最近 N 天批次），供选稿时排除。

    解析 source_task_ids 而不是建关联表：批次数很少（每天每号一条），
    多一张表只会多一处可能对不上的地方。
    """
    since = time.time() - max(1, int(days)) * 86400
    out: set[int] = set()
    with closing(connect()) as c:
        rows = c.execute(
            "SELECT source_task_ids FROM merge_batches "
            "WHERE COALESCE(created_at,0) >= ? AND status <> 'skipped'",
            (since,)).fetchall()
    for r in rows:
        for part in str(r["source_task_ids"] or "").split(","):
            part = part.strip()
            if part.isdigit():
                out.add(int(part))
    return out


def merge_stats(merge_date: str = "") -> dict:
    """合并概况：今日各状态计数 + 条数与多图文上限无关，只是展示用。"""
    day = merge_date or time.strftime("%Y-%m-%d")
    out = {"date": day, "accounts": 0, "merged": 0, "sent": 0, "failed": 0,
           "unknown": 0, "pending": 0, "scheduled": 0, "items": 0}
    with closing(connect()) as c:
        rows = c.execute(
            "SELECT status, COUNT(*) n, COALESCE(SUM(item_count),0) items "
            "FROM merge_batches WHERE merge_date=? GROUP BY status",
            (day,)).fetchall()
    for r in rows:
        st = str(r["status"] or "")
        n = int(r["n"] or 0)
        out["accounts"] += n
        out["items"] += int(r["items"] or 0)
        if st in out:
            out[st] = n
    return out



# ---------------------------------------------------------------- 每日出稿记录
# 只存"上次跑完的本地日"，用于进程重启后的当天幂等。
# ★ 不新建表、不动 user_version：这里只需要一个标量，放在库同目录的
#   JSON 状态文件里（与 mp_stats 的 `_read_state()` 同一做法）。
_GEN_STATE_FILE = "generation_state.json"


def _gen_state_path() -> Path:
    return Path(settings.db_path).parent / _GEN_STATE_FILE


def generation_last_day() -> str:
    """上次每日出稿跑完的本地日（`YYYY-MM-DD`）；空 = 从未跑过。"""
    try:
        data = json.loads(_gen_state_path().read_text(encoding="utf-8"))
        return str(data.get("last_day") or "")
    except Exception:  # noqa: BLE001 - 读不到按没跑过
        return ""


def set_generation_last_day(day: str) -> None:
    """记录每日出稿已跑完的本地日。写失败不影响出稿（只是重启后会再跑一次）。"""
    try:
        p = _gen_state_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"last_day": str(day)}, ensure_ascii=False),
                     encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
