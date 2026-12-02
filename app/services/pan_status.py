# -*- coding: utf-8 -*-
"""盘链状态的**唯一口径**（2026-10-22 架构审查 P0-1）。

## 为什么要有这个模块

审查前,"什么算一条能用的盘链"在库里有 **3 份**写法:

- `app/services/pan_bridge.py` — `USABLE_STATUSES = ("done", "reused")`
- `app/api/system.py`          — `PanLink.status.in_(("done", "reused"))`
- `app/services/pan_health.py` — `by_status.get("done") + by_status.get("reused")`

"待转存"同样有两份(`pan_bridge` 的捞取条件 / `pan_health` 的手工相加)。
后果很具体:哪天新增一个状态(比如 `space_short` 清完空间也算可用),
改一处漏两处 ⇒ **控制台显示"750 条可用"、网盘自检却报警"一条都没转成"**,
两边互相打脸,而查错的人会以为是接口坏了。

★ 纪律:状态口径**只在这里定义一次**,别处一律 import,不许再写字面量。
"""
from __future__ import annotations

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.db.models import PanLink

#: 能拿出去发的盘链状态。
#: ★ `reused`(复用我自己建过的链)同样是可用链 —— 只认 done 会把复用成果
#:   判成"未转存",发帖门禁直接拦死。
USABLE_STATUSES = ("done", "reused")

#: 还要再试的状态:没跑过 / 失败可重试 / 单包比剩余空间大(清完空间还能搬)。
TODO_STATUSES = ("pending", "failed", "space_short")


def is_usable(pan: PanLink | None) -> bool:
    """这条盘链现在能不能拿出去发:状态可用 **且** 真有我们自己的地址 **且** 没被判死。

    ★ 2026-11-24 补 `alive`:`status="done"` 只说"当年转存成功过",
      不保证链**今天还能打开**。实证 —— 夸克 #7 被封后,194 条
      `status=done` 的链读者点开全是「分享者用户封禁链接查看受限」,
      而 `is_usable` 全判可用 ⇒ 发布闸形同不存在,死链能直接发出去。
      现在 `alive=0` 直接判不可用。
    ★ `alive is None`(从没探过)必须**放行** —— 第 ㉗ 条:不知道 ≠ 坏。
      写成 `pan.alive != 0` 在 Python 层对 None 是 True(SQL 里会是 NULL,
      这是这里能在 ORM 层判、不能塞进 where 的原因)。
    """
    return (bool(pan) and pan.status in USABLE_STATUSES and bool(pan.our_url)
            and pan.alive != 0)


# ★ `is_todo()` 2026-10-22 删了:零引用,且与 `TODO_STATUSES` 重复表达同一件事
#   (`pan_bridge` 直接用 `PanLink.status.in_(TODO_STATUSES)`)。留着就是
#   "同一个判据两处写"的种子 —— 判据只留常量这一份。


def status_counts(db: Session) -> dict[str, int]:
    """各状态的条数(自检/看板/体检共用同一份分母口径)。"""
    return {s: int(c or 0) for s, c in db.execute(
        select(PanLink.status, func.count()).group_by(PanLink.status)).all()}


def count_usable(db: Session) -> int:
    """可用链条数(= done + reused,**且没被判死**;口径见本模块顶部)。

    ★ SQL 里 `alive != 0` 会把 `alive IS NULL` 一起排除掉(NULL 比较是 NULL),
      而"没探过"必须算可用 —— 所以显式写成 `alive IS NULL OR alive != 0`,
      与 `is_usable()` 的 Python 判据等价。两处口径必须同时改,不然面板
      说"可用 N 条"、发布闸说"没链",又是自己打自己。
    """
    return int(db.scalar(select(func.count()).select_from(PanLink).where(
        PanLink.status.in_(USABLE_STATUSES),
        or_(PanLink.alive.is_(None), PanLink.alive != 0))) or 0)


def count_todo(db: Session) -> int:
    """还待转存的条数(= pending + failed + space_short)。"""
    return int(db.scalar(select(func.count()).select_from(PanLink).where(
        PanLink.status.in_(TODO_STATUSES))) or 0)


def count_total(db: Session) -> int:
    return int(db.scalar(select(func.count()).select_from(PanLink)) or 0)
