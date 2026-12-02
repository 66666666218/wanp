# -*- coding: utf-8 -*-
"""★ 盘空间判定(2026-10-20)—— 把"盘满了"和"这一个包太大"分开。

## 为什么必须分开(redian 2026-10-04 实测,同一族教训)
迅雷那次翻车:使用率才 **79.9%**、盘上还剩 **6.04 TiB**,而群里那个包要
**6.88 TiB**。运维动作完全不同:
  · **单个包比剩余空间大** ⇒ 不搬**这一个**,链路照推,别的链照样转;
  · **盘真的满了** ⇒ 清盘 / 续费 / 加账号,整条写能力被锁。
混在一个"空间不足"里,人就会按错的方案去修(那次用户正是据此纠正了"盘满"的结论)。
本项目百度侧 2026-10-19 已经踩到同一族:SVIP 过期后超额,百度拒绝**一切**转存。

## 本模块的边界
- **只读**:只查配额(百度 `/api/quota`)与算字节,不转存不删。
- **不知道 ≠ 满**:探针失败/该盘型没有配额接口 ⇒ 一律返回 None 放行。
  闸门自己抖一下就把整条链带崩,比不判还糟(redian 原话)。
- 这里是**纯逻辑 + 配额访问**,判定之后的记账在 `pan_bridge`。

## 三家盘型的现实(2026-10-20)
| 盘型 | 能查剩余空间? | 空间报错长什么样 |
|---|---|---|
| 百度 | ✅ `/api/quota`(vendor `quota_info`) | `errno=-32 剩余空间不足` |
| 夸克 | ❌ 无配额接口(只有报错文案) | `capacity limit` |
| 迅雷 | ⛔ 转存未接入 | — |
"""
from __future__ import annotations

from vendor._compat import get_logger

logger = get_logger(__name__)

#: 平台回的空间不足措辞。**故意不含**"容量不足"之外的泛化词 ——
#: 夸克那条(`capacity limit`)中英文都要认,因为 vendor 的报错文案是中文包裹的。
SPACE_HINTS = ("剩余空间不足", "空间不足", "errno=-32", "capacity limit",
               "file_space_not_enough", "file_space")

_UNITS = ("B", "KiB", "MiB", "GiB", "TiB")


def human_bytes(n, ref=None) -> str:
    """字节数 → 人话(`6.88 TiB`)。**拿不到返回 `?`**(不编数)。

    `ref` = **跟着它选单位**。缺口单独算时很有用:需要 6.88 TiB / 剩 6.04 TiB,
    缺口若自动落到 `861.88 GiB` 就**换了单位**,读的人要自己换算 ——
    传 `ref=需要的那个数` 就得到同一量纲的 `0.84 TiB`。
    (抄 redian `xunlei_transfer.human_bytes`,连这个细节一起。)
    """
    try:
        v = float(n)
    except (TypeError, ValueError):
        return "?"
    if v < 0:
        return "?"
    if ref is not None:
        try:
            r, i = abs(float(ref)), 0
            while r >= 1024 and i < len(_UNITS) - 1:
                r /= 1024
                i += 1
            return f"{v / 1024 ** i:.2f} {_UNITS[i]}"
        except (TypeError, ValueError):
            pass
    for unit in _UNITS:
        if v < 1024:
            return f"{v:.2f} {unit}"
        v /= 1024
    return f"{v:.2f} PiB"


def is_space_error(message: str) -> bool:
    """这条失败是不是"**盘没空间**"。

    空间不足**不是这条链的问题**,是盘的问题 —— 它必须可重试
    (清出空间/续费后接着搬),不能像"分享已失效"那样标终态。
    第二层兜底:闸门靠配额探针,而探针自己也会失效。
    """
    return any(h in (message or "") for h in SPACE_HINTS)


def share_required_bytes(manifest_or_entries) -> int | None:
    """这条链转存后**至少要占多少字节**。拿不到返回 None。

    ⚠️ **只能当"下限"用**:盘 API 对**文件夹**恒报 `size=0`
      (百度/夸克/迅雷实测一致),所以含文件夹的分享会被严重低估。
      低估 ⇒ 只会漏报(该挡的没挡),**不会误挡** —— 这个方向是安全的,
      所以允许用它做"确定装不下"的提前放行。
    ⚠️ 只数**文件**不数目录:`pan_library.normalize` 已经把目录标出来了,
      目录的 0 字节加进去只会把总数往下拉。
    """
    if isinstance(manifest_or_entries, dict):
        # share_manifest 的返回:已经有算好的 total_size(只含文件)
        v = manifest_or_entries.get("total_size")
        if v:
            try:
                return int(v)
            except (TypeError, ValueError):
                return None
        manifest_or_entries = manifest_or_entries.get("entries") or []
    total = 0
    for e in manifest_or_entries or []:
        if e.get("is_dir"):
            continue
        try:
            total += int(e.get("size") or 0)
        except (TypeError, ValueError):
            continue
    return total or None


# ★ `free_bytes()` 2026-10-22 删了:全库零引用,而且它和 `pan_bridge.quota_state`
#   是**同一个配额接口的两次调用**。`quota_state` 的 docstring 专门写过:
#   "空间预判要复用同一次查询结果,分两处各查一次 = 每条链多打一个网盘接口,
#    而限流的后果是把能搬的链误判成死链"。留一个"再查一次"的函数,就是给这个
#   坑留一个入口 —— "还剩多少"统一由调用方从 `quota_state` 的详情里带进来。


def space_verdict(need, free) -> str:
    """`need`(至少要多少) 对上 `free`(还剩多少) → 判定。

    返回三选一:
      · `"unknown"` —— 任一侧拿不到(**不许**据此下结论)
      · `"short"`   —— 这一条比剩余空间大(单包问题,不是盘的问题)
      · `"ok"`      —— 装得下(下限意义上的)
    """
    if not need or not free:
        return "unknown"
    try:
        return "short" if int(need) > int(free) else "ok"
    except (TypeError, ValueError):
        return "unknown"


def describe(need, free) -> str:
    """给人看的一行字:**同一个量纲**报 需要/还剩/还差。

    ★ 三个数必须同单位(用 `ref=need`):各报各的单位时,
      "还差 861.88 GiB" 对着一个 "6.88 TiB" 看,人要自己换算一遍。
    """
    if not need:
        return "这一条的体积未知(分享里取不到文件大小)"
    if not free:
        return (f"这一条至少 {human_bytes(need)},但盘上剩余空间查不到"
                f"(不猜,照旧试一次)")
    need_i, free_i = int(need), int(free)
    gap = max(0, need_i - free_i)
    return (f"这一条至少 {human_bytes(need_i)},盘上还剩 {human_bytes(free_i, ref=need_i)}"
            f",还差 {human_bytes(gap, ref=need_i)}")
