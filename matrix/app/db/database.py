# -*- coding: utf-8 -*-
"""数据库装配(SQLite 默认,可切 MySQL)。"""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import Base
from config.settings import get_settings

_engine: Engine | None = None
_Session: sessionmaker[Session] | None = None


def _ensure_parent(url: str) -> None:
    if url.startswith("sqlite"):
        p = Path(url.split("///")[-1])
        p.parent.mkdir(parents=True, exist_ok=True)


def get_engine() -> Engine:
    global _engine
    if _engine is None:
        url = get_settings().database_url
        _ensure_parent(url)
        _engine = create_engine(url, future=True,
                                connect_args={"check_same_thread": False}
                                if url.startswith("sqlite") else {})

        if url.startswith("sqlite"):
            # ★ WAL + busy_timeout:`--all` 模式下调度器线程池(10 workers)
            #   和 Web 同进程并发写 SQLite。默认 journal 模式下两个写事务
            #   相撞就是 `database is locked` 直接崩 —— 而且只在并发瞬间偶发,
            #   冒烟测试(单线程)永远测不出来。WAL 让读写不互斥,
            #   busy_timeout 让偶发写冲突等而不是崩。
            @event.listens_for(_engine, "connect")
            def _wal_on(dbapi_conn: Any, _rec: Any) -> None:
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA journal_mode=WAL")
                # ★ 5s → 15s(2026-10-19):浏览器动作会把写事务占住十几秒
                #   (打开页面/滚动/回读都在同一个 session 里),5s 不够等,
                #   实测 00:31 转存作业因此 `database is locked`。
                #   代价只是"多等一会儿",比作业被记成失败便宜得多。
                cur.execute("PRAGMA busy_timeout=15000")
                cur.execute("PRAGMA synchronous=NORMAL")
                cur.close()

            # SQLite 默认不开外键;开了才好在测试里验证级联
            @event.listens_for(_engine, "connect")
            def _fk_on(dbapi_conn: Any, _rec: Any) -> None:
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA foreign_keys=ON")
                cur.close()

    return _engine


def get_session_factory() -> sessionmaker[Session]:
    global _Session
    if _Session is None:
        eng = get_engine()
        # ★ 补列必须挂在这里,不能只挂 `init_db()`:CLI 工具(login_capture
        #   / doctor / pan_check)是**直接开 session** 的,它们从不调 init_db。
        #   于是"模型加了字段 → 老库缺列"的坑只在用工具的那一刻炸,
        #   而且是 `no such column` 这种看不出根因的报错(2026-10-18 实测:
        #   加了 Account.platform_uid 后,--verify 当场崩)。
        #   create_all 保证新库有表,_ensure_columns 保证老库有列,两者都要。
        Base.metadata.create_all(eng)
        from vendor._compat import get_logger

        if added := _ensure_columns(eng):
            get_logger("db").info("已补列: %s", ", ".join(added))
        if moved := _migrate_proxy_binding(eng):
            get_logger("db").info("已迁移代理绑定到号侧: %s", ", ".join(moved))
        if dropped := _drop_stale_columns(eng):
            get_logger("db").info("已删滞留列: %s", ", ".join(dropped))
        if fixed := _migrate_row_values(eng):
            get_logger("db").info("已修正存量数据: %s", ", ".join(fixed))
        _Session = sessionmaker(bind=eng, expire_on_commit=False, future=True)
    return _Session


def session() -> Iterator[Session]:
    """FastAPI 依赖 / with 语句两用。"""
    s = get_session_factory()()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def _ensure_columns(engine: Engine) -> list[str]:
    """★ 轻量迁移:`create_all` **不会**给已存在的表补列。

    没有它,老库文件在加了 `Identity.ua_mobile` 这类字段后会直接
    `no such column` 崩在运行时 —— 而这类崩溃只在"用了新字段的那条分支"才炸,
    排查成本高。SQLite 只支持 ADD COLUMN,所以这里只补列,不改类型。
    """
    url = str(engine.url)
    if not url.startswith("sqlite"):
        return []
    added: list[str] = []
    with engine.connect() as conn:
        for table in Base.metadata.sorted_tables:
            try:
                have = {r[1] for r in conn.exec_driver_sql(
                    f"PRAGMA table_info({table.name})").fetchall()}
            except Exception:  # noqa: BLE001
                continue                       # 表不存在 → create_all 会建
            for col in table.columns:
                if col.name in have:
                    continue
                ddl = col.type.compile(engine.dialect)
                default = ""
                arg = getattr(col.default, "arg", None)
                if isinstance(arg, str):
                    default = f" DEFAULT '{arg}'"
                elif isinstance(arg, bool):
                    default = f" DEFAULT {int(arg)}"       # SQLite 没有布尔字面量
                elif isinstance(arg, (int, float)):
                    default = f" DEFAULT {arg}"
                conn.exec_driver_sql(
                    f"ALTER TABLE {table.name} ADD COLUMN {col.name} {ddl}{default}")
                added.append(f"{table.name}.{col.name}")
        conn.commit()
    return added


