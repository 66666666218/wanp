"""发帖形式分析：从真实帖子里提炼"大家都在用的模板"。

## 为什么用「作者数」而不是「点赞数」排序

实测（2026-10-11）：**平台不给我们热度数据** ——
`totalPrefer` 是空对象、`feed.commentCount` 被标为「不透传」、
`attachInfo` 里那个数字是固定常数（抽样 8 条全是 22）。

所以"哪种形式最吸引人"**无法用互动数据回答**。本模块改用**观察法**：

    一个形式被**大量不同作者**反复使用 ⇒ 它经过市场验证

用**作者数**而不是帖子数，是因为后者会被"一个人批量刷帖"污染 ——
实测有的频道 Top1 作者一人贡献了 83% 的帖子。

## 输出是什么

    PostForm  —— 一种形式：描述、多少作者在用、带链接比例、样例
    Template  —— 从同形式标题里**泛化**出的模板（资源名 → {资源名}）

两者都按 `authors` 降序 —— 排最前面的就是"这个频道被验证过的主流形式"。
"""

from __future__ import annotations

import collections
import re
from dataclasses import dataclass, field
from typing import Any

from qqdrive.analyzer.kouling import ASCII_TOKEN_RE, CJK_LEAD_MARKERS
from qqdrive.models.entities import Feed
from qqdrive.store.repository import Store

# --- 提取用的正则 ---

_EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F000-\U0001F2FF"
    "⬀-⯿️⃣]+"
)
_TOPIC_RE = re.compile(r"#[^\s#]{1,20}")
_BRACKETS = (("《", "》"), ("【", "】"), ("「", "」"), ("[", "]"), ("（", "("))

#: 只有这些括号在**开头**时才表示"分类标签"。
#: ⚠️ `《》` **不在其列** —— 它是书名/片名，即**资源名本身**。
#: 实测踩过：把《给你梦想》当分类吃掉后，资源名被误判成「韩语」。
_CATEGORY_BRACKETS = (("【", "】"), ("［", "］"), ("[", "]"), ("<", ">"))
_CJK_RUN_RE = re.compile(r"[一-鿿]{2,}")
_NUM_RE = re.compile(r"\d+")

#: 标题里出现这些词 = 在标规格
_SPEC_WORDS = ("4K", "1080P", "HDR", "DV", "高码", "蓝光", "国语", "中字", "内封", "内嵌",
               "双语", "全集", "完结", "更新", "高清", "超清", "杜比")


@dataclass(slots=True)
class Template:
    """从一组标题泛化出的模板。"""

    pattern: str            # 如 `【{分类}】{资源名} 4K 全{N}集`
    count: int              # 命中条数
    examples: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"pattern": self.pattern, "count": self.count,
                "examples": self.examples[:3]}


@dataclass(slots=True)
class PostForm:
    """一种发帖形式。"""

    key: str
    name: str
    posts: int = 0
    authors: int = 0            # ★ 排序主键：多少**不同作者**在用
    with_link: int = 0
    with_image: int = 0
    avg_title_len: float = 0.0
    templates: list[Template] = field(default_factory=list)
    examples: list[dict[str, str]] = field(default_factory=list)

    @property
    def link_ratio(self) -> float:
        return self.with_link / self.posts if self.posts else 0.0

    @property
    def image_ratio(self) -> float:
        return self.with_image / self.posts if self.posts else 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key, "name": self.name,
            "posts": self.posts, "authors": self.authors,
            "with_link": self.with_link, "link_ratio": round(self.link_ratio, 3),
            "with_image": self.with_image, "image_ratio": round(self.image_ratio, 3),
            "avg_title_len": round(self.avg_title_len, 1),
            "templates": [t.as_dict() for t in self.templates[:5]],
            "examples": self.examples[:3],
        }


@dataclass(slots=True)
class FormatReport:
    """一个频道的发帖形式画像。"""

    guild_id: str
    guild_name: str = ""
    feeds: int = 0
    authors: int = 0
    forms: list[PostForm] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "guild_id": self.guild_id, "guild_name": self.guild_name,
            "feeds": self.feeds, "authors": self.authors,
            "forms": [f.as_dict() for f in self.forms],
            "notes": self.notes,
        }


# --- 形式判定 ---

