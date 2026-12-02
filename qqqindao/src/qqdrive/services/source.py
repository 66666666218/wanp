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

import json
import re
import sqlite3
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from collections.abc import Iterator
from pathlib import Path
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


def accept_for_publish(title: str, *, seen: set[str], seen_d: set[str],
                       skip_keys: set[str] | None = None,
                       skip_dedupe: set[str] | None = None) -> str:
    """选材判重：**通过就把两个键登记进 seen / seen_d**，返回 ""；否则返回跳过原因。

    | 返回 | 含义 | 该计到哪个计数 |
    | --- | --- | --- |
    | `""` | 可发 | —— |
    | `"seen"` | 本批里已经取过（同键） | `skipped` |
    | `"published"` | 这些目标**已经发过**（`resource_key` 命中台账） | `skipped` |
    | `"variant"` | 本批/台账里有**同一个资源的另一种写法** | `dupe` |

    ⚠️ 为什么要有 `seen_d` / `skip_dedupe` 这第二层：
    `61.宝可梦…` 与 `B 宝可梦…`、`高性价比人生指南（最新版）` 与
    `高性价比人生指南` 的 `resource_key` **不同**，但它们是同一个资源 ——
    只按 `resource_key` 判会各发一次，读者看到重复内容。
    详见 `services/dedupe.py`（附：为什么不能用模糊相似度）。
    """
    from qqdrive.services.composer import resource_key
    from qqdrive.services.dedupe import dedupe_key

    key = resource_key(title)
    if not key or key in seen:
        return "seen"
    if skip_keys and key in skip_keys:
        return "published"

    dk = dedupe_key(title)
    if dk:
        if dk in seen_d or (skip_dedupe and dk in skip_dedupe):
            return "variant"
        seen_d.add(dk)
    seen.add(key)
    return ""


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
             skip_keys: set[str] | None = None,
             skip_dedupe: set[str] | None = None) -> list[Resource]:
        """准备至少 `need` 条可发布素材（拿不到那么多就返回已有的）。

        Args:
            skip_keys: **已经发过的** `resource_key` 集合 —— 必须跳过。
                ⚠️ 不传它的后果很实在：`pool()` 每轮是从头顺序取的，
                而发布去重是**按目标**的 —— 第一轮把前 N 条用掉后，
                第二轮取到的还是同样那几条，全被判重复，走到池子尽头就没了。
                于是"扩大取材范围"根本不产生新材料（2026-10-13 实测）。
            skip_dedupe: **已经发过的** `dedupe_key` 集合 —— 也必须跳过。
                它比 `resource_key` 更宽：`61.宝可梦…` 与 `B 宝可梦…`、
                `高性价比人生指南（最新版）` 与 `高性价比人生指南` 的
                `resource_key` 不同，但**是同一个资源**，不跳就会各发一次。
                详见 `services/dedupe.py`（为什么不用模糊相似度）。
        """


class QuarkSource(Source):
    """从采集到的**他人**分享链转存进我方夸克盘，再换成我方链。"""

    pan = "quark"

    def __init__(self, cfg: Any, store_path: str, *, exclude_guild: str = "") -> None:
        self._cfg = cfg
        self._store_path = store_path
        self._exclude = exclude_guild

    def pool(self, need: int, *, log: LogFn | None = None,
             skip_keys: set[str] | None = None,
             skip_dedupe: set[str] | None = None) -> list[Resource]:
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
        seen_d: set[str] = set()
        fails: list[str] = []
        skipped = dupe = 0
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
                why = accept_for_publish(slots.name, seen=seen, seen_d=seen_d,
                                         skip_keys=skip_keys, skip_dedupe=skip_dedupe)
                if why:
                    dupe += 1 if why == "variant" else 0
                    skipped += 0 if why == "variant" else 1
                    continue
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
    # 实测根目录里整名就是这些的（发出来等于没说是什么）：
    "国剧", "港剧", "台剧", "泰剧", "新番", "番剧", "影视", "电视剧", "资源",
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


#: 盘名里**操作提示**式的括号后缀 —— 是对读者说的操作，不是资源名的一部分。
#: 实测：`花少2七人格测试（保存后使用）`、`夸克1T空间领取（先转存再查看）`。
_OPERATIONAL_SUFFIX = re.compile(
    r"[（(\[【]\s*(保存后使用|先转存再查看|先保存再|保存后下载|持续更新|更新中|"
    r"请转存|免费自取|自取|请保存|记得保存|转存后)[^）)\]】]*[)）\]】]")

#: 盘上重名副本的尾巴：`xxx(1)` / `xxx (2)`。盘里本来就有一堆这种（实测 5 份重名目录），
#: 留着只会让读者以为是"第 2 季"。
_COPY_SUFFIX = re.compile(r"\s*[（(]\s*\d{1,2}\s*[)）]\s*$")

#: 盘主自己加的**字母分类前缀**（迅雷盘实测：`F-浮力汇总` / `W-伪装z男` / `C030-课程表`）
_CLASS_PREFIX = re.compile(r"^[A-Za-z]{1,2}\d{0,3}[-_]\s*")