def _migrate_proxy_binding(engine: Engine) -> list[str]:
    """★ 2026-10-25 绑定模型搬迁:`Proxy.bound_account_id`/`warmup_until` → 号侧。

    口径改为"**一 IP 每平台一号**":绑定与预热挂在账号上
    (`Account.proxy_id` / `Account.warmup_until`),同一条 IP 可被不同平台
    各绑一个号,同平台内仍一号一 IP。

    必须赶在 `_drop_stale_columns` 把老列删掉**之前**跑 —— 否则存量绑定
    直接丢失,已绑的号全部静默变裸号。幂等:老列不在(新库/已迁过)直接返回。
    """
    if not str(engine.url).startswith("sqlite"):
        return []
    moved: list[str] = []
    with engine.connect() as conn:
        try:
            pcols = {r[1] for r in conn.exec_driver_sql(
                "PRAGMA table_info(proxies)").fetchall()}
            acols = {r[1] for r in conn.exec_driver_sql(
                "PRAGMA table_info(accounts)").fetchall()}
        except Exception:  # noqa: BLE001 - 表不存在 → create_all 会建
            return []
        if "bound_account_id" in pcols and "proxy_id" in acols:
            rows = conn.exec_driver_sql(
                "SELECT id, bound_account_id, warmup_until FROM proxies "
                "WHERE bound_account_id IS NOT NULL").fetchall()
            for pid, aid, warm in rows:
                conn.exec_driver_sql(
                    "UPDATE accounts SET proxy_id=?, warmup_until=? "
                    "WHERE id=?", (pid, warm, aid))
                conn.exec_driver_sql(
                    "UPDATE proxies SET bound_account_id=NULL WHERE id=?",
                    (pid,))
                moved.append(f"proxy#{pid}→account#{aid}")
        conn.commit()
    return moved


def _drop_stale_columns(engine: Engine) -> list[str]:
    """★ 模型里**已经删除**的列,要从老库里真删掉。

    滞留列最阴的一种:`NOT NULL` 且无默认(旧版 `source_posts.used` 就是)。
    它平时完全隐形 —— ORM 不读不写,`SELECT *` 也照常跑。直到某天 INSERT
    不带它 → `NOT NULL constraint failed`,而**只有第一次真采集这种路径**
    才会撞上(2026-10-18 知乎真号采集实测:采集从装上就没真跑过知乎,
    一跑就崩在这儿)。

    SQLite 3.35+ 支持 DROP COLUMN;被索引/约束引用时会失败,
    那种情况记日志跳过,不硬来。
    """
    if not str(engine.url).startswith("sqlite"):
        return []
    dropped: list[str] = []
    with engine.connect() as conn:
        for table in Base.metadata.sorted_tables:
            try:
                have = [r[1] for r in conn.exec_driver_sql(
                    f"PRAGMA table_info({table.name})").fetchall()]
            except Exception:  # noqa: BLE001
                continue                       # 表不存在
            if not have:
                continue
            keep = {c.name for c in table.columns}
            for col in have:
                if col in keep:
                    continue
                try:
                    conn.exec_driver_sql(
                        f"ALTER TABLE {table.name} DROP COLUMN {col}")
                    dropped.append(f"{table.name}.{col}")
                except Exception:  # noqa: BLE001 - 被索引引用等,跳过不硬来
                    continue
        conn.commit()
    return dropped


