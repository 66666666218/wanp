# -*- coding: utf-8 -*-
"""★ 拟人延迟(BionicDelay)。

## 为什么不能用固定 sleep
固定间隔是最容易被识别的机器特征 —— 真人操作是**大量短停顿 + 偶尔长停顿**,
这个形状恰好是**对数正态分布**。用均匀分布或固定值,等于在系统里挂个牌子写"我是脚本"。

## 三层叠加
1. 对数正态基线(形状像人)
2. 昼夜节律(凌晨 1-7 点慢 1.5-2.2 倍,模拟真人作息)
3. 周末差异(活跃窗口更长、延迟更低)

参考 TiebaMecha 的 BionicDelay™。
"""
from __future__ import annotations

import math
import random
from datetime import datetime

from config.settings import Settings, get_settings
from vendor._compat import get_logger

logger = get_logger(__name__)

#: 对数正态的 sigma。越大长尾越长(偶尔的超长停顿)
_SIGMA = 0.6

#: 养号场景的停留/间隔区间(比发帖短得多)
WARM_GAP = (20.0, 120.0)

#: 越界配置只警告一次(否则每次取延迟都刷一行)
_WARNED_QUIET = False


def in_quiet_hours(now: datetime | None = None,
                   st: Settings | None = None) -> bool:
    """现在是不是静默时段(`quiet_from_hour` → `quiet_to_hour`)。

    ★ 单一来源(2026-10-23 夜审第 5 轮):publisher 的"静默时段"门禁和这里的
      昼夜系数以前**各写一份** `quiet_from <= h < quiet_to` —— 而那个式子
      在**跨零点**配置(如 22→6,最自然的"夜间静默"写法)下**永远不成立**:
      静默段静默失效,凌晨照常发帖(机器特征),且没有任何告警。
      两处判断收成这一个函数,跨零点在这里修一次,别处只 import。

    ★ 语义:`[from, to)`,含起点不含终点。`from > to` = 跨零点
      (22→6 覆盖 22、23、0~5 点);`from == to` = 不设静默段
      (旧写法下这个式子在哪个小时都不成立,语义相同)。
    ★ 越界值(不在 0-24)**不猜**:警告一次 + 视为不设。猜一个方向
      都会让"配错了"表现得像"配对了",那比不判更糟。
    """
    global _WARNED_QUIET
    st = st or get_settings()
    now = now or datetime.now()
    lo, hi = int(st.quiet_from_hour), int(st.quiet_to_hour)
    if not (0 <= lo <= 23) or not (0 <= hi <= 24):
        if not _WARNED_QUIET:
            _WARNED_QUIET = True
            logger.warning("quiet_from_hour=%d / quiet_to_hour=%d 超出 0-24,"
                           "静默时段不生效(不猜,请修正配置)", lo, hi)
        return False
    if lo == hi:
        return False
    h = now.hour
    return lo <= h < hi if lo < hi else (h >= lo or h < hi)


def circadian_factor(now: datetime | None = None, st: Settings | None = None) -> float:
    """昼夜 + 周末节律系数。返回值直接乘在延迟上。

    ★ 静默段判断走 `in_quiet_hours` 单一来源(2026-10-23 第 5 轮):
      这里原来是 `quiet_from <= h < quiet_to` 的字面量,跨零点配置
      (22→6)下永远不成立 —— 凌晨的慢节奏系数整个失效。
    """
    st = st or get_settings()
    now = now or datetime.now()

    f = (random.uniform(st.circadian_min, st.circadian_max)
         if in_quiet_hours(now, st) else 1.0)

    if now.weekday() >= 5:      # 周六 / 周日
        f *= st.weekend_relief
    return f