#: emoji 被抠掉后留下的空壳括号（`秘密花园【😍】` → `秘密花园【】`）
_EMPTY_BRACKETS = re.compile(r"[（(\[【]\s*[)）\]】]")

#: 剥完尾巴后剩下的孤立半边括号（`…（附历年进面分数））` 尾部多一个 `）`）
_DANGLING_BRACKET = re.compile(r"[)）\]】]+$|[（(\[【]+$")

_OPEN_CHARS = "（([【"
_CLOSE_CHARS = ")）]】"


def _strip_dangling_brackets(s: str) -> str:
    """剥掉**多出来**的那半个括号，**配对的不能动**。

    ⚠️ 早期版本直接剥尾部所有右括号，结果把 `2027版 一轮复习训练（高质量）`
    剥成了 `2027版 一轮复习训练（高质量` —— 被测试抓到。
    判据是**数量差**：右括号比左括号多出来的那些才是孤立的。
    """
    for _ in range(3):
        m = _DANGLING_BRACKET.search(s)
        if not m:
            break
        opens = sum(s.count(c) for c in _OPEN_CHARS)
        closes = sum(s.count(c) for c in _CLOSE_CHARS)
        tail = m.group(0)
        if tail[0] in _CLOSE_CHARS:
            if closes <= opens:
                break
        elif opens <= closes:
            break
        s = s[:m.start()].rstrip()
    return s

#: 盘名尾巴上的 hash / 随机串（`🏠有👦👧_3659ef99a439`）—— 拼起来就是一串乱码
_HASH_TAIL = re.compile(r"[0-9a-fA-F]{8,}$")

#: 文件扩展名（目录名里带扩展名时抠掉，帖子标题不该以 `.zip` 结尾）
_EXT_SUFFIX = re.compile(r"\.(zip|rar|7z|tar|gz|pdf|doc|docx|txt|epub|mobi|mp4|mkv|avi|"
                         r"mp3|flac|jpg|jpeg|png|psd|ppt|pptx|xls|xlsx)$", re.I)

#: **整名就是一个媒介泛化词**（`视频` / `音乐` / `图片`）—— 说了等于没说，
#: 读者看不出里面是什么。注意只收**纯媒介词**，不收 `合集`/`大全` 这类
#: （`题库大全` 是真资源名，误挡的代价更大）。
_GENERIC_MEDIA = frozenset({"视频", "音频", "音乐", "图片", "文档", "文件", "照片"})

#: **导航 / 广告**类名字 —— 这类目录里装的多半是"指路到别处"的话，
#: 有些直接把微信号写进目录名（CHANGELOG 2026-10-13 16:30 记过一批）。
#: ⚠️ 发出去等于替别人散播联系方式，且**收不回来**，所以宁可少发。
_NAV_WORDS = frozenset({
    "点这里", "一下这里", "点击这里", "这里", "点我", "自取", "获取链接", "获取",
    "领取", "进群", "加群", "联系", "公告", "须知", "必看", "导航", "首页",
    "目录", "手机版", "电脑版", "使用说明", "说明", "教程", "问题", "反馈",
    "神器", "搜索", "适配", "版本", "更新",
    # 实测（2026-10-14 百度盘根目录）：`zz建目录测试B_35320`、`云一朵知识问答`。
    # ⚠️ **不要加"测试"**：`XX测试卷` / `模拟测试` 是真资源名，误挡代价更大 ——
    #    那两条靠"建目录"和"问答"就已经挡住了。
    "失效", "问答", "建目录",
})


def drive_display_name(raw: str, *, max_len: int = 34) -> str:
    """盘上目录名 → 发帖用的资源名。

    ⚠️ **这里不能用 `parse_title_slots`**。那个函数是给**频道帖子标题**
    （`【分类】资源名【规格】`）设计的槽位解析器：它按标点把标题切成若干段，
    取**第一段**当资源名。盘名不是帖子标题，实测切出来全是残的：

        花少2七人格测试（保存后使用）      → 花少
        中秋、国庆手抄报合集              → 中秋
        2026年浙江省考岗位表（附历年进面分数）→ 年浙江省考岗位表
        1-6年级上册语文生字组词课课贴       → 年级上册语文生字组词课课贴

    发出去的是**残缺标题** —— 读者看不出是什么，直接压低存活率（2026-10-13 实测
    1290 条可用素材里，标题被切短的占一大半）。盘名要的是**清洗**而不是**切分**：
    去掉操作提示与副本标记，其余整段保留。
    """
    from qqdrive.services.format_analysis import _EMOJI_RE

    s = clean_drive_name(raw or "")
    s = _EMOJI_RE.sub("", s).strip()
    # 迅雷盘里的目录名带**字母分类前缀**（`F-浮力汇总` / `W-伪装z男` / `C030-课程表`），
    # 那是盘主的索引记号，不是资源名的一部分。
    s = _CLASS_PREFIX.sub("", s).strip()
    s = _EXT_SUFFIX.sub("", s).strip()
    # 循环剥：目录名里可能叠了好几层尾巴（`xxx（保存后使用）(1)`）
    for _ in range(3):
        before = s
        s = _OPERATIONAL_SUFFIX.sub("", s).strip()
        s = _COPY_SUFFIX.sub("", s).strip()
        # emoji 被抠掉后可能留下空壳括号（`秘密花园【😍】` → `秘密花园【】`），
        # 以及剥完尾巴后剩下的孤立半边括号（`…（附历年进面分数））`）。
        s = _EMPTY_BRACKETS.sub("", s).strip()
        s = _strip_dangling_brackets(s).strip()
        if s == before:
            break
    s = s.strip(" \t·、,，.。!！-_")
    if len(s) > max_len:
        s = s[:max_len].rstrip(" \t·、,，.。")
    return s