def _title_shape(title: str) -> str:
    """标题的整体形状（去掉具体内容）。"""
    t = _EMOJI_RE.sub("", title).strip()
    if not t:
        return "无标题"
    for left, right in _BRACKETS:
        if t.startswith(left):
            return f"{left}开头"
    if _TOPIC_RE.search(t):
        return "带话题"
    if re.search(r"[（(]\d{4}[)）]", t):
        return "含年份"
    return "纯文本"


def _body_shape(content: str) -> str:
    """正文形状。"""
    t = (content or "").strip()
    if not t:
        return "无正文"
    lines = [x for x in t.split("\n") if x.strip()]
    if len(t) <= 40 and len(lines) <= 1:
        return "一句话"
    if len(lines) >= 3:
        return "分段"
    return "短段落"


def _link_pos(feed_id: str, kind_map: dict[str, set[str]]) -> str:
    kinds = kind_map.get(feed_id, set())
    if not kinds:
        return "无线索"
    if "comment_kouling" in kinds:
        return "评论里"
    return "正文里"


def form_key(feed: Feed, kinds: set[str], use_topic: bool) -> tuple[str, str]:
    """给一条帖子定形式。返回 (key, 人话名)。"""
    ts = _title_shape(feed.title)
    bs = _body_shape(feed.content)
    lp = _link_pos(feed.feed_id, {feed.feed_id: kinds})
    img = "带图" if feed.images else "无图"
    seg = f"长贴" if feed.feed_type == 2 else "短贴"
    key = f"{ts}|{bs}|{lp}|{img}|{seg}"
    name = f"{ts} + {bs} + {lp} + {img} + {seg}"
    del use_topic
    return key, name


# --- 模板泛化 ---

def mask_kouling(text: str) -> str:
    """把口令替换成 `{口令}` 占位 —— 模板里不该出现具体口令。

    口令是**每条帖子各不相同的**，留在模板里会让"同一个模板"被拆成无数条，
    统计就失效了（实测：60 条帖子的模板全是 ×1，毫无信息量）。
    """
    t = re.sub(r"/~[A-Za-z0-9]{6,16}~:?/?", "{口令}", text or "")
    # 中文口令：引导词 + 可选标点/箭头 + 那串汉字
    for lead in CJK_LEAD_MARKERS:
        t = re.sub(re.escape(lead) + r"\s*[：:，,、]*\s*[一-鿿]{6,20}",
                   f"{lead}{{口令}}", t)
    return t


def generalize_title(title: str) -> str:
    """把标题泛化成模板：资源名 → {资源名}，数字 → {N}，口令 → {口令}，去 emoji。

    只做保守替换 —— 宁可模板留得多一点，也不要把有区分度的信息糊掉。
    """
    t = _EMOJI_RE.sub("", title or "").strip()
    t = mask_kouling(t)
    t = re.sub(r"\s+", " ", t)
    if not t:
        return ""
    # 括号前后加空格，便于按词处理
    for left, right in _BRACKETS:
        t = t.replace(left, f" {left}").replace(right, f"{right} ")
    parts = t.split(" ")
    spec_like = {w.upper() for w in _SPEC_WORDS}
    out: list[str] = []
    for p in parts:
        if not p:
            continue
        core = p.strip("".join(l + r for l, r in _BRACKETS))
        if core and core.upper() in spec_like:
            out.append(p)                       # 规格词原样保留
        elif len(_CJK_RUN_RE.findall(core)) >= 1 and len(core) >= 2:
            out.append(_NUM_RE.sub("{N}", p))   # 有中文 → 当资源名
        else:
            out.append(p)
    s = " ".join(out).strip()
    return _NUM_RE.sub("{N}", s)


# --- 主流程 ---

