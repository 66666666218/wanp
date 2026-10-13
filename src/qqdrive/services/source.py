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

import re
import sqlite3
from abc import ABC, abstractmethod
from dataclasses import dataclass
from collections.abc import Iterator
from typing import Any, Callable

LogFn = Callable[[str], None]

_CODE_RE = re.compile(r"code=(\d+)")


def _err_code(reason: str) -> str:
    """从转存失败原因里抠出错误码，便于归类统计。

    实测见到的码：`41012` 好友取消了分享 / **`32003` 容量不足** /
    `41010` 涉及违规 / `41008` 需要提取码 / `41019` 分享已过期。
    归类的意义是**一眼看出根因**：30 个 `32003` 和 30 个 `41012` 是两件完全不同的事。
    """
    m = _CODE_RE.search(reason or "")
    return f"code={m.group(1)}" if m else (reason or "")[:24]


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
    def pool(self, need: int, *, log: LogFn | None = None,
             skip_keys: set[str] | None = None) -> list[Resource]:
        """准备至少 `need` 条可发布素材（拿不到那么多就返回已有的）。

        Args:
            skip_keys: **已经发过的** `resource_key` 集合 —— 必须跳过。
                ⚠️ 不传它的后果很实在：`pool()` 每轮是从头顺序取的，
                而发布去重是**按目标**的 —— 第一轮把前 N 条用掉后，
                第二轮取到的还是同样那几条，全被判重复，走到池子尽头就没了。
                于是"扩大取材范围"根本不产生新材料（2026-10-13 实测）。
        """


class QuarkSource(Source):
    """从采集到的**他人**分享链转存进我方夸克盘，再换成我方链。"""

    pan = "quark"

    def __init__(self, cfg: Any, store_path: str, *, exclude_guild: str = "") -> None:
        self._cfg = cfg
        self._store_path = store_path
        self._exclude = exclude_guild

    def pool(self, need: int, *, log: LogFn | None = None,
             skip_keys: set[str] | None = None) -> list[Resource]:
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
        fails: list[str] = []
        skipped = 0
        try:
            # ★ 先把容量喊出来。实测（2026-10-13 09:00 那轮）夸克盘只剩 29 MB，
            #   42 次转存里 30 次报 `32003 capacity limit` —— 而日志里只看得到
            #   一串"转存失败"，根因（盘满了）得从错误码里猜。
            try:
                qt = quark.quota()
                free_mb = qt["free"] / 1024 ** 2
                log(f"   夸克盘 {qt['used']/1024**4:.1f}/{qt['total']/1024**4:.1f} TB，"
                    f"剩余 {free_mb:.0f} MB")
                if free_mb < 1024:
                    log("   ⚠️ 夸克盘几乎满了 —— **新的转存会全部失败**，"
                        "本轮只能靠盘里已经有的（先查后转那条路）")
            except Exception as exc:  # noqa: BLE001 - 查不到容量不该拦住选材
                log(f"   （查容量失败：{str(exc)[:60]}）")

            for row in rows:
                if len(out) >= need:
                    break
                slots = parse_title_slots(row["title"])
                if len(slots.name) < 2:
                    continue
                key = resource_key(slots.name)
                if not key or key in seen:
                    continue
                if skip_keys and key in skip_keys:      # 这些目标已经发过了
                    skipped += 1
                    continue
                seen.add(key)
                tr = quark.bring_and_share(row["share_url"], resource_name=row["title"],
                                           save_dir=self._cfg.quark.save_dir,
                                           title=slots.name)
                if not tr.ok:
                    fails.append(_err_code(tr.reason))
                    log(f"   ⚠️ 转存失败 {slots.name[:20]}: {tr.reason[:50]}")
                    continue
                out.append(Resource(slots.name, tr.share_url, tr.passcode,
                                    tuple(slots.specs), slots.status, slots.category,
                                    origin=row["title"]))
        finally:
            quark.close()
        if skipped:
            log(f"   （跳过 {skipped} 个已发过 / 取不出名字的）")
        if fails:
            from collections import Counter

            top = Counter(fails).most_common(3)
            log("   （转存失败 %d 次：%s）" % (
                len(fails), "，".join(f"{k} ×{v}" for k, v in top)))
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


