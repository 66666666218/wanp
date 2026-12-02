# -*- coding: utf-8 -*-
"""★ 渐进式熔断器。

## 为什么不能一刀切
"失败就封 24 小时"看着安全,实际会**误杀正常号**:网络抖一下、目标位临时抽风,
都会把好号关禁闭。而一刀切切得越狠,运营越倾向于把阈值调松,最后等于没有熔断。

## 渐进规则
- 普通失败累计达 `circuit_fail_threshold`(默认 5 次)→ 熔断
- 24h 内**重复**熔断 → 逐级加重:30min → 2h → 6h
- 目标位维度独立熔断:某个吧连挂就先跳过它,不牵连账号

## ★ 验证码不归这里管(第 7 轮夜审清理,2026-10-17)
验证码的唯一处置路径是**账号状态机**:`AccountHub.from_error` 把
captcha/验证 类错误映射成 `need_verify`(12h 冷却,且 `report(ok=True)`
洗不掉,只能等人重新登录)—— 比任何电路熔断都严。
本模块原来还有一个 `record_captcha`(停 `captcha_cooldown_min` 30 分钟),
但**全库零调用**:那条"验证码熔断 30 分钟"的规则从未生效过,而模块
docstring 一直这么写着 —— 运营会以为验证码有 30 分钟轻档,实际是 12h
重档。"设计图上有、代码里没有"比没有更糟,已连配置一起删掉。
冒烟第 13 组锁着三平台 captcha → need_verify 的映射。

参考 TiebaMecha 的渐进式熔断 + 贴吧级熔断。
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta

from config.settings import Settings, get_settings


class Circuit:
    """★ 熔断账本。

    ⚠️ **必须用 `get_circuit()` 拿实例,不要 `Circuit()`**:
    直接 new 出来的实例,状态存在实例字典里,下次调用就已经丢了 ——
    "连续失败 5 次熔断 / 24h 内 30min→2h→6h 升级"会**完全不生效**,
    而且因为每次都是干净实例,测试里连调 5 次还能通过(典型的假绿)。

    `db` 可选:给了就在熔断时往 `account_events` 落一条,便于跨重启追溯。
    """

    def __init__(self, st: Settings | None = None, db: object | None = None) -> None:
        self.st = st or get_settings()
        self.db = db
        #: (scope, key) → {"fails": n, "level": n, "until": dt}
        self._state: dict[tuple[str, str], dict] = {}
        # ★ 2026-11-24 架构审查 P2：publish/collect/monitor 并发进 Gate.check
        #   时，`record_fail` 的「读 fails → +1 → 判阈值 → 写 until」是一串
        #   读改写，裸 dict 在线程切换下会丢计数或重复熔断。RLock 可重入，
        #   包住所有会改 _state 的公开方法；内部 _ensure/_set 也被覆盖。
        self._lock = threading.RLock()

    # ---------- 查询 ----------

    def is_open(self, scope: str, key: str) -> bool:
        """熔断中?"""
        with self._lock:
            s = self._state.get((scope, key))
            if not s:
                return False
            until = s.get("until")
            if until and datetime.now() >= until:
                return False        # 已到期,视为关闭(不清理,留着升级计数)
            return bool(until and until > datetime.now())

    def cooldown_left(self, scope: str, key: str) -> float:
        """还剩多少秒(没熔断返回 0)。"""
        with self._lock:
            s = self._state.get((scope, key))
            if not s or not s.get("until"):
                return 0.0
            return max(0.0, (s["until"] - datetime.now()).total_seconds())

    # ---------- 记账 ----------

    def record_fail(self, scope: str = "account", key: str = "") -> bool:
        """记一次普通失败。达到阈值则开启熔断。返回"是否刚熔断"。"""
        with self._lock:
            s = self._ensure(scope, key)
            s["fails"] = int(s.get("fails", 0)) + 1
            if s["fails"] < self.st.circuit_fail_threshold:
                return False
            # ★ 24h 内重复熔断才升级;超过 24h 没出事就从头算
            last = s.get("last_trip")
            fresh = bool(last and datetime.now() - last < timedelta(hours=24))
            level = int(s.get("level", 0)) + 1 if fresh else 1
            minutes = self._minutes_for(level)
            s["level"] = level
            s["fails"] = 0
            s["last_trip"] = datetime.now()
            self._set(scope, key, timedelta(minutes=minutes), bump=False)
            # 落库也放进临界区:保证事件顺序与内存账本一致(否则并发下
            # 事件表 level 可能倒序,_restore 的 max 兜底虽能容错但会乱序)
            self._persist(scope, key, level, minutes)
            return True

    def _persist(self, scope: str, key: str, level: int, minutes: int) -> None:
        """熔断落 `account_events`,便于跨重启追溯"这个号被熔断过几次"。"""
        if self.db is None or scope != "account":
            return
        try:
            from app.db.models import AccountEvent

            self.db.add(AccountEvent(account_id=int(key), kind="circuit",
                                     note=f"level={level} 熔断 {minutes}min"))
            self.db.commit()
        except Exception:  # noqa: BLE001 - 持久化失败不该拖垮熔断本身
            pass

    def record_success(self, scope: str = "account", key: str = "") -> None:
        """成功 → 清失败计数(但**不清** level,防抖一下就当没事)。"""
        with self._lock:
            s = self._ensure(scope, key)
            s["fails"] = 0

    def reset(self, scope: str = "account", key: str = "") -> None:
        with self._lock:
            self._state.pop((scope, key), None)

    # ---------- 内部 ----------

    def _ensure(self, scope: str, key: str) -> dict:
        return self._state.setdefault((scope, key),
                                      {"fails": 0, "level": 0, "until": None,
                                       "last_trip": None})

    def _set(self, scope: str, key: str, dur: timedelta, bump: bool = False) -> None:
        s = self._ensure(scope, key)
        s["until"] = datetime.now() + dur
        if bump:
            s["level"] = int(s.get("level", 0)) + 1

    def _minutes_for(self, level: int) -> int:
        esc = self.st.circuit_escalation
        if not esc:
            return 30
        idx = min(max(level - 1, 0), len(esc) - 1)
        return esc[idx]

    # ---------- 快照 ----------

    def bind_db(self, db: object) -> None:
        with self._lock:
            self.db = db
            self._restore()

    def _restore(self) -> None:
        """★ 2026-11-24 补(审计 #9):从近 24h `circuit` 事件重建升级计数。

        watchdog 和每日计划任务会重启进程,而 `_state` 只在内存 —— 重启后
        30min→2h→6h 的逐级加重全部清零,重启前后行为不一致且无日志。事件
        表里 note 形如 `level=2 熔断 120min`,`ts` 是熔断时刻,两者足够还原
        level / last_trip / 未到期的 until。只恢复 account 维度(其它 scope
        从来不落事件,无从恢复),且只在还没有内存账本时填,不覆盖现态。
        """
        if self.db is None:
            return
        try:
            from sqlalchemy import select

            from app.db.models import AccountEvent

            since = datetime.now() - timedelta(hours=24)
            rows = self.db.scalars(select(AccountEvent).where(
                AccountEvent.kind == "circuit",
                AccountEvent.ts >= since).order_by(AccountEvent.id)).all()
            for ev in rows:
                note = ev.note or ""
                if "level=" not in note or "熔断" not in note:
                    continue
                try:
                    level = int(note.split("level=", 1)[1].split()[0])
                    mins = int(note.split("熔断 ", 1)[1].split("min", 1)[0])
                except (IndexError, ValueError):
                    continue
                s = self._ensure("account", str(ev.account_id))
                s["level"] = max(int(s.get("level", 0)), level)
                s["last_trip"] = ev.ts
                until = (ev.ts + timedelta(minutes=mins)) if ev.ts else None
                if until and until > datetime.now():
                    s["until"] = until
        except Exception:  # noqa: BLE001 - 恢复失败不该拖垮熔断器
            pass

    def snapshot(self) -> list[dict]:
        with self._lock:
            out = []
            for (scope, key), s in self._state.items():
                out.append({"scope": scope, "key": key,
                            "fails": s.get("fails", 0), "level": s.get("level", 0),
                            "open": self.is_open(scope, key),
                            "left_sec": round(self.cooldown_left(scope, key))})
            return out


# ★ 进程级单例。所有调用方都必须走 `get_circuit()`,不要直接 `Circuit()`。
_DEFAULT: Circuit | None = None
#: ★ 单例创建的双检锁(P2):两个线程同时在第一次 get 时进来,裸判 None
#:   会各建一个实例 —— 一个记的熔断另一个看不到,风控直接漏。
_SINGLETON_LOCK = threading.Lock()


def get_circuit(st: Settings | None = None, db: object | None = None) -> Circuit:
    """拿熔断账本单例。首次调用时可绑定 db(用于熔断时落 `account_events`)。"""
    global _DEFAULT
    if _DEFAULT is None:
        with _SINGLETON_LOCK:
            if _DEFAULT is None:
                _DEFAULT = Circuit(st, db)
                if db is not None:
                    _DEFAULT._restore()  # 构造不自动重放,这里显式做一次
    if db is not None and _DEFAULT.db is None:
        _DEFAULT.bind_db(db)
    # ★ `reset_circuit()` 之后账本是空的,下次拿单例要从**传进来的这个 db**
    #   重放一次,否则测试/重启后又是"干净实例"的假绿(与模块头警告同源)。
    #   注意不能只用 `_DEFAULT.db`:reset 后它可能还绑着上一轮别的库。
    elif db is not None and not _DEFAULT._state:
        with _DEFAULT._lock:
            _DEFAULT.db = db
            _DEFAULT._restore()
    return _DEFAULT


def reset_circuit() -> None:
    """仅供测试:清空单例状态。"""
    if _DEFAULT is not None:
        with _DEFAULT._lock:
            _DEFAULT._state.clear()