def analyze_formats(store: Store, guild_id: str, *,
                    min_authors: int = 1) -> FormatReport:
    """分析一个频道的发帖形式，按「多少不同作者在用」排序。"""
    feeds = store.list_feeds(guild_id=guild_id)
    links = store.list_links(guild_id=guild_id)
    channel = store.get_channel(guild_id)

    rep = FormatReport(guild_id=guild_id,
                       guild_name=(channel.name if channel else ""),
                       feeds=len(feeds))
    if not feeds:
        rep.notes.append("本地库没有该频道的帖子，请先采集。")
        return rep

    kinds_by_feed: dict[str, set[str]] = collections.defaultdict(set)
    for l in links:
        kinds_by_feed[l.feed_id].add(l.kind)

    rep.authors = len({f.author or f.author_id for f in feeds})

    groups: dict[str, dict[str, Any]] = {}
    for f in feeds:
        key, name = form_key(f, kinds_by_feed.get(f.feed_id, set()), bool(_TOPIC_RE.search(f.title)))
        g = groups.setdefault(key, {"name": name, "feeds": [], "authors": set()})
        g["feeds"].append(f)
        g["authors"].add(f.author or f.author_id or "(未知)")

    forms: list[PostForm] = []
    for key, g in groups.items():
        fl: list[Feed] = g["feeds"]
        pf = PostForm(key=key, name=g["name"], posts=len(fl),
                      authors=len(g["authors"]),
                      with_link=sum(1 for f in fl if f.feed_id in kinds_by_feed),
                      with_image=sum(1 for f in fl if f.images),
                      avg_title_len=sum(len(f.title) for f in fl) / len(fl))
        pf.templates = _templates_of(fl)
        pf.examples = [{"title": f.title[:80], "author": f.author}
                       for f in fl[:3]]
        if pf.authors >= min_authors:
            forms.append(pf)

    # ★ 按作者数排序 —— 多人独立复用过的形式才可信
    forms.sort(key=lambda x: (x.authors, x.posts), reverse=True)
    rep.forms = forms

    _add_notes(rep, feeds)
    return rep


def _templates_of(feeds: list[Feed], *, top: int = 5) -> list[Template]:
    """把同形式的标题聚成模板。"""
    counter: collections.Counter[str] = collections.Counter()
    examples: dict[str, list[str]] = collections.defaultdict(list)
    for f in feeds:
        p = generalize_title(f.title)
        if not p:
            continue
        counter[p] += 1
        if len(examples[p]) < 3:
            examples[p].append(f.title[:70])
    return [Template(pattern=p, count=c, examples=examples[p])
            for p, c in counter.most_common(top)]


def _add_notes(rep: FormatReport, feeds: list[Feed]) -> None:
    if not rep.forms:
        return
    top = rep.forms[0]
    rep.notes.append(
        f"最主流的形式是「{top.name}」：{top.authors} 个作者、{top.posts} 条帖子"
        f"（占 {top.posts / len(feeds):.0%}）。")
    if top.link_ratio >= 0.8:
        rep.notes.append("该形式几乎都带资源线索，是**可直接照搬的发布形式**。")
    elif top.link_ratio <= 0.2:
        rep.notes.append("⚠️ 该形式大多不带线索 —— 可能是公告/闲聊，不宜照搬。")

    # 提醒"作者集中"这件事会污染频次判断
    if rep.authors and rep.feeds / max(1, rep.authors) > 10:
        rep.notes.append(
            f"⚠️ 该频道作者高度集中（{rep.feeds} 帖 / {rep.authors} 人），"
            "形式频次可能被单人刷帖带偏 —— 故本报告按**作者数**而非帖子数排序。")


#: 规格词（出现在标题里说明在标质量/字幕/集数）
_SPEC_TOKENS = (
    "4K", "1080P", "720P", "2K", "8K", "HDR", "DV", "杜比", "高码", "蓝光", "超清",
    "高清", "国语", "中字", "中文字幕", "内封", "内嵌", "简中", "繁中", "简繁",
    "双语", "官中", "字幕", "原盘", "REMUX",
)
#: 状态词
_STATUS_TOKENS = ("完结", "全集", "完结了", "已完结", "更新中", "持续更新", "未删减")
#: 指路词（把读者引向链接/口令）
_GUIDE_TOKENS = ("自取", "链接", "夸↓", "跨壳", "夸壳", "夸克", "K壳", "k壳",
                 "点击", "复制", "评论区", "下方", "👇", "⬇️")


@dataclass(slots=True)
class TitleSlots:
    """标题的结构化槽位 —— 比"字符串模板"更有用。

    字符串模板的问题：不同电影的帖子永远不可能共享同一个模板串。
    而槽位能回答真正的问题：**一个典型帖子包含哪些要素**。
    """

    category: str = ""          # 分类标签：【韩剧】/《剧集》
    name: str = ""              # 资源名
    specs: tuple[str, ...] = ()  # 规格：4K / 单集2~3G / 内封简中字幕
    status: str = ""            # 完结 / 更新至N集
    guide: str = ""             # 指路：夸↓ / 链接： / 自取

    def skeleton(self) -> str:
        """结构骨架，用于跨帖聚合。"""
        parts = []
        if self.category:
            parts.append("[分类]")
        parts.append("[资源名]")
        for s in self.specs:
            parts.append(s)
        if self.status:
            parts.append("[状态]")
        if self.guide:
            parts.append("[指路]")
        return " + ".join(parts)