#: 规格词 —— 盘名不再走槽位解析后会丢掉这些信息，而规格是帖子的卖点（`4K` 尤其）。
#: 建链失败里属于「**我们自己没配好**」的特征词（配置 / 凭据 / 空间），
#: 它们跟"平台在压我们"是**两回事**，混在一个总数里就会误判。
#:
#: ⚠️ 2026-10-15 的真实事故：迅雷 `PAN_INTRO_XUNLEI_DIR` 留空 ⇒ 一整圈素材
#:    **783 次**「简介取不到，本次不建链」。当时日志只打明细、不打原因汇总，
#:    一大片 ⚠️ 又恰好出现在白天轮次 ⇒ 被读成"白天账号级限流"，
#:    据此把频率一改再改，真正的根因（一个空配置）却一直没被发现。
#:    所以这里必须把配置类原因**单独标出来**。
_SELF_FAULT_HINTS = ("简介", "Cookie 失效", "登录", "凭据", "未配置", "空间不足",
                     "配额", "不可用")

#: 同一类失败最多打几条明细 —— 再多就只进汇总，否则 783 行 ⚠️ 会把别的信息全淹掉。
_FAIL_DETAIL_MAX = 5


def _note_fail(causes: dict[str, int], reason: str) -> int:
    """记一次建链失败，返回**记之前**已有几条（调用方据此决定要不要打明细）。"""
    key = (reason or "未知原因").strip()[:60] or "未知原因"
    had = causes.get(key, 0)
    causes[key] = had + 1
    return had


def _log_failures(log: LogFn, causes: dict[str, int], *, top: int = 3) -> None:
    """按**原因**汇总建链失败 —— 光报一个总数会误导。

    见 `_SELF_FAULT_HINTS` 上的事故记录：总数掩盖原因，是这次误判的直接原因。
    """
    if not causes:
        return
    total = sum(causes.values())
    log(f"   （建链失败 {total} 个）")
    for reason, n in sorted(causes.items(), key=lambda kv: -kv[1])[:top]:
        mine = any(h in reason for h in _SELF_FAULT_HINTS)
        tag = "🔥 我方配置/凭据" if mine else "· 平台侧"
        log(f"      {tag}｜{n}× {reason[:44]}")
    if any(any(h in r for h in _SELF_FAULT_HINTS) for r in causes):
        log("      ⚠️ 标 🔥 的是**我们自己没配好**（改配置就能好），"
            "不是限流 —— 别拿它去调频率")


_SPEC_RE = re.compile(r"(4K|8K|2160[Pp]|1080[Pp]|720[Pp]|HDR10\+|HDR|杜比视界|杜比|"
                      r"REMUX|原盘|国语|粤语|中字|无字|特效字幕)", re.I)


def _specs_of(name: str) -> tuple[str, ...]:
    """从盘名里抠规格词。只认确定的关键词，不做猜测。"""
    seen: set[str] = set()
    out: list[str] = []
    for m in _SPEC_RE.finditer(name or ""):
        s = m.group(1).upper()
        if s not in seen:
            seen.add(s)
            out.append(s)
    return tuple(out)


def has_subject(title: str, *, min_len: int = 2) -> bool:
    """名字里有没有"主体"—— 也就是**去掉数字和标点后**还剩得下东西。

    为什么需要它（2026-10-14 实测）：根目录翻页后冒出 **10000+ 条**，
    其中 **44%** 是纯编号，长这样：

    | 名字 | 去掉数字/标点后 | 判 |
    | --- | --- | --- |
    | `1-100` / `101-200` / `01.2(31).23` | （空） | ❌ 挡 |
    | `01(16).1月` / `2003年` | `月` / `年` | ❌ 挡（只剩 1 个字） |
    | `高数基础01` / `蜘蛛侠 英雄归来` | `高数基础` / … | ✅ 留 |
    | `3DMAX 2024` / `Folia-major` / `mycomic` | `dmax` / `foliamajor` / `mycomic` | ✅ 留 |

    单独发一条叫「1-100」或「2003年」的帖子，读者看不出是什么 ——
    那正是"放宽分集去重"之后必须同时加上的一道闸门，否则池子涨 3 倍
    涨的全是垃圾。

    ⚠️ 阈值 2 是实测定的：1 会把 `2003年` 这类放进来的同时
    也把 `外刊`（2 字，有意义）挡掉；3 会误伤 `Folia` 这种短名。
    ⚠️ 已知的漏网：`Week03(42)`（去掉数字后 `week` = 4 个字符，会放行）。
    """
    import re

    if not title:
        return False
    core = re.sub(r"[\d\s\-_·、，,。.：:；;！!？?（）()【】\[\]《》「」|/\\]+", "", title)
    return len(core) >= min_len


