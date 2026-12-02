# -*- coding: utf-8 -*-
"""知乎读接口的**账号级节流**（进程内，跨帖共享）。

## 为什么需要它（2026-11-25 现场）

`survival.sweep` 每 20 分钟一轮，#5 名下有 20 条帖，每条帖打 2 个读接口
（`voters` + `comments`）⇒ **约 2880 次读请求/天**，而唯一的限速是
"同一条帖的两个请求之间睡 1.2~2.8s"，**跨帖、跨轮完全不管**。

同一天的实测把这条链路的因果摆得很清楚：

    12:11  `zhihu_unhuman.py --probe` 单发一个请求        → 200
    12:14  1.2s 间隔连打 voters+comments（3 组 6 发）      → 全 403
    12:16  之后 10s 间隔单发                              → 仍 403

也就是说：**unhuman 更像频率惩罚窗口，不是账号级永久降权**。一旦在短时间
内打够若干个读请求就被打进 unhuman 通道，之后要静默一段时间才恢复。
这解释了为什么 #5 每天都在 unhuman 里 —— 不是它被平台判了，是巡检自己
按 2880 次/天把它一直按在墙上。

## 本模块的职责

只做一件事：**同一个账号的读请求之间强制拉开间隔**，跨帖、跨轮共享。
不做重试、不改状态机 —— 撞墙后的处置仍在 `survival` / `account_hub`。

阈值取 `DEFAULT_MIN_GAP_S`，由 `_zhihu_rate_probe.py` 阶梯实验标定；
`ZHIHU_READ_GAP_S` 可在 `.env` 覆盖（换平台策略时不必改代码）。
"""
from __future__ import annotations

import os
import threading
import time

#: 同一账号两次读请求的最小间隔（秒）。
#: ★ 2026-11-25 阶梯实验（`tools/_zhihu_rate_probe.py`）结果：静默 300s
#:   后单发仍 403、静默 60s 后仍 403 —— 说明**当下这个号已经不是"短时
#:   频率惩罚"能解释的状态**，阈值无法用这个号标定。
#:   所以这里取 18s 是**保守的拟人节奏值**（真人翻页 10~30s 量级），
#:   不是"实测安全线"。它的作用是"别把 20 条帖在几秒内打完"，
#:   把请求量从"每条帖 2 发、轮内无间隔"压到"每条帖 1 发、账号内排队"。
#:   真正的恢复判据仍是 `survival` 的带 cookie 复核，不靠这个值。
DEFAULT_MIN_GAP_S = 18.0

_lock = threading.RLock()
#: account_id -> 上次请求的 monotonic 时刻
_last: dict[int, float] = {}


def min_gap() -> float:
    """当前生效的最小间隔（`.env` 的 `ZHIHU_READ_GAP_S` 优先）。"""
    raw = os.getenv("ZHIHU_READ_GAP_S", "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return DEFAULT_MIN_GAP_S


def wait_turn(account_id: int | None, *, gap: float | None = None) -> float:
    """阻塞到"该账号的下一次读请求可以发了"，返回实际睡了多久。

    `account_id` 为 None（匿名/无号）时不节流 —— 匿名请求没有任何身份，
    给它排队只会拖慢别人，且匿名本来就走不通（need_login/10003）。

    ★ 先把"现在"记成 last 再睡，还是睡完再记？必须**睡完再记**：
      先记会让并发线程都读到同一个旧值、同时睡同样的时长、然后再一起发 ——
      等于没节流。这里持锁算 + 持锁更新，代价是并发时排队，正是要的效果。
    """
    if account_id is None:
        return 0.0
    g = min_gap() if gap is None else max(0.0, gap)
    if g <= 0:
        return 0.0
    with _lock:
        now = time.monotonic()
        last = _last.get(int(account_id))
        wait = 0.0 if last is None else max(0.0, g - (now - last))
        _last[int(account_id)] = now + wait
    if wait > 0:
        time.sleep(wait)
    return wait


def touch(account_id: int | None) -> None:
    """不等待，只把"刚发过一次"记下来（用于绕过节流的强制首探）。"""
    if account_id is None:
        return
    with _lock:
        _last[int(account_id)] = time.monotonic()


def reset(account_id: int | None = None) -> None:
    """清空节流状态（测试用；上线后也用于"账号恢复后立刻复探"）。"""
    with _lock:
        if account_id is None:
            _last.clear()
        else:
            _last.pop(int(account_id), None)