#: 标题里的固定话术 —— 剥掉它们再找资源名，否则「夸克网盘分享」会盖过片名
#: 独立的类别词 —— 出现在标题里是"标签"，不是资源名。
#: 实测踩过：`<国漫> 沧元图` 被取成「国漫」、`动漫 战栗杀机` 被取成「动漫」。
_CATEGORY_WORDS: frozenset[str] = frozenset({
    "动漫", "国漫", "日漫", "美漫", "美剧", "韩剧", "日剧", "港剧", "台剧",
    "国产剧", "电影", "电视剧", "剧集", "综艺", "短剧", "小说", "有声书",
    "有声小说", "壁纸", "写真", "音乐", "歌曲", "游戏", "学习资料",
    "合集", "全集", "资源", "分享", "推荐", "更新", "连载", "完结",
})

_BOILERPLATE = (
    "夸克网盘分享", "百度网盘分享", "夸克网盘", "百度网盘", "迅雷网盘", "阿里云盘",
    "我用了", "给你分享了", "点击链接", "复制整段内容", "打开夸克APP", "即可获取",
    "链接", "自取", "求出处", "资源分享", "网盘分享", "持续更新", "手慢无",
    "点击查看", "查看详情", "详情", "更多资源", "关注我",
)


def strip_boilerplate(text: str) -> str:
    """剥掉固定话术。"""
    t = text or ""
    for w in _BOILERPLATE:
        t = t.replace(w, " ")
    return t


def parse_title_slots(title: str) -> TitleSlots:
    """把标题解析成槽位。"""
    t = _EMOJI_RE.sub("", title or "").strip()
    t = mask_kouling(t)
    t = strip_boilerplate(t)
    slots = TitleSlots()

    # 分类标签：只看开头的【】/［］/[]，**不认《》**（那是资源名）
    for left, right in _CATEGORY_BRACKETS:
        m = re.match(rf"\s*{re.escape(left)}([^{re.escape(right)}]{{1,10}}){re.escape(right)}", t)
        if m:
            slots.category = m.group(1).strip()
            t = t[m.end():]
            break

    # 《…》优先当资源名 —— 片名写成书名号的形态最可靠
    mb = re.search(r"《([^》]{1,40})》", t)
    if mb:
        slots.name = mb.group(1).strip()
        return _finish_slots(slots, t)

    # 状态
    st = re.search(r"(完结|已完结|持续更新中|更新中|更新至\d+集?|更新\d+集|全\d+集|全集)", t)
    if st:
        slots.status = st.group(1)
    elif any(w in t for w in _STATUS_TOKENS):
        slots.status = next(w for w in _STATUS_TOKENS if w in t)

    # 指路
    for g in _GUIDE_TOKENS:
        if g in t:
            slots.guide = g
            break

    # 规格
    specs = [w for w in _SPEC_TOKENS if w in t]
    specs += re.findall(r"单集[\d~\-\.]+G", t)
    specs += re.findall(r"[（(\[［【]\s*\d+P[^)）\]］】]*[)）\]］】]", t)
    seen: set[str] = set()
    slots.specs = tuple(s for s in specs if not (s in seen or seen.add(s)))

    # 剩下的中文 = 资源名。
    # ⚠️ 取**第一个**而不是最长的：片名通常在最前，
    # 而"夸克网盘分享"这类话术比片名长，取最长会把片名挤掉（实测踩过）。
    rest = t
    for w in list(_SPEC_TOKENS) + [slots.status, slots.guide]:
        if w:
            rest = rest.replace(w, " ")
    rest = re.sub(r"[\[\]【】《》「」（）()［］\d~\-\.\|｜:：/]+", " ", rest)
    runs = [r.strip() for r in _CJK_RUN_RE.findall(rest)]
    # ⚠️ 要排掉三类噪声：
    #   固定话术（夸克网盘分享…）、纯类别词（动漫/国漫/电影…）、过短的串。
    #   实测踩过：`<国漫> 沧元图` 被取成「国漫」、`动漫 战栗杀机` 被取成「动漫」。
    noise = set(_BOILERPLATE) | _CATEGORY_WORDS
    runs = [r for r in runs if len(r) >= 2 and r not in noise]
    slots.name = runs[0] if runs else ""
    return slots