def is_noise_name(name: str) -> bool:
    """清洗后的名字还是不是"不知道在说什么"。

    `looks_like_resource()` 挡的是**原始目录名**里像脚手架的那些，
    但有一类要**清洗后**才看得出来：

    · 整名就是一个题材词（`视频` / `英剧` / `国剧` / `月新番`）——
      `clean_drive_name` 定的是"全是题材词时原样返回"，于是原样发出去了；
    · 导航/广告词（`点这里` / `一下这里` / `目录` / `手机版`）；
    · 被打了码的名字（`那****` / `美****`）—— 连资源名都没有，发了没人看得懂。

    保守：只挡**确定的**，不做"看起来不像资源名"的猜测。
    """
    s = (name or "").strip()
    if len(s) < 2:
        return True
    bare = re.sub(r"[\s·、,，.。!！\-_*#]", "", s)
    if len(bare) < 2:
        return True
    if not any(ch.isalnum() for ch in bare):
        return True
    if bare in _GENRE_WORDS or bare in _GENERIC_MEDIA:
        return True
    if any(w in bare for w in _NAV_WORDS):
        return True
    # 尾巴上一串十六进制 hash（`…_3659ef99a439`）—— 拼出来是乱码，没人看得懂
    if _HASH_TAIL.search(bare):
        return True
    return False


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

    def __init__(self, cfg: Any, *, cookie: str = "", dir_name: str = "",
                 allow_adult: bool = False,
                 exclude: tuple[str, ...] = ()) -> None:
        # ⚠️ `cookie` 显式传入优先 —— 多账号时每个号是**各自的** QuarkDrive，
        # 不能共用 cfg 里那一个（否则"多账号"只是同一个号跑 N 遍）。
        self._cfg = cfg
        self._cookie = (cookie or "").strip() or (getattr(cfg, "quark", None).cookie
                                                  if cfg is not None else "")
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
        """产出候选条目：根目录（**翻页全量**）的非容器项 + 各容器下的一层子项。

        ⚠️ 2026-10-14 实测：根目录有 **10000+ 条**，而这里原先只取第 1 页
        （200 条）—— 也就是说 **98% 的内容从来没被取材过**。改成 `list_dir_all()`。

        ⚠️ 但全量翻页 ≈ 50 页 ≈ 40 秒，而一轮投放会多次调用本方法
        （聚合源每个组合转好几圈），每轮重翻会把它拖到几十分钟。
        所以清单**落盘缓存** `data/quark_inventory_<账号>.json`（TTL 6 小时）。
        """
        if self._dir:
            fid = quark.find_existing(self._dir)
            if not fid:
                raise SourceError(f"夸克盘里找不到目录「{self._dir}」")
            yield from quark.list_dir_all(fid)
            return
        yield from self._inventory(quark, log)

    # --- 盘上清单（带缓存）---

    @staticmethod
    def _inv_path(cookie: str) -> Path:
        """缓存路径按账号分开 —— 多账号时各自的盘不一样，不能共用一份。"""
        import hashlib

        tag = hashlib.md5((cookie or "").encode("utf-8")).hexdigest()[:8]
        return Path("data") / f"quark_inventory_{tag}.json"

    def _inventory(self, quark, log: LogFn) -> list[dict[str, Any]]:
        """根目录全量 + 各容器一层；缓存命中就直接读盘。"""
        import json

        paged = getattr(quark, "list_dir_all", None)
        if paged is None:
            # 客户端没有翻页能力（测试替身）—— 退回单页，且**绝不落缓存**：
            # 拿假数据写进 data/ 会污染真实清单。
            return self._build_inventory(lambda fid: quark.list_dir(fid, size=200),
                                         log, paged=False)

        p = self._inv_path(self._cookie)
        if p.exists():
            try:
                blob = json.loads(p.read_text(encoding="utf-8"))
                age = time.time() - float(blob.get("built_at") or 0)
                if age < INVENTORY_TTL and isinstance(blob.get("items"), list):
                    log(f"   清单缓存命中 {len(blob['items'])} 项"
                        f"（{int(age / 60)} 分钟前建的）")
                    return blob["items"]
            except (ValueError, OSError, TypeError):
                pass  # 缓存坏了就重建，不该因此取不到素材

        log("   清单缓存过期/不存在，全量翻页重建（约 40 秒）…")
        items = self._build_inventory(paged, log, paged=True)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"built_at": time.time(), "items": items},
                                    ensure_ascii=False), encoding="utf-8")
        except OSError as exc:
            log(f"   （清单缓存写不进去：{exc}；不影响本轮）")
        return items

    def _build_inventory(self, list_fn, log: LogFn, *, paged: bool) -> list[dict[str, Any]]:
        """按给定的列目录函数拼清单：根目录非容器项 + 各容器一层子项。"""
        root = list_fn("0")
        log(f"   我方夸克盘根目录 {len(root)} 项" + ("（翻页全量）" if paged else ""))
        items: list[dict[str, Any]] = []
        containers = 0
        for item in root:
            name = str(item.get("file_name") or "")
            if self._excluded(name):
                continue
            if not self._is_container(name):
                items.append(_slim(item))
                continue
            # 容器：下探一层。**不把容器本身当资源**。
            containers += 1
            try:
                for sub in list_fn(str(item.get("fid") or "")):
                    if not self._excluded(str(sub.get("file_name") or "")):
                        items.append(_slim(sub))
            except Exception as exc:  # noqa: BLE001 - 一个容器列不动不该毁掉整批
                log(f"   ⚠️ 列「{name[:16]}」失败：{str(exc)[:40]}")
        log(f"   （下探了 {containers} 个容器目录，清单共 {len(items)} 项）")
        return items

    def pool(self, need: int, *, log: LogFn | None = None,
             skip_keys: set[str] | None = None,
             skip_dedupe: set[str] | None = None) -> list[Resource]:
        from qqdrive.services.quark import QuarkDrive, QuarkError

        log = log or (lambda _m: None)
        if not self._cookie:
            raise SourceError("未配置夸克 cookie（config/accounts.json 或 QUARK_COOKIE）")

        quark = QuarkDrive(self._cookie)

        # --- Layer 2 清理客户端（dry-run 默认只记录）---
        # 客户端的简介目录按 env 现取、且缓存，整轮 pool 复用一份。
        clean_client = None
        dry_run = True
        try:
            from qqdrive.services.clean_intro import clean_and_intro, make_clean_client
            dry_run = bool(self._cfg.publish.clean_dry_run)
            clean_client = make_clean_client("quark", quark=quark)
        except Exception:                                   # noqa: BLE001
            clean_client = None

        out: list[Resource] = []
        seen: set[str] = set()
        seen_d: set[str] = set()
        skipped = adult = excluded = failed = dupe = 0
        causes: dict[str, int] = {}
        # ⚠️ 我们自己的简介目录不是资源（`监控简介` 能过 looks_like_resource，
        #    2026-10-16 实测三个盘都有这个潜伏 bug）。
        intro_dir = _intro_dir_name("quark")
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
                if intro_dir and name == intro_dir:
                    skipped += 1
                    continue
                if not self._allow_adult and is_adult(name):
                    adult += 1
                    continue
                # ⚠️ 这里也要把 allow_adult 传下去 —— 否则 `--allow-adult` 只过了
                #    上面那关，又在这里被同一条规则挡回去（实测被测试抓到）。
                if not looks_like_resource(name, allow_adult=self._allow_adult):
                    skipped += 1
                    continue
                # ⚠️ 盘名走 `drive_display_name`（**清洗不切分**），不是槽位解析器：
                #    后者会把它切成残段（『中秋、国庆手抄报合集』→『中秋』）。
                #    `origin` 留原名 —— 出了事要能回到盘上那一条。
                title = drive_display_name(name)
                if is_noise_name(title) or title in _SKIP_EXACT or not has_subject(title):
                    skipped += 1
                    continue
                why = accept_for_publish(title, seen=seen, seen_d=seen_d,
                                         skip_keys=skip_keys, skip_dedupe=skip_dedupe)
                if why == "variant":
                    dupe += 1
                    continue
                if why:
                    skipped += 1
                    continue
                try:
                    # --- Layer 2：建链前先清引流 + 写简介（dry-run 默认只记录）---
                    if clean_client is not None:
                        try:
                            rep = clean_and_intro(kid, client=clean_client,
                                                  dry_run=dry_run, log=log)
                            for a in rep.actions:
                                log(f"   [clean] {a}")
                        except Exception as exc:               # noqa: BLE001
                            log(f"   ⚠️ 清理目录失败（不影响发帖）: {str(exc)[:60]}")
                    sid = quark.create_share([kid], title)
                    url, pwd = quark.share_password(sid)
                except QuarkError as exc:
                    failed += 1
                    had = _note_fail(causes, str(exc))
                    if had < _FAIL_DETAIL_MAX:
                        log(f"   ⚠️ 建链失败 {title[:18]}: {str(exc)[:50]}")
                    continue
                out.append(Resource(title, url, pwd, _specs_of(title), "", "",
                                    origin=name))
        finally:
            quark.close()
        if dupe:
            log(f"   （跳过 {dupe} 个与已选资源**同名异写**的：编号/日期/版本前缀不同）")
        if skipped:
            log(f"   （跳过 {skipped} 个不像资源的条目）")
        if adult:
            log(f"   （跳过 {adult} 个含成人标记的；要发得加 --allow-adult）")
        if excluded:
            log(f"   （按排除名单跳过 {excluded} 个）")
        _log_failures(log, causes)
        return out


