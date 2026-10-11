"""素材源：把「资源从哪来」与「怎么发」解耦。

原先 `_publish` / `_rollout` 里把夸克那一段写死在循环里：

    捞 `resource_link` 里 `pan.quark.cn` 的线索 → 转存 → 换成我方链

而迅雷这条链的取材方式**完全不同** —— 盘里已经有资源，直接开链，不转存
（需求方口径：该盘已用 29.7/30.1 TB）。把两条链塞进同一个循环只会堆出一串 `if`，
所以这里抽成 `Source`，各自实现 `pool()`：

| 源 | 素材从哪来 | 是否转存 |
| --- | --- | --- |
| `QuarkSource` | 采集到的**他人**分享链（`resource_link` 表） | 是 |
| `XunleiSource` | **我方**迅雷盘里已有的条目 | 否 |

调用方只认 `pool(need)` 返回的 `Resource` 列表，不关心背后是哪个网盘。
"""

from __future__ import annotations

import sqlite3
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Callable

LogFn = Callable[[str], None]


class SourceError(RuntimeError):
    """素材源不可用（未配置凭据 / 依赖缺失）—— **不是"没有素材"**。"""


@dataclass(slots=True)
class Resource:
    """一条可用于发布的素材（已经拿到**我方**分享链）。"""

    name: str                    # 清洗过的资源名（拟稿用）
    share_url: str               # **我方**分享链
    passcode: str = ""
    specs: tuple[str, ...] = ()
    status: str = ""
    category: str = ""
    origin: str = ""             # 原始名字/来源，供留痕与排查

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "share_url": self.share_url,
                "passcode": self.passcode, "specs": list(self.specs),
                "status": self.status, "category": self.category,
                "origin": self.origin}


class Source(ABC):
    """素材源。"""

    #: 网盘类型标识（`quark` / `xunlei`）
    pan: str = ""

    @abstractmethod
    def pool(self, need: int, *, log: LogFn | None = None) -> list[Resource]:
        """准备至少 `need` 条可发布素材（拿不到那么多就返回已有的）。"""


class QuarkSource(Source):
    """从采集到的**他人**分享链转存进我方夸克盘，再换成我方链。"""

    pan = "quark"

    def __init__(self, cfg: Any, store_path: str, *, exclude_guild: str = "") -> None:
        self._cfg = cfg
        self._store_path = store_path
        self._exclude = exclude_guild

    def pool(self, need: int, *, log: LogFn | None = None) -> list[Resource]:
        from qqdrive.services.composer import resource_key
        from qqdrive.services.format_analysis import parse_title_slots
        from qqdrive.services.quark import QuarkDrive

        log = log or (lambda _m: None)
        if not self._cfg.quark.enabled:
            raise SourceError("未配置 QUARK_COOKIE，无法转存")

        sql = ("""SELECT r.share_url, f.title FROM resource_link r
                  JOIN feed f ON f.feed_id = r.feed_id
                  WHERE r.resolve_status='ok'
                    AND r.share_url LIKE '%pan.quark.cn%'""")
        args: list[Any] = []
        if self._exclude:
            sql += " AND r.guild_id <> ?"
            args.append(self._exclude)
        sql += " ORDER BY RANDOM() LIMIT ?"
        args.append(max(need, 1) * 6)

        con = sqlite3.connect(self._store_path)
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute(sql, args).fetchall()
        finally:
            con.close()

        quark = QuarkDrive(self._cfg.quark.cookie)
        out: list[Resource] = []
        seen: set[str] = set()
        try:
            for row in rows:
                if len(out) >= need:
                    break
                slots = parse_title_slots(row["title"])
                if len(slots.name) < 2:
                    continue
                key = resource_key(slots.name)
                if not key or key in seen:
                    continue
                seen.add(key)
                tr = quark.bring_and_share(row["share_url"], resource_name=row["title"],
                                           save_dir=self._cfg.quark.save_dir,
                                           title=slots.name)
                if not tr.ok:
                    log(f"   ⚠️ 转存失败 {slots.name[:20]}: {tr.reason[:50]}")
                    continue
                out.append(Resource(slots.name, tr.share_url, tr.passcode,
                                    tuple(slots.specs), slots.status, slots.category,
                                    origin=row["title"]))
        finally:
            quark.close()
        return out