#: **硬性**成人标记 —— 发布时默认跳过（需求方口径 2026-10-12）。
#:
#: 这些是圈内黑话，机器不会自动识别：`🥩`=肉、`🚗`=车、`浮力/福利`=福利、
#: `无雾/无遮`=未删减。发到**公开** QQ 频道有封号 / 封频道的风险，
#: 所以默认挡掉，要发得显式加 `--allow-adult`。
#:
#: ⚠️ **只挡"硬"的，不挡"软"的**。需求方原话：
#:   > 「擦边的没事可以留着这些漫剧」
#: 所以 `BL` / `双男主` / `腐剧` / `耽美` **不在**这个表里 ——
#: 那是题材取向不是成人内容，实测盘里 64 个子项中 17 个是 BL 分集，
#: 一并挡掉会把「旭旭男频最🔥」这类**正经漫剧合集**整包砍掉。
#: 别把它们加回来：加回来的直接后果是一大批漫剧资源永远发不出去。
_ADULT_MARKERS = (
    "🥩", "🚗", "🔞",
    "浮力", "福利",
    "无雾", "无遮", "🈚",
    "大c度", "大尺度",
    "成人", "色情", "涩",
)

#: 曾经当成人标记用、**现已摘除**的软标记（留着这份名单是为了说明"为什么不在上面"）。
_SOFT_MARKERS_REMOVED = ("双男主", "腐剧", "耽美", "bl")


def is_adult(name: str) -> bool:
    """这名字是否带**硬性**成人标记（`BL`/`双男主` 这类软标记不算，见 `_ADULT_MARKERS`）。

    ⚠️ **要去标点后再比一次**：盘里有人把词拆开来规避（实测
    `朝朝入梦海wai浮.力.合.集🔥` —— `浮力` 被点号拆成 `浮.力`），
    只按原串匹配会漏。
    """
    raw = name or ""
    if any(m in raw for m in _ADULT_MARKERS):
        return True
    flat = re.sub(r"[\s.·・\-_~～|/\\]+", "", raw)
    return any(m in flat for m in _ADULT_MARKERS)