class XunleiSource(Source):
    """从**我方**迅雷盘里已有的资源直接开链（不转存）。"""

    pan = "xunlei"

    def __init__(self, *, allow_adult: bool = False, cookie: str = "") -> None:
        self._allow_adult = allow_adult
        # 多账号：指定账号的凭据。**空 = 退回 redian 自己的那一份**（向后兼容）。
        self._cookie = (cookie or "").strip()

    def _cred(self) -> dict | None:
        """把 `cookie` 字段解析成迅雷凭据 dict（多账号时由账号池传入）。

        迅雷的凭据是**三件套**（`refresh_token` / `client_id` / `device_id`，
        与 captcha 绑定），所以账号池里存的是 JSON；裸字符串则当作 refresh_token。
        """
        raw = self._cookie
        if not raw:
            return None
        if raw.startswith("{"):
            try:
                return dict(json.loads(raw))
            except ValueError:
                return None
        return {"refresh_token": raw}

    def pool(self, need: int, *, log: LogFn | None = None,
             skip_keys: set[str] | None = None,
             skip_dedupe: set[str] | None = None) -> list[Resource]:
        from qqdrive.services import xunlei as xl

        log = log or (lambda _m: None)
        ok, why = xl.available()
        if not ok:
            raise SourceError(why)
        # 多账号：整批取材都走**这一个号**的凭据（含 refresh_token 轮换的正确写回）
        with xl.using_account(self._cred()):
            return self._collect(need, log=log, skip_keys=skip_keys,
                                 skip_dedupe=skip_dedupe)

    def _collect(self, need: int, *, log: LogFn | None = None,
                 skip_keys: set[str] | None = None,
                 skip_dedupe: set[str] | None = None) -> list[Resource]:
        from qqdrive.services import xunlei as xl

        out: list[Resource] = []
        seen: set[str] = set()
        seen_d: set[str] = set()
        skipped = adult = dirty = dupe = 0
        causes: dict[str, int] = {}
        # ⚠️ 我们自己的简介目录不是资源（`监控简介` 能过 looks_like_resource）。
        intro_dir = _intro_dir_name("xunlei")
        for cand in xl.list_candidates(limit=max(need * 8, 120)):
            if len(out) >= need:
                break
            raw = str(cand.get("name") or "")
            if str(cand.get("kind")) != "drive#folder":
                continue
            if intro_dir and raw == intro_dir:
                skipped += 1
                continue
            if not looks_like_resource(raw, allow_adult=self._allow_adult):
                if not self._allow_adult and is_adult(raw):
                    adult += 1
                else:
                    skipped += 1
                continue
            # ⚠️ 与夸克侧同一条：盘名走 `drive_display_name`（**清洗不切分**），
            #    槽位解析器会把 `W-伪装z男（更至24…` 这类切成残段。
            title = drive_display_name(raw)
            if is_noise_name(title) or title in _SKIP_EXACT or not has_subject(title):
                skipped += 1
                continue
            why = accept_for_publish(title, seen=seen, seen_d=seen_d,
                                     skip_keys=skip_keys, skip_dedupe=skip_dedupe)
            if why == "variant":
                dupe += 1
                continue
            if why:
                skipped += 1
                continue
            # ⚠️ **目录名干净不代表内容干净**（实测踩过）：`最新漫剧分享（ai漫剧）`
            #    这名字人畜无害，里面却是 8 个分集、其中一个叫 `4.浮力汇总（🥩🚗）`；
            #    `旭旭男频最🔥` 64 个子项里 17 个是 BL 分集。只按目录名挡，
            #    等于把成人内容原样发给读者。所以**必须下探一层看子项名**。
            if not self._allow_adult and not _content_clean(cand):
                dirty += 1
                continue
            r = xl.share_item(cand)
            if not r.ok:
                had = _note_fail(causes, r.reason)
                if had < _FAIL_DETAIL_MAX:
                    log(f"   ⚠️ 建链失败 {raw[:20]}: {r.reason[:50]}")
                continue
            out.append(Resource(title, r.share_url, r.code, _specs_of(title), "", "",
                                origin=raw))
        if dupe:
            log(f"   （跳过 {dupe} 个与已选资源**同名异写**的：编号/日期/版本前缀不同）")
        if skipped:
            log(f"   （跳过 {skipped} 个非资源目录：索引/教程/广告/客服）")
        if adult:
            log(f"   （跳过 {adult} 个含成人标记的目录；要发得加 --allow-adult）")
        if dirty:
            log(f"   （跳过 {dirty} 个**内容**含成人标记的目录；要发得加 --allow-adult）")
        _log_failures(log, causes)
        return out