def bionic_delay(low: float | None = None, high: float | None = None,
                 st: Settings | None = None, now: datetime | None = None) -> float:
    """取一个拟人延迟(秒)。

    对数正态的中位数定在 `(low+high)/2` 附近,sigma 固定,
    最后 clamp 到 [low, high] 防止长尾飞出去(偶尔一次 10 分钟也太假)。
    """
    st = st or get_settings()
    low = float(low if low is not None else st.delay_min)
    high = float(high if high is not None else st.delay_max)
    if high <= low:
        return low

    median = math.sqrt(max(low, 1e-6) * high)      # 几何平均:对数正态下这才是"中间"
    mu = math.log(median)
    raw = random.lognormvariate(mu, _SIGMA)
    d = min(max(raw, low), high)
    d = d * circadian_factor(now, st)
    # ★ 乘完节律**必须再夹一次,而且上下限都要夹**:凌晨 1-7 点能被放到
    #   high×2.2(300s → 660s);周末减免(weekend_relief=0.8)又能把下限
    #   压破 low(60s → 48s)。第三轮审查只补了上限就收工 —— delay_min
    #   是 FROZEN 硬门槛,那个半修让每个周末约 17% 的发帖延迟被静默
    #   突破(2026-10-17 07:21 周六基线冒烟实测:2000 采样 336 次 < 60s;
    #   前几轮夜审都跑在凌晨 quiet 系数 ≥1.5 盖住 0.8,或工作日,看不到)。
    #   上限放宽到 high×circadian_max —— 凌晨本来就该更慢,只是不该无限慢;
    #   下限就是 low,没有"更低"的档:周末减免压分布形状,不压硬门槛。
    return round(min(max(d, low), high * max(st.circadian_max, 1.0)), 2)


def post_delay(st: Settings | None = None) -> float:
    """发帖间隔(秒)。已含节律,且**不低于** `post_interval_min` 这条硬门槛。"""
    st = st or get_settings()
    return max(bionic_delay(st.delay_min, st.delay_max, st), float(st.post_interval_min))


def warm_gap(st: Settings | None = None) -> float:
    """养号行为间隔(秒)。"""
    st = st or get_settings()
    return bionic_delay(float(st.warm_gap_min), float(st.warm_gap_max), st)


def account_switch_gap(st: Settings | None = None) -> float:
    """账号切换间隔(秒)。均匀即可 —— 切换不涉及"像人",只涉及错峰。

    ★ 2026-10-18 接线:`warmer.warm_round` 账号之间消耗它。此前
      `account_switch_min/max` 两个配置只有这个零调用函数在读
      = 假配置(第 7 轮 captcha_cooldown_min 同款)。
    """
    st = st or get_settings()
    return random.uniform(st.account_switch_min, st.account_switch_max)


def reading_time(body: str) -> float:
    """★ 停留时长模型:看一段正文该停多久。

    `字数 / 30` 秒,clamp 到 [8, 90],再走对数正态抖动。
    真人不会每帖停一样久 —— 翻页后还要递减(见 `page_read_time`)。
    """
    base = len(body or "") / 30.0
    base = min(max(base, 8.0), 90.0)
    return round(min(max(random.lognormvariate(math.log(base), 0.5), 5.0), 150.0), 2)


def page_read_time(page: int, body: str = "") -> float:
    """翻页后的停留递减:第 1 页最久,越往后越快(真人扫读)。"""
    decay = {1: 1.0, 2: 0.66, 3: 0.45}.get(page, 0.35)
    return round(reading_time(body) * decay, 2)


#: 浏览型动作"看到的正文该有多长"(字数区间)。养号手里只有 url/id,
#: 拿不到正文长度,就按该平台该动作的典型条目长度估一个。
_BROWSE_BODY = {
    "browse": (400, 1800),      # 一条微博/一个帖子/一个回答
    "comments": (250, 1200),    # 评论区
    "profile": (180, 700),      # 个人主页
}


def dwell_time(kind: str = "browse", page: int = 1) -> float:
    """养号单次动作的停留/间隔(秒)。

    ★ 为什么不能直接 `page_read_time(1)`(2026-11-11 实测教训):
      `reading_time("")` 的 `len(body)/30` 恒为 0,clamp 到下限 **8 秒**,
      于是每个动作都停 8 秒左右。11-11 凌晨的日志就是铁证:微博五条
      连刷 `07:01:52 / 07:01:58 / 07:02:03 / 07:02:09 / 07:02:15` ——
      间隔 5-6 秒。真人不会 5 秒钟"看完"一条微博再点开下一条,那不是
      阅读,是刷屏。**停留模型没错,错在喂给它的正文永远是空的**。

    这里按动作类型估一个合理正文长度,再走同一套 `reading_time`
    对数正态(所以时长仍然每次不同),翻页照旧递减。
    """
    lo, hi = _BROWSE_BODY.get(kind, (300, 1000))
    body = "x" * random.randint(lo, hi)
    return page_read_time(page, body)