def _finish_slots(slots: "TitleSlots", t: str) -> "TitleSlots":
    """已提前定好资源名时，只补规格/状态/指路。"""
    for g in _GUIDE_TOKENS:
        if g in t:
            slots.guide = g
            break
    specs = [w for w in _SPEC_TOKENS if w in t]
    specs += re.findall(r"单集[\d~\-\.]+G", t)
    seen: set[str] = set()
    slots.specs = tuple(x for x in specs if not (x in seen or seen.add(x)))
    if not slots.status:
        st = re.search(r"(完结|已完结|持续更新中|更新中|更新至\d+集?|全\d+集|全集)", t)
        if st:
            slots.status = st.group(1)
    return slots


def slot_stats(feeds: list[Feed]) -> dict[str, Any]:
    """统计一批帖子的槽位使用情况 —— 回答「一个典型帖子长什么样」。"""
    n = len(feeds) or 1
    cat = spec = status = guide = 0
    spec_tokens: collections.Counter[str] = collections.Counter()
    skeletons: collections.Counter[str] = collections.Counter()
    skel_authors: dict[str, set[str]] = collections.defaultdict(set)

    for f in feeds:
        s = parse_title_slots(f.title)
        cat += bool(s.category)
        spec += bool(s.specs)
        status += bool(s.status)
        guide += bool(s.guide)
        for t in s.specs:
            spec_tokens[t] += 1
        sk = s.skeleton()
        skeletons[sk] += 1
        skel_authors[sk].add(f.author or f.author_id or "?")

    return {
        "posts": len(feeds),
        "with_category_ratio": round(cat / n, 3),
        "with_spec_ratio": round(spec / n, 3),
        "with_status_ratio": round(status / n, 3),
        "with_guide_ratio": round(guide / n, 3),
        "top_specs": dict(spec_tokens.most_common(12)),
        "skeletons": [
            {"skeleton": sk, "posts": c, "authors": len(skel_authors[sk])}
            for sk, c in sorted(skeletons.items(),
                                key=lambda kv: (len(skel_authors[kv[0]]), kv[1]),
                                reverse=True)
        ][:12],
    }


# --- 跨频道汇总 ---

#: 平台自动生成的默认标题 —— 不是"人写的模板"，必须排除，
#: 否则「分享图片」「向你分享了一个小游戏」这种会霸占榜首（实测确实如此）。
PLATFORM_DEFAULT_TITLES = (
    "分享图片", "分享视频", "分享文件", "向你分享了一个小游戏", "分享音乐",
    "分享链接", "分享动态", "无标题", "新帖子",
)


def is_platform_default(text: str) -> bool:
    """是不是平台自动填的标题。"""
    t = (text or "").strip()
    if not t:
        return True
    if t in PLATFORM_DEFAULT_TITLES:
        return True
    return any(t.startswith(p) for p in PLATFORM_DEFAULT_TITLES)


def summarize_across(store: Store, guild_ids: list[str]) -> dict[str, Any]:
    """跨频道汇总"大家都爱用的形式"，用于决定我们自己的发布模板。

    ⚠️ 按 **作者数** 排序而不是帖子数 —— 帖子数会被单人刷帖带偏，
    而"多个不同作者独立复用同一模板"才是市场验证过的信号。
    """
    counter: collections.Counter[str] = collections.Counter()
    author_seen: dict[str, set[str]] = collections.defaultdict(set)
    skipped = 0
    for gid in guild_ids:
        for f in store.list_feeds(guild_id=gid):
            if is_platform_default(f.title):
                skipped += 1
                continue
            p = generalize_title(f.title)
            if not p:
                continue
            counter[p] += 1
            author_seen[p].add(f.author or f.author_id or "?")

    ranked = sorted(
        ({"pattern": p, "posts": c, "authors": len(author_seen[p])}
         for p, c in counter.items()),
        key=lambda x: (x["authors"], x["posts"]), reverse=True,
    )
    # 槽位统计：这才是能直接指导"我们该怎么发"的东西
    all_feeds = [f for gid in guild_ids for f in store.list_feeds(guild_id=gid)
                 if not is_platform_default(f.title)]
    return {
        "channels": len(guild_ids),
        "skipped_platform_default": skipped,
        #: 只保留"至少 2 个作者独立用过"的模板（单作者的不算验证过）
        "templates": [t for t in ranked if t["authors"] >= 2][:20],
        "slots": slot_stats(all_feeds),
    }