#: 迅雷盘里的**非资源目录**标记 —— 这些是维护盘时留下的脚手架，不是可发布素材。
#:
#: 实测（2026-10-12）：97 个顶层目录里**约一半**是这类，不挡的话一多半帖子会是
#: 「A开头游戏」「压缩包使用教程」这种：
#:
#:   · 索引壳：`A开头游戏`×26、`按照游戏首字母找对应的游戏🔥🔥`
#:   · 教程/客服：`压缩包使用教程`、`有问题联系群主`、`如遇到问题请加群询问`
#:   · 广告：`dy代发轻松奶茶💰`
#:   · 杂项：`壁纸`、`峰峻颜值排行入口`
_SKIP_MARKERS = (
    "开头游戏", "按照", "入口", "教程", "联系群主", "加群", "遇到问题",
    "代发", "壁纸", "调查问卷", "先保存", "先存", "切记", "联系",
)

#: 解析后**只剩一个泛化词**的也跳过 —— 那是聚合壳子，读者点进去也不知道是啥。
#: 比的是**解析后的名字**，所以 `资源宝库合集(每日更新)` 也能命中 `资源宝库合集`。
_SKIP_EXACT = frozenset({
    "其他收藏", "资源宝库合集", "爆资源包", "超顶的", "必看系列", "收藏", "合集",
    "资源包", "资源宝库", "其他", "全部", "壁纸",
})


def looks_like_resource(raw_name: str) -> bool:
    """这个盘内目录**像不像**一个可发布的资源（看原始目录名）。

    泛化词的判断在调用方对**解析后的名字**再做一次（见 `pool()`）——
    `资源宝库合集(每日更新)` 的原始名不等于 `资源宝库合集`，所以这里挡不住。

    保守：只挡**确定是脚手架**的（标记词 / 泛化词），不做"看起来不像资源"的猜测。
    误挡会让真资源发不出去，代价比多发一条大。
    """
    name = (raw_name or "").strip()
    if len(name) < 2:
        return False
    if any(m in name for m in _SKIP_MARKERS):
        return False
    return name not in _SKIP_EXACT


class XunleiSource(Source):
    """从**我方**迅雷盘里已有的资源直接开链（不转存）。"""

    pan = "xunlei"

    def pool(self, need: int, *, log: LogFn | None = None) -> list[Resource]:
        from qqdrive.services import xunlei as xl
        from qqdrive.services.composer import resource_key
        from qqdrive.services.format_analysis import parse_title_slots

        log = log or (lambda _m: None)
        ok, why = xl.available()
        if not ok:
            raise SourceError(why)

        out: list[Resource] = []
        seen: set[str] = set()
        skipped = 0
        for cand in xl.list_candidates(limit=max(need * 8, 120)):
            if len(out) >= need:
                break
            raw = str(cand.get("name") or "")
            if str(cand.get("kind")) != "drive#folder":
                continue
            if not looks_like_resource(raw):
                skipped += 1
                continue
            slots = parse_title_slots(raw)
            # 迅雷盘里的目录名很脏（`W-伪装z男（更至24无雾版新增小日记17.19…`），
            # 清洗后太短的说明这条路子取不出像样的资源名，跳过比发个怪标题强。
            if len(slots.name) < 2 or slots.name in _SKIP_EXACT:
                skipped += 1
                continue
            key = resource_key(slots.name)
            if not key or key in seen:
                continue
            seen.add(key)
            r = xl.share_item(cand)
            if not r.ok:
                log(f"   ⚠️ 建链失败 {raw[:20]}: {r.reason[:50]}")
                continue
            out.append(Resource(slots.name, r.share_url, r.code,
                                tuple(slots.specs), slots.status, slots.category,
                                origin=raw))
        if skipped:
            log(f"   （跳过 {skipped} 个非资源目录：索引/教程/广告/客服）")
        return out


#: 可用的素材源
SOURCES: dict[str, type[Source]] = {"quark": QuarkSource, "xunlei": XunleiSource}


def make_source(pan: str, cfg: Any, store_path: str, *,
                exclude_guild: str = "") -> Source:
    """按网盘类型建素材源。"""
    cls = SOURCES.get((pan or "").strip().lower())
    if cls is None:
        raise SourceError(f"未知素材源 {pan!r}（可选：{'/'.join(SOURCES)}）")
    if cls is QuarkSource:
        return QuarkSource(cfg, store_path, exclude_guild=exclude_guild)
    return cls()