def _migrate_row_values(engine: Engine) -> list[str]:
    """★ 存量**数据**的形状修正(与"改表结构"相对)。

    为什么必须有这一步:改了 URL 生成规则,库里**旧行还是旧形状**,而
    `origin_url` 是 `source_posts` 的**去重键** —— 不迁旧行,下次采集同一篇
    文章时会以新 URL 再插一条(同一内容存两份),而旧行永远拿不到指标。

    2026-10-18 真号采集实测:知乎 14 条存量全是 `api.zhihu.com/...` 端点形状,
    而新规则产出网页 URL。规则在 `app/urls.py`(`zhihu_web_url`),采集侧和
    这里**共用同一份**,这里只负责把规则套到存量行上。

    ★ 2026-10-22:这条规则以前住在 `app/adapters/zhihu.py`,于是最底层的 db
      要去 import 最上层的 adapters,还得靠函数内延迟导入绕开模块级循环 ——
      已下沉到 `app/urls.py`(叶子模块,谁都能用),依赖方向归位。
    """
    from app.urls import zhihu_web_url

    done: list[str] = []
    with engine.connect() as conn:
        for table, col in (("source_posts", "origin_url"),
                           ("published_posts", "url")):
            try:
                rows = conn.exec_driver_sql(
                    f"SELECT id, {col} FROM {table} WHERE {col} LIKE '%api.zhihu.com%'"
                ).fetchall()
            except Exception:  # noqa: BLE001 - 表/列不存在就跳过
                continue
            for rid, old in rows:
                new = zhihu_web_url(str(old or ""))
                if not new or new == old:
                    continue
                try:
                    conn.exec_driver_sql(
                        f"UPDATE {table} SET {col}=? WHERE id=?", (new, rid))
                    done.append(f"{table}.{col}#{rid}")
                except Exception:  # noqa: BLE001 - 撞唯一键(新旧两条都在)→ 删旧行
                    try:
                        conn.exec_driver_sql(
                            f"DELETE FROM {table} WHERE id=?", (rid,))
                        done.append(f"{table}.{col}#{rid}(去重删旧行)")
                    except Exception:  # noqa: BLE001
                        continue
        # 回填 title:存量行落库时 `_row_title` 还没接上,标题栏是空的。
        # 规则与 `harvester._row_title` 同源(snippet 前 64 字),这里写成 SQL
        # 是因为迁移是"某个时点的快照",不再引业务层的函数(避免 db ← services
        # 的循环导入)。规则若变,改 harvester,这里不必跟着动 —— 它只跑一次。
        try:
            cur = conn.exec_driver_sql(
                "UPDATE source_posts SET title = substr(snippet, 1, 64) "
                "WHERE (title IS NULL OR title = '') AND snippet <> ''")
            if cur.rowcount:
                done.append(f"source_posts.title 回填 {cur.rowcount} 行")
        except Exception:  # noqa: BLE001
            pass
        # ★ 内容形态回填(2026-11-27):老库没有 `kind` 列,加列默认值是
        #   `post`,知乎那 18 条历史帖会被全标成"主题帖"。按 target 的
        #   question 形态把回答/文章分开 —— 只跑一次(条件排除已正确的行),
        #   别每次启动都刷一遍 rowcount 制造日志噪音。
        try:
            cur = conn.exec_driver_sql(
                "UPDATE published_posts SET kind = CASE "
                "WHEN target_id IN (SELECT id FROM targets WHERE kind='question') "
                "THEN 'answer' ELSE 'article' END "
                "WHERE platform='zhihu' AND (kind IS NULL OR kind='' OR kind='post')")
            if cur.rowcount:
                done.append(f"published_posts.kind 回填 {cur.rowcount} 行")
        except Exception:  # noqa: BLE001
            pass
        conn.commit()
    return done


def init_db() -> Path:
    """建表 + 补列 + 删滞留列。返回 db 文件路径(SQLite)或库名。"""
    eng = get_engine()
    Base.metadata.create_all(eng)
    from vendor._compat import get_logger

    if added := _ensure_columns(eng):
        get_logger("db").info("已补列: %s", ", ".join(added))
    if moved := _migrate_proxy_binding(eng):
        get_logger("db").info("已迁移代理绑定到号侧: %s", ", ".join(moved))
    if dropped := _drop_stale_columns(eng):
        get_logger("db").info("已删滞留列: %s", ", ".join(dropped))
    if fixed := _migrate_row_values(eng):
        get_logger("db").info("已修正存量数据: %s", ", ".join(fixed))
    st = get_settings()
    return st.db_path


# ★ `reset_db()` 2026-10-22 删了:全库零引用(冒烟用自己的 data/smoke.db,
#   CLI 工具从不调它),而它是一颗"删表重建"的地雷 —— 谁在交互式会话里
#   顺手调一次就全没了。真要重建,两行 `Base.metadata.drop_all/create_all`
#   当场写即可,不值得为它留一个零引用的公共入口。
