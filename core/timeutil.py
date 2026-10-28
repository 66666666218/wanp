"""时间口径 —— 全项目只有一处定义。

★ 为什么需要这个文件:
   redian 写库用的是 `datetime.now()`（**本地时间**, 见 redian 的
   `app/db/models.py: default=datetime.now`），而 SQLite 的 `datetime('now')`
   返回的是 **UTC**。两者差 8 小时（GMT+8）。

   直接写 `created_at >= datetime('now', '-7 days')` 的实际效果是
   "本地时间字符串 >= UTC 时间字符串" → 窗口变成 7 天 8 小时。
   平时只是多捞一点旧数据，看不出来；但凡是按"今天 / 本小时"统计的地方
   会在每天 0:00-8:00 整段错位（用 UTC 的日期去比本地的日期）。

   所以：**跨库比较时间，一律用 Python 侧算好的本地边界**, 不要在 SQL 里用
   `datetime('now')`。这个模块就是那个唯一出口。
"""
from __future__ import annotations

from datetime import datetime, timedelta

# redian 的 datetime 列写入格式(带微秒)。比较用字符串即可 —— 前缀格式一致。
SQL_FMT = "%Y-%m-%d %H:%M:%S"


def local_cutoff(days: float = 0, hours: float = 0) -> str:
    """N 天(或小时)前的**本地时间**字符串, 用来跟 redian 的时间列直接比较。"""
    delta = timedelta(days=days, hours=hours)
    return (datetime.now() - delta).strftime(SQL_FMT)


def local_now() -> str:
    return datetime.now().strftime(SQL_FMT)


def parse_local(s: str | None) -> datetime | None:
    """解析 redian 的时间字符串(容忍微秒/空格两种写法)。"""
    if not s:
        return None
    t = str(s).strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", SQL_FMT, "%Y-%m-%d"):
        try:
            return datetime.strptime(t, fmt)
        except ValueError:
            continue
    return None


def human_age(s: str | None) -> str:
    """'12 分钟前' 这种。数据源有没有在更新, 看这个最直观。"""
    t = parse_local(s)
    if t is None:
        return "未知"
    sec = (datetime.now() - t).total_seconds()
    if sec < 0:
        return "未来时间(时钟可能不准)"
    if sec < 90:
        return f"{int(sec)} 秒前"
    if sec < 5400:
        return f"{int(sec // 60)} 分钟前"
    if sec < 172800:
        return f"{sec / 3600:.1f} 小时前"
    return f"{sec / 86400:.1f} 天前"
