# -*- coding: utf-8 -*-
"""★ 内部速率墙(L2)—— 把 `rpm_limit`(每分钟操作数)真正落地。

## 为什么平台节奏之外还要一层
第 7 节那些参数管的是"**平台看得见的节奏**":发帖间隔、签到间隔、代理预热。
但我们的调度器会在同一分钟里塞进多个作业(采集 + 转存 + 巡检 + 顶帖),
每个作业单独看都合规,**合起来就是一次密集轰炸**。
平台看到的不是"一个发帖器",是"一个每分钟几十次请求的东西"。

## 用法
```python
from app.infra.ratelimit import throttle
ok, why = throttle("platform", st.rpm_limit)     # 阻塞等到有空位
if not ok:
    ...                                          # 等太久,这轮放弃
```

★ 进程级单例,和熔断器同理:自己 new 一个就统计不到别人的量。
"""
from __future__ import annotations

import threading
import time

from config.settings import Settings, get_settings
from vendor._compat import get_logger

logger = get_logger(__name__)

#: {scope: [时间戳, ...]} —— 滑动窗口,只留最近 60 秒
_OPS: dict[str, list[float]] = {}
_LOCK = threading.Lock()
_WINDOW = 60.0


def _prune(scope: str, now: float) -> list[float]:
    """清掉窗口外的时间戳(顺带回收内存)。"""
    hits = [t for t in _OPS.get(scope, []) if now - t < _WINDOW]
    if hits:
        _OPS[scope] = hits
    else:
        _OPS.pop(scope, None)
    return hits


def current_rpm(scope: str) -> int:
    """当前窗口内的操作数(给体检/看板用)。"""
    with _LOCK:
        return len(_prune(scope, time.time()))


def throttle(scope: str, rpm: int | None = None, timeout: float = 120.0,
             st: Settings | None = None) -> tuple[bool, str]:
    """取一个操作额度。满了就**阻塞等待**到有空位(最多 `timeout` 秒)。

    返回 `(拿到没, 说明)`。

    ★ 为什么是等待而不是拒绝:发帖这种"必须做"的动作,拒绝了只会让任务
      反复重排、把队列堵死;等几秒就有一个空位,节奏反而更稳。
      超时仍拿不到才放弃 —— 那是"这一分钟太忙",不是"号出问题"。
    """
    st = st or get_settings()
    rpm = int(rpm if rpm is not None else st.rpm_limit)
    if rpm <= 0:                       # 0 = 不限制
        return True, ""
    deadline = time.time() + max(0.0, timeout)
    waited = 0.0
    while True:
        with _LOCK:
            hits = _prune(scope, time.time())
            if len(hits) < rpm:
                hits.append(time.time())
                _OPS[scope] = hits
                if waited > 0.5:
                    logger.debug("速率墙 %s:等待 %.1fs 后放行(rpm=%d)",
                                 scope, waited, rpm)
                return True, ""
            need = (hits[0] + _WINDOW) - time.time()
        left = deadline - time.time()
        if left <= 0:
            return False, f"速率墙 {scope} 已满({rpm}/min),等待 {timeout:.0f}s 未拿到额度"
        time.sleep(min(max(need, 0.05), left))
        waited += max(need, 0.05)


def reset(scope: str = "") -> None:
    """仅供测试:清空计数。"""
    with _LOCK:
        if scope:
            _OPS.pop(scope, None)
        else:
            _OPS.clear()
