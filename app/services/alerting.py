# -*- coding: utf-8 -*-
"""★ 告警服务(L2)—— 把"出事了"变成"有人知道,且知道恢复了"。

## 为什么不用裸 logger.warning
1. **没人看**:守护进程跑一天,日志滚过去就等于没发生;
2. **没有去重**:同一问题每轮作业刷一遍,真正的第一条被埋掉;
3. **没有恢复确认**:报了坏不报好,运营永远不知道问题什么时候好了 ——
   调度器纪律原话:"失败告警必须带恢复确认(✅),不能只报坏不报好"。

## 三条腿
- **落库**:`alerts` 表,`(kind, key)` 去重,恢复记 `resolved_at`;
- **日志**:永远写(级别按 level);
- **webhook**:`alert_webhook_url` 非空时 POST 一段 JSON —— 一个通用口子,
  Server酱/钉钉/飞书/自有网关都吃得下。默认空 = 只落日志,不假装接了通知。

## 用法
```python
raise_alert(db, "job_stalled", "collect", "采集作业 25 分钟没心跳")
resolve_alert(db, "job_stalled", "collect")     # 恢复了
```
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Alert
from config.settings import Settings, get_settings
from vendor._compat import get_logger

logger = get_logger(__name__)

#: level → 日志级别名
_LEVELS = {"info": "info", "warning": "warning", "critical": "error"}
#: 严重程度排序 —— 升级判定用。数字越大越严重。
_LEVEL_RANK = {"info": 0, "warning": 1, "critical": 2}


def raise_alert(db: Session, kind: str, key: str, message: str,
                level: str = "warning", st: Settings | None = None,
                stateful: bool = False) -> Alert:
    """报一次警。同一 `(kind, key)` 只维护一条活跃告警,**不新开一条**。

    ★ 2026-11-24 补(审计 #2):原来重复出现时只累加 count,**不更新 level、
    不重发 webhook**。`supply.py` 用同一 key 按饥饿程度传不同 level ——
    库存从 tight 恶化到 starved 时 critical 被静默吞掉,运营永远收不到
    "断供在即"的升级通知(当时三个平台各 25 次 `supply_low` 就是这个症状)。
    现在:新 level 更严重 → 升级 + 重发 webhook;同级/更轻 → 只累加不刷屏。

    ★ `stateful=True`（2026-11-24,供给水位这类**持续状态**专用）：
    同一件事每轮巡检都会再报一次,它不是"又坏了一次"。同级/更轻时只刷新
    `last_at`/文案,**不累加 count、不刷日志**;升级仍照常重发。否则
    `supply_low` 会累计到 25 次,真的故障反而淹没在计数里(§5.3)。
    事件型告警(发帖失败/掉登录)保持默认累加语义不变 —— 次数本身就是信息。

    返回那条(活跃的)告警 —— 调用方一般不关心,测试和看板关心。
    """
    st = st or get_settings()
    now = datetime.now()
    new_level = level if level in _LEVELS else "warning"
    row = db.scalars(select(Alert).where(
        Alert.kind == kind, Alert.key == key,
        Alert.resolved_at.is_(None))).first()
    if row is not None:
        old_level = row.level
        upgraded = _LEVEL_RANK[new_level] > _LEVEL_RANK.get(old_level, 0)
        if stateful and not upgraded:
            # 持续状态没恶化：只刷新"最后一次确认"和文案，不记一次新故障
            row.last_at = now
            row.message = message[:500]
            db.add(row)
            db.commit()
            return row
        row.count = int(row.count or 1) + 1
        row.last_at = now
        row.message = message[:500]
        if upgraded:
            row.level = new_level
        db.add(row)
        db.commit()
        if upgraded:
            # 升级必须让"人"看见,不能只改数据库里的一个字段
            getattr(logger, _LEVELS[new_level])(
                "告警升级[%s/%s] %s → %s: %s", kind, key, old_level,
                new_level, message[:200])
            _webhook(st, kind, key, message, new_level)
        return row

    row = Alert(kind=kind, key=key, message=message[:500],
                level=level if level in _LEVELS else "warning",
                count=1, created_at=now, last_at=now)
    db.add(row)
    db.commit()
    getattr(logger, _LEVELS.get(level, "warning"))(
        "告警[%s/%s] %s", kind, key, message[:200])
    _webhook(st, kind, key, message, level)
    return row


def resolve_alert(db: Session, kind: str, key: str) -> bool:
    """★ 恢复确认。返回"之前确实是告警状态吗" —— False = 本来就没报。

    ★ 2026-11-24 P3:以前 `.first()` 只摘一条,若同一 (kind,key) 因并发
      INSERT 留下多条活跃行,恢复后仍有残留 → 活跃表摘不净、反复报。
      改成**批量摘全部**活跃同键行,webhook 只发一次(用最早那条做代表)。
    """
    rows = list(db.scalars(select(Alert).where(
        Alert.kind == kind, Alert.key == key,
        Alert.resolved_at.is_(None)).order_by(Alert.id)).all())
    if not rows:
        return False
    now = datetime.now()
    for row in rows:
        row.resolved_at = now
        db.add(row)
    db.commit()
    first = rows[0]
    logger.info("告警恢复[%s/%s] 持续 %s,共出现 %d 次(清理 %d 条重复)",
                kind, key, _dur(first), sum(int(r.count or 1) for r in rows),
                len(rows))
    _webhook_resolve(db, kind, key, first)
    return True


def active_alerts(db: Session) -> list[Alert]:
    """当前仍未恢复的告警(看板/体检用)。"""
    return list(db.scalars(select(Alert).where(
        Alert.resolved_at.is_(None)).order_by(Alert.last_at.desc())).all())


def recent_alerts(db: Session, hours: int = 24, limit: int = 50) -> list[Alert]:
    """最近 `hours` 小时的告警(含已恢复的)。"""
    since = datetime.now() - timedelta(hours=hours)
    return list(db.scalars(select(Alert).where(
        Alert.created_at >= since).order_by(
        Alert.created_at.desc()).limit(limit)).all())


# ---------------- 内部 ----------------

def _dur(row: Alert) -> str:
    if not row.resolved_at:
        return "未知"
    sec = (row.resolved_at - row.created_at).total_seconds()
    return f"{sec / 60:.0f} 分钟"


def _webhook(st: Settings, kind: str, key: str, message: str, level: str) -> None:
    """发webhook。★ 失败只记日志,**绝不影响主流程** —— 告警通道自己挂了
    不能把业务拖崩;而且这里再递归告警就是死循环。"""
    if not st.alert_webhook_url:
        return
    try:
        import requests

        requests.post(st.alert_webhook_url, json={
            "level": level, "kind": kind, "key": key,
            "message": message[:500],
            "time": datetime.now().isoformat(timespec="seconds"),
        }, timeout=8)
    except Exception as exc:  # noqa: BLE001
        logger.warning("告警 webhook 发送失败(不影响主流程):%s", exc)


def _webhook_resolve(db: Session, kind: str, key: str, row: Alert) -> None:
    """恢复也走同一个 webhook —— "只报坏不报好"等于让运营养成
    "看到告警也无所谓"的习惯,那比没有告警更糟。"""
    st = get_settings()
    if not st.alert_webhook_url:
        return
    try:
        import requests

        requests.post(st.alert_webhook_url, json={
            "level": "info", "kind": f"{kind}_resolved", "key": key,
            "message": f"已恢复:持续 {_dur(row)},共 {row.count} 次",
            "time": datetime.now().isoformat(timespec="seconds"),
        }, timeout=8)
    except Exception as exc:  # noqa: BLE001
        logger.warning("恢复 webhook 发送失败:%s", exc)