def _intro_dir_name(pan: str) -> str:
    """我们自己的简介目录名（`PAN_INTRO_<PAN>_DIR`）。

    ⚠️ 它**不是资源**，反而恰恰是最不能当资源发出去的东西 ——
    把自己的简介/宣传图当资源发，帖子内容就变成了广告。
    三个盘都栽过这个潜伏 bug：`监控简介` 能通过 `looks_like_resource`，
    夸克/迅雷把它当候选目录、百度还会下探出里面的简介文件
    （2026-10-16 测试里实测抓到：`简介.doc` 被选中建链）。
    之前没发生只是还没被轮到，不是不会发生。
    """
    from qqdrive.core.config import _env_str
    try:
        return (_env_str(f"PAN_INTRO_{pan.upper()}_DIR", "") or "").strip()
    except Exception:  # noqa: BLE001 - 配置读失败就当没配，不挡取材
        return ""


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


class BaiduOwnSource(Source):
    """从**我方**百度盘里已有的资源直接开链（不转存）。

    与 `QuarkOwnSource` 完全对称：**转存要空间，建分享链不要**。
    客户端复用 redian 的 `BaiduPanClient`（协议已实测打通），
    这里只补一个"对盘内已有路径建链"的动作 —— 见 `services/baidu.py`。

    `cookie` 是**必传**的：多账号时每个号一个实例，各建各的链。
    """

    pan = "baidu-own"

    #: 根目录里这些是**容器**（下探一层），不是资源本身。
    #: ⚠️ 实测（2026-10-14）：百度盘的**真资源都在转存目录里**
    #:   （`redian百度转存` / `来自AI` / `来自资源批量转存`），
    #:   把它们当资源发 = 发出去一个叫「redian百度转存」的目录，读者不知道是什么。
    #:   所以判据用「**包含**」而不是前缀 —— `redian百度转存` 不以"转存"开头。
    CONTAINERS = ("我的资源", "我的分享", "我的应用数据",
                  "来自", "转存", "监控简介")

    def __init__(self, *, cookie: str = "", allow_adult: bool = False,
                 exclude: tuple[str, ...] = ()) -> None:
        self._cookie = (cookie or "").strip()
        self._allow_adult = allow_adult
        self._exclude = DEFAULT_OWN_EXCLUDE + tuple(exclude or ())

    def _excluded(self, name: str) -> bool:
        return any(x and x in name for x in self._exclude)

    def pool(self, need: int, *, log: LogFn | None = None,
             skip_keys: set[str] | None = None,
             skip_dedupe: set[str] | None = None) -> list[Resource]:
        from qqdrive.services import baidu

        log = log or (lambda _m: None)
        if not self._cookie:
            raise SourceError("未配置百度 cookie（config/accounts.json 的 baidu 段）")

        client = baidu.BaiduOwnClient(self._cookie)

        # --- Layer 2 清理客户端（dry-run 默认只记录）---
        clean_client = None
        dry_run = True
        try:
            from qqdrive.core.config import _env_bool
            from qqdrive.services.clean_intro import clean_and_intro, make_clean_client
            dry_run = _env_bool("PUBLISH_CLEAN_DRYRUN", True)
            clean_client = make_clean_client("baidu", baidu=client)
        except Exception:                                   # noqa: BLE001
            clean_client = None

        out: list[Resource] = []
        seen: set[str] = set()
        seen_d: set[str] = set()
        skipped = adult = failed = dupe = 0
        causes: dict[str, int] = {}
        # ⚠️ 简介目录及其内容都不是资源：`监控简介` 能过 looks_like_resource，
        #    而它又在 CONTAINERS 里会被下探一层 ⇒ 里面的简介文件也会成为候选
        #    （2026-10-16 测试实测抓到 `简介.doc` 被选中建链）。
        intro_prefix = ""
        if clean_client is not None:
            try:
                intro_prefix = clean_client.intro_dir_path or ""
            except Exception:                           # noqa: BLE001
                intro_prefix = ""
        try:
            for item in self._iter_items(client, log):
                if len(out) >= need:
                    break
                name = str(item.get("server_filename") or "")
                path = str(item.get("path") or "")
                if not name or not path:
                    continue
                if intro_prefix and (path == intro_prefix
                                     or path.startswith(intro_prefix.rstrip("/") + "/")):
                    skipped += 1
                    continue
                if self._excluded(name):
                    skipped += 1
                    continue
                if not self._allow_adult and is_adult(name):
                    adult += 1
                    continue
                if not looks_like_resource(name, allow_adult=self._allow_adult):
                    skipped += 1
                    continue
                title = drive_display_name(name)
                if is_noise_name(title) or title in _SKIP_EXACT or not has_subject(title):
                    skipped += 1
                    continue
                why = accept_for_publish(title, seen=seen, seen_d=seen_d,
                                         skip_keys=skip_keys, skip_dedupe=skip_dedupe)
                if why == "variant":
                    dupe += 1
                    continue
                if why:
                    skipped += 1
                    continue
                try:
                    # --- Layer 2：建链前先清引流 + 写简介（dry-run 默认只记录）---
                    if clean_client is not None:
                        try:
                            rep = clean_and_intro(path, client=clean_client,
                                                  dry_run=dry_run, log=log)
                            for a in rep.actions:
                                log(f"   [clean] {a}")
                        except Exception as exc:               # noqa: BLE001
                            log(f"   ⚠️ 清理目录失败（不影响发帖）: {str(exc)[:60]}")
                    # ★ 百度「加简介」的正解（2026-10-16 定案）：
                    #   盘内复制这条路是死的（`opera=copy` 路由 errno=2，
                    #   2026-10-10 redian 实测 6 种参数形态全挂、自转存也被挡），
                    #   所以简介**不复制进目录**，而是在建链这一步并进
                    #   `share/pset` 的 path_list —— 分享是快照，建完再补补不进去。
                    #   （混合 path_list「资源目录 + 4 个简介文件」已实测：
                    #    建链 errno=0，分享页元数据确认 5 项全在内。）
                    share_list = [path]
                    if clean_client is not None:
                        try:
                            extra = [str(i.get("fid") or "") for i in
                                     clean_client.intro_items
                                     if str(i.get("fid") or "")]
                            if extra:
                                share_list += extra
                                log(f"   [clean] {len(extra)} 个简介已并进分享"
                                    f"（百度不走盘内复制）")
                        except Exception as exc:               # noqa: BLE001
                            log(f"   ⚠️ 取简介失败，本条分享不带简介: {str(exc)[:50]}")
                    url, pwd = client.share_paths(share_list)
                except baidu.BaiduAuthError as exc:
                    # 登录态失效是**整个号**的事，继续拿它试只会一路失败
                    log(f"   ⛔ 百度登录态失效：{str(exc)[:60]}")
                    raise SourceError(str(exc)) from exc
                except baidu.BaiduError as exc:
                    failed += 1
                    had = _note_fail(causes, str(exc))
                    if had < _FAIL_DETAIL_MAX:
                        log(f"   ⚠️ 建链失败 {title[:18]}: {str(exc)[:50]}")
                    continue
                out.append(Resource(title, url, pwd, _specs_of(title), "", "",
                                    origin=name))
        finally:
            client.close()
        if dupe:
            log(f"   （跳过 {dupe} 个与已选资源**同名异写**的：编号/日期/版本前缀不同）")
        if skipped:
            log(f"   （跳过 {skipped} 个不像资源的条目）")
        if adult:
            log(f"   （跳过 {adult} 个含成人标记的）")
        _log_failures(log, causes)
        return out

    def _iter_items(self, client: Any, log: LogFn) -> Iterator[dict[str, Any]]:
        """根目录的非容器项 + 各容器下的一层子项（与夸克侧同一条取材口径）。"""
        from qqdrive.services import baidu

        try:
            root = client.list_dir("/")
        except baidu.BaiduError as exc:
            raise SourceError(str(exc)) from exc
        log(f"   我方百度盘根目录 {len(root)} 项")
        for item in root:
            if self._excluded(str(item.get("server_filename") or "")):
                continue
            if not item.get("isdir"):
                yield item
                continue
            if not any(c in str(item.get("server_filename") or "")
                       for c in self.CONTAINERS):
                # 不是已知容器的目录，当资源发（百度盘里资源多以目录为单位）
                yield item
                continue
            try:
                for sub in client.list_dir(str(item.get("path") or "")):
                    if not self._excluded(str(sub.get("server_filename") or "")):
                        yield sub
            except baidu.BaiduError as exc:
                log(f"   ⚠️ 列「{str(item.get('server_filename'))[:16]}」失败：{str(exc)[:40]}")