def looks_like_resource(raw_name: str, *, allow_adult: bool = False) -> bool:
    """这个盘内目录**像不像**一个可发布的资源（看原始目录名）。

    Args:
        allow_adult: True 才放行带成人/擦边标记的目录（默认 False = 跳过）。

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
    if not allow_adult and is_adult(name):
        return False
    return name not in _SKIP_EXACT


#: 根目录里这些是**容器**（要下探一层），不是资源本身。
#: 实测 2026-10-13 的根目录：`qqdrive`（我们的 176 项）+ `redian监听_*`×19 +
#: 夸克自己的 `来自：/夸克上传/夸克云解压` + redian 的 `监听宣传`。
#: 把它们**整个**当资源发出去毫无意义（分享一个叫"qqdrive"的目录给读者？）。
DEFAULT_OWN_CONTAINERS = (
    "qqdrive", "redian监听", "来自：", "夸克上传", "夸克云解压", "监听宣传",
)

#: **永不发布**的条目（子串匹配）。
#:
#: 默认这份是"看着就像私人的 / 明显不是资源 / 名字里带联系方式"的：
#:   · `E2E验证`、`新建文件夹` —— 自己的测试与临时目录
#:   · `泰罗六期班录像` —— 看着是个人课程录像，发到公开频道收不回来
#:   · `卫星号`/`地球号`/`hey_kiddo`/`平台有限制`/`若和谐` ——
#:     实测有一批目录**把微信号写进了目录名**（`平台有限制 …有问题地球号 hey_kiddo25…`），
#:     这种发出去就是把别人的联系方式散播出去
#:   · `网盘拉新` —— 同行推广教程
#:
#: ⚠️ 这份名单是**保守**的：宁可少发，不可发错。要放宽改 `DAILY_OWN_EXCLUDE`
#:    （逗号分隔，会**追加**到这份默认名单上）。
DEFAULT_OWN_EXCLUDE = (
    "E2E验证", "新建文件夹", "泰罗六期班录像",
    "卫星号", "地球号", "平台有限制", "若和谐", "网盘拉新", "hey_kiddo",
)


#: 盘名里常见的**题材前缀**（实测夸克根目录那批）。
_GENRE_WORDS = frozenset({
    "爱情", "剧情", "奇幻", "冒险", "科幻", "动作", "喜剧", "恐怖", "悬疑",
    "战争", "犯罪", "动画", "纪录", "美剧", "韩剧", "日剧", "国产剧", "英剧",
    "动漫", "电影", "综艺", "短剧", "有声", "小说", "游戏", "国漫",
})


def clean_drive_name(raw: str) -> str:
    """盘里的目录名 → 更像资源名的样子。

    实测（2026-10-13 夸克根目录）有一批是 `下划线分隔` 的：

        爱情_剧情_阿_甘正_传      → 阿甘正传
        奇幻_冒险_加勒_比海_盗     → 加勒比海盗

    它被两用：既当前面的**题材前缀**，又**插在片名中间**规避关键词过滤。
    不处理的话 `parse_title_slots` 只会把第一个题材词当资源名 ——
    发出去就是一条标题叫「爱情」的帖子，读者完全不知道是什么。

    做法：拆下划线 → 去掉**开头**的题材词 → 剩下的**直接拼起来**（因为中间那些
    下划线本来就是硬插进去的）。

    ⚠️ 只在**含下划线**时才动手。没有下划线的名字原样返回 ——
    这条规则的依据是"下划线是分隔符"，对 `My Dearest` 这类名字不适用也不该适用。
    """
    s = (raw or "").strip()
    if "_" not in s:
        return s
    parts = [p for p in s.split("_") if p]
    if not parts:
        return s
    while parts and parts[0] in _GENRE_WORDS:
        parts.pop(0)
    return "".join(parts) if parts else s


class QuarkOwnSource(Source):
    """从**我方**夸克盘里**已有的**资源直接开链（不转存）。

    为什么需要它（2026-10-13 实测）：**转存要空间，建分享链不要**。
    我们的夸克盘 86 TB 已满（剩余 29 MB），每次转存都报
    `code=32003 capacity limit` —— "转存→换成我方链"这条路整条断掉。
    但盘里已经躺着的东西，`create_share()` 一下就有链了，**一分空间都不占**。

    `dir_name` 留空（默认）= **整个盘**：根目录的非容器项 + 各容器下的一层子项。
    指定 `dir_name` 则只看那一个目录。
    """

    pan = "quark-own"

    def __init__(self, cfg: Any, *, dir_name: str = "",
                 allow_adult: bool = False,
                 exclude: tuple[str, ...] = ()) -> None:
        self._cfg = cfg
        self._dir = dir_name
        self._allow_adult = allow_adult
        # 传进来的排除项是**追加**，不是替换 —— 默认那份保守名单不该被误删
        self._exclude = DEFAULT_OWN_EXCLUDE + tuple(exclude or ())

    def _excluded(self, name: str) -> bool:
        return any(x and x in name for x in self._exclude)

    @staticmethod
    def _is_container(name: str) -> bool:
        return any(name.startswith(c) for c in DEFAULT_OWN_CONTAINERS)

    def _iter_items(self, quark, log: LogFn) -> Iterator[dict[str, Any]]:
        """惰性产出候选条目（找到 `need` 个就能提前停，不用把整个盘列完）。"""
        if self._dir:
            fid = quark.find_existing(self._dir)
            if not fid:
                raise SourceError(f"夸克盘里找不到目录「{self._dir}」")
            yield from quark.list_dir(fid, size=200)
            return

        root = quark.list_dir("0", size=200)
        log(f"   我方夸克盘根目录 {len(root)} 项")
        containers = 0
        for item in root:
            name = str(item.get("file_name") or "")
            if self._excluded(name):
                continue
            if not self._is_container(name):
                yield item
                continue
            # 容器：下探一层。**不把容器本身当资源**。
            containers += 1
            try:
                for sub in quark.list_dir(str(item.get("fid") or ""), size=200):
                    if not self._excluded(str(sub.get("file_name") or "")):
                        yield sub
            except Exception as exc:  # noqa: BLE001 - 一个容器列不动不该毁掉整批
                log(f"   ⚠️ 列「{name[:16]}」失败：{str(exc)[:40]}")
        log(f"   （下探了 {containers} 个容器目录）")

    def pool(self, need: int, *, log: LogFn | None = None,
             skip_keys: set[str] | None = None) -> list[Resource]:
        from qqdrive.services.composer import resource_key
        from qqdrive.services.format_analysis import parse_title_slots
        from qqdrive.services.quark import QuarkDrive, QuarkError

        log = log or (lambda _m: None)
        if not self._cfg.quark.enabled:
            raise SourceError("未配置 QUARK_COOKIE")

        quark = QuarkDrive(self._cfg.quark.cookie)
        out: list[Resource] = []
        seen: set[str] = set()
        skipped = adult = excluded = failed = 0
        try:
            for k in self._iter_items(quark, log):
                if len(out) >= need:
                    break
                name = str(k.get("file_name") or "")
                kid = str(k.get("fid") or "")
                if not kid or not name:
                    continue
                if self._excluded(name):
                    excluded += 1
                    continue
                if not self._allow_adult and is_adult(name):
                    adult += 1
                    continue
                # ⚠️ 这里也要把 allow_adult 传下去 —— 否则 `--allow-adult` 只过了
                #    上面那关，又在这里被同一条规则挡回去（实测被测试抓到）。
                if not looks_like_resource(name, allow_adult=self._allow_adult):
                    skipped += 1
                    continue
                # ⚠️ 解析用**清洗后**的名字（下划线分隔的题材前缀要拆掉），
                #    但 `origin` 留原名 —— 出了事要能回到盘上那一条。
                slots = parse_title_slots(clean_drive_name(name))
                # 根目录这层的名字很长（`…4K REMUX原盘 杜比视界 国英音轨 特效字幕`），
                # 清洗后太短的说明取不出像样的标题，发了也没人知道是什么。
                if len(slots.name) < 2 or slots.name in _SKIP_EXACT:
                    skipped += 1
                    continue
                key = resource_key(slots.name)
                if not key or key in seen:
                    skipped += 1
                    continue
                if skip_keys and key in skip_keys:      # 这些目标已经发过了
                    skipped += 1
                    continue
                seen.add(key)
                try:
                    sid = quark.create_share([kid], slots.name)
                    url, pwd = quark.share_password(sid)
                except QuarkError as exc:
                    failed += 1
                    log(f"   ⚠️ 建链失败 {slots.name[:18]}: {str(exc)[:50]}")
                    continue
                out.append(Resource(slots.name, url, pwd,
                                    tuple(slots.specs), slots.status, slots.category,
                                    origin=name))
        finally:
            quark.close()
        if skipped:
            log(f"   （跳过 {skipped} 个不像资源的条目）")
        if adult:
            log(f"   （跳过 {adult} 个含成人标记的；要发得加 --allow-adult）")
        if excluded:
            log(f"   （按排除名单跳过 {excluded} 个）")
        if failed:
            log(f"   （建链失败 {failed} 个）")
        return out


class XunleiSource(Source):
    """从**我方**迅雷盘里已有的资源直接开链（不转存）。"""

    pan = "xunlei"

    def __init__(self, *, allow_adult: bool = False) -> None:
        self._allow_adult = allow_adult

    def pool(self, need: int, *, log: LogFn | None = None,
             skip_keys: set[str] | None = None) -> list[Resource]:
        from qqdrive.services import xunlei as xl
        from qqdrive.services.composer import resource_key
        from qqdrive.services.format_analysis import parse_title_slots

        log = log or (lambda _m: None)
        ok, why = xl.available()
        if not ok:
            raise SourceError(why)

        out: list[Resource] = []
        seen: set[str] = set()
        skipped = adult = dirty = 0
        for cand in xl.list_candidates(limit=max(need * 8, 120)):
            if len(out) >= need:
                break
            raw = str(cand.get("name") or "")
            if str(cand.get("kind")) != "drive#folder":
                continue
            if not looks_like_resource(raw, allow_adult=self._allow_adult):
                if not self._allow_adult and is_adult(raw):
                    adult += 1
                else:
                    skipped += 1
                continue
            slots = parse_title_slots(clean_drive_name(raw))
            # 迅雷盘里的目录名很脏（`W-伪装z男（更至24无雾版新增小日记17.19…`），
            # 清洗后太短的说明这条路子取不出像样的资源名，跳过比发个怪标题强。
            if len(slots.name) < 2 or slots.name in _SKIP_EXACT:
                skipped += 1
                continue
            key = resource_key(slots.name)
            if not key or key in seen:
                continue
            if skip_keys and key in skip_keys:          # 这些目标已经发过了
                skipped += 1
                continue
            # ⚠️ **目录名干净不代表内容干净**（实测踩过）：`最新漫剧分享（ai漫剧）`
            #    这名字人畜无害，里面却是 8 个分集、其中一个叫 `4.浮力汇总（🥩🚗）`；
            #    `旭旭男频最🔥` 64 个子项里 17 个是 BL 分集。只按目录名挡，
            #    等于把成人内容原样发给读者。所以**必须下探一层看子项名**。
            if not self._allow_adult and not _content_clean(cand):
                dirty += 1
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
        if adult:
            log(f"   （跳过 {adult} 个含成人标记的目录；要发得加 --allow-adult）")
        if dirty:
            log(f"   （跳过 {dirty} 个**内容**含成人标记的目录；要发得加 --allow-adult）")
        return out


def _content_clean(folder: dict[str, Any]) -> bool:
    """这个目录的**子项**里有没有擦边内容。

    ⚠️ 判据取"**任一**子项命中就跳过"，不是比例阈值 ——
    分享是整包给出去的，一个 `浮力汇总（🥩🚗）` 躺在里面，
    读者就会拿到它，"大部分是干净的"没有意义。

    ⚠️ 列目录**硬失败**时按"不干净"处理（返回 False）：
    读不到内容就别发 —— 这条链路宁可少发一条，也不能把没看过的东西发出去。
    """
    from qqdrive.services import xunlei as xl

    fid = str(folder.get("id") or "")
    if not fid:
        return False
    try:
        kids = xl.list_dir(fid)
    except Exception:  # noqa: BLE001
        return False
    if not kids:                       # 空目录发出去也没意义
        return False
    return not any(is_adult(str(k.get("name") or "")) for k in kids)


#: 可用的素材源
SOURCES: tuple[str, ...] = ("quark-own", "quark", "xunlei")


def make_source(pan: str, cfg: Any, store_path: str, *,
                exclude_guild: str = "", allow_adult: bool = False,
                own_dir: str = "", own_exclude: tuple[str, ...] = ()) -> Source:
    """按网盘类型建素材源。

    | `pan` | 类 | 需要空间 |
    | --- | --- | --- |
    | `quark-own`（默认） | `QuarkOwnSource` | **否**（盘里已有，直接开链） |
    | `quark` | `QuarkSource` | 是（要转存） |
    | `xunlei` | `XunleiSource` | **否**（盘里已有，直接开链） |
    """
    key = (pan or "").strip().lower()
    if key == "quark-own":
        return QuarkOwnSource(cfg, dir_name=own_dir, allow_adult=allow_adult,
                              exclude=own_exclude)
    if key == "quark":
        return QuarkSource(cfg, store_path, exclude_guild=exclude_guild)
    if key == "xunlei":
        return XunleiSource(allow_adult=allow_adult)
    raise SourceError(f"未知素材源 {pan!r}（可选：{'/'.join(SOURCES)}）")