#: 盘上清单缓存的有效期（秒）。
#: 权衡：盘里的东西一天内不会大变，但**删过副本之后**会变 —— 6 小时足够，
#: 且 `tools/plan_dedupe_delete.py` 之类手工跑的脚本会自己删缓存重建。
INVENTORY_TTL = 6 * 3600

#: 清单缓存只留这几个字段 —— 实测全字段存下来是 **14 MB**（10934 项 × 一堆
#: 用不上的缩略图/标签字段），每次读写都拖一轮；瘦身到 4 个字段后不到 1 MB。
_INVENTORY_FIELDS = ("fid", "file_name", "size", "file_type")


def _slim(item: dict[str, Any]) -> dict[str, Any]:
    """只留清单真正用得上的字段。"""
    return {k: item.get(k) for k in _INVENTORY_FIELDS}

#: 可用的素材源
SOURCES: tuple[str, ...] = ("quark-own", "quark", "xunlei", "baidu-own")


def make_source(pan: str, cfg: Any, store_path: str, *,
                exclude_guild: str = "", allow_adult: bool = False,
                own_dir: str = "", own_exclude: tuple[str, ...] = (),
                cookie: str = "") -> Source:
    """按网盘类型建素材源。

    | `pan` | 类 | 需要空间 |
    | --- | --- | --- |
    | `quark-own`（默认） | `QuarkOwnSource` | **否**（盘里已有，直接开链） |
    | `quark` | `QuarkSource` | 是（要转存） |
    | `xunlei` | `XunleiSource` | **否**（盘里已有，直接开链） |
    | `baidu-own` | `BaiduOwnSource` | **否**（盘里已有，直接开链） |

    `cookie` 显式传入时优先（多账号；不传则走 cfg 里的单账号）。
    """
    key = (pan or "").strip().lower()
    if key == "quark-own":
        return QuarkOwnSource(cfg, cookie=cookie, dir_name=own_dir,
                              allow_adult=allow_adult, exclude=own_exclude)
    if key == "quark":
        return QuarkSource(cfg, store_path, exclude_guild=exclude_guild)
    if key == "xunlei":
        return XunleiSource(allow_adult=allow_adult, cookie=cookie)
    if key == "baidu-own":
        return BaiduOwnSource(cookie=cookie, allow_adult=allow_adult,
                              exclude=own_exclude)
    raise SourceError(f"未知素材源 {pan!r}（可选：{'/'.join(SOURCES)}）")
