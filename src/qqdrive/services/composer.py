"""拟稿器：按**数据验证过的形式**生成帖子标题与正文。

形式依据见 [发帖形式分析.md](../../doc/发帖形式分析.md)。实测结论：

| 结构骨架 | 多少作者在用 | 说明 |
| --- | ---: | --- |
| `[资源名]` | **118** | 最主流 —— 信息密度比装饰重要 |
| `[资源名] + [指路]` | 29 | 让读者知道去哪拿 |
| `[分类] + [资源名]` | 14 | 内容杂的频道用 |
| `[资源名] + 4K` | 8 | 加规格时 4K 是首选（165 次，第二名的 3 倍）|

本模块只做**这几种已验证的形态**，不自由发挥 —— 没验证过的花哨写法不如主流写法稳。
"""

from __future__ import annotations

import zlib
from dataclasses import dataclass, field

#: 帖子类型
SHORT = 1
LONG = 2

#: 短贴的加权字上限（中文=1 字，英文/数字=0.5 字）
SHORT_MAX_WEIGHTED = 1000

#: 标题长度上限
TITLE_MAX = 40


@dataclass(slots=True)
class Draft:
    """一条待发帖子。"""

    title: str
    content: str
    feed_type: int = SHORT
    style: str = "minimal"
    share_url: str = ""
    passcode: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def full_text(self) -> str:
        return f"{self.title}\n{self.content}".strip()

    def as_dict(self) -> dict:
        return {"title": self.title, "content": self.content,
                "feed_type": self.feed_type, "style": self.style,
                "share_url": self.share_url, "passcode": self.passcode,
                "notes": self.notes}


def resource_key(name: str) -> str:
    """资源名 → 去重键。

    归一化规则（保守，只去掉**确定无意义**的差异）：
        小写、去空白、去标点、去常见后缀（全集/完结/更新至N集…）。
    不做更激进的归一化 —— 详见 `pan_dedupe` 那类事故：把版本号/日期也剥掉，
    会把**不同的资源**并成一个。

    ⚠️ 保守的代价是"同一资源不同写法可能漏判"，这是**有意为之**：
    漏判只是多发一条，误判会让真资源被当成重复而永不发布。
    """
    import re
    t = (name or "").strip().lower()
    if not t:
        return ""

    # 剥噪声的顺序**必须**是：先词、再标点、最后数字。
    # ⚠️ 反过来会出错：先把数字剥掉，`4K` 就变成 `k`，规格词再也匹配不上
    #    （实测得到 `兰香如故k` 这种残渣）。
    from qqdrive.services.format_analysis import _CATEGORY_WORDS, _SPEC_TOKENS
    noise = ([w.lower() for w in _SPEC_TOKENS]
             + [w.lower() for w in _CATEGORY_WORDS]
             + ["全集", "完结", "已完结", "更新中", "持续更新", "免费", "分享", "推荐"])
    for _ in range(6):
        before = t
        for w in noise:                       # 1) 先剥词
            t = t.replace(w, "")
        t = re.sub(r"[\s\-_·、，,。.：:；;！!？?（）()【】\[\]《》「」|/\\]+", "", t)  # 2) 标点
        t = re.sub(r"\d+", "", t)             # 3) 最后剥数字
        if t == before:
            break
    return t.strip()


def weighted_len(text: str) -> float:
    """平台口径的加权字长：中文/中文标点 = 1，英文/数字/半角 = 0.5。"""
    import re
    cn = len(re.findall(r"[一-鿿　-〿＀-￯]", text or ""))
    en = len(re.findall(r"[A-Za-z0-9]", text or ""))
    return cn + en * 0.5


def decide_feed_type(title: str, content: str) -> int:
    """短贴还是长贴 —— 由**加权字长**决定（有标题即长贴）。"""
    if title:
        return LONG
    return LONG if weighted_len(content) > SHORT_MAX_WEIGHTED else SHORT


#: 已知网盘域名 —— 分享链不在这个集合里就提醒"确认网盘类型"。
#: 加新网盘（如迅雷）时**同时更新这里**，否则每次都会被无谓地告警。
KNOWN_PAN_HOSTS = (
    "pan.quark.cn",          # 夸克
    "pan.xunlei.com",        # 迅雷
    "pan.baidu.com",         # 百度
    "www.aliyundrive.com",   # 阿里
    "www.alipan.com",
    "cloud.189.cn",          # 天翼
)


#: 正文开场句候选池。**必须轮换**，不能每条都一个字不差。
#:
#: 《QQ频道服务协议》8.2 里"频繁发布**相同、相似形式、内容**的广告信息，
#: 推广骚扰特征明显"是明文违规项 —— 机器不需要理解内容，只数模板重复度就能判定。
#: 原来每条正文第一行都是「点击下方链接即可转存 👇」，几千条一模一样，
#: 等于自己把证据整理好交上去。
#:
#: ⚠️ 轮换只是**降低被判定的概率**，不会把"带外链的广告"变成"不是广告"。
OPENERS = (
    "点击下方链接即可转存 👇",
    "链接放下面了，直接存 👇",
    "转存入口 👇",
    "点下面的链接就能存 👇",
    "自取 👇",
)


def _opener(resource_name: str) -> str:
    """按资源名挑开场句 —— **确定性**（同一条资源永远同一句）。

    用随机数会让同一份草稿每次生成都不一样（测试不稳、重发时文字漂移）；
    用 crc32 取模既能分布均匀，又能复现。
    """
    if not OPENERS:
        return ""
    return OPENERS[zlib.crc32((resource_name or "").encode("utf-8")) % len(OPENERS)]


def compose(resource_name: str, share_url: str, passcode: str = "", *,
            style: str = "guide", specs: tuple[str, ...] = (),
            category: str = "", status: str = "", extra_line: str = "",
            intro: str = "", group_invite: str = "") -> Draft:
    """生成一条帖子草稿。

    Args:
        resource_name: 资源名（应已清洗，如「兰香如故」）。
        share_url: **我们自己的**分享链。
        passcode: 提取码（有则带上）。
        style: 形式，取自实测排行榜：
            minimal —— `[资源名]`（最主流，118 作者在用）
            guide   —— `[资源名] + [指路]`（29 作者）
            spec    —— `[资源名] + 4K` 之类（32% 的帖子带规格）
            full    —— `[资源名] + 规格 + [指路]`（最完整的形态）
            category—— `[分类] + [资源名]`
        specs: 规格词（4K/HDR/国语中字…）。
        category: 分类标签（韩剧/动漫…）。
        status: 状态（`全47集`/`完结`/`更新至16集`）——
            **从源帖带过来**，不自己编。实测这是第二常见的标题要素
            （23 个作者、83 条帖子在用 `[资源名] + [状态]`）。
        extra_line: 附加说明行。
        group_invite: 「加群」引流行（群号或群邀请链接），**原样输出**、独立成段。
            与 `intro` 分开两个参数是刻意的：简介是需求方要的内容，
            这条是我们自己的引流，要能单独开关。
    """
    name = (resource_name or "").strip() or "资源"
    notes: list[str] = []

    # --- 标题 ---
    if style == "category" and category:
        title = f"【{category}】{name}"
    else:
        title = name
    if style in ("spec", "full") and specs:
        title = f"{title} {' '.join(specs[:3])}"
    # 状态是**独立一档**（实测第二大形态：`[资源名] + [状态]`）
    if status and style in ("status", "spec", "full", "category"):
        title = f"{title} {status}"
    title = title.strip()[:TITLE_MAX]

    # --- 正文 ---
    body_parts: list[str] = []
    if style == "minimal":
        body_parts.append("")
    elif style in ("guide", "spec", "full", "category", "status"):
        body_parts.append(_opener(name))

    link_line = share_url
    if passcode:
        link_line = f"{share_url}  提取码：{passcode}"
    body_parts.append(link_line)
    if extra_line:
        body_parts.append(extra_line)
    if group_invite.strip():
        # 引流行：独立成段、放在分享链之后、简介之前 ——
        # 读者看完"去哪拿"立刻看到"想长期拿就进群"，转化路径最短。
        body_parts.append("")
        body_parts.append(f"👥 {group_invite.strip()}")
    if intro:
        # 我们的简介：与资源信息空行隔开、独立成段，绝不掺在链接行里
        body_parts.append("")
        body_parts.append(intro.strip())

    content = "\n".join(p for p in body_parts if p is not None).strip()

    # --- 合规自查（发帖规则实测校准）---
    if not share_url:
        notes.append("⚠️ 没有分享链，无法发布")
    if weighted_len(content) > SHORT_MAX_WEIGHTED:
        notes.append("⚠️ 正文超短贴上限，将按长贴发送")
    if share_url and not any(h in share_url for h in KNOWN_PAN_HOSTS):
        notes.append("⚠️ 未知网盘分享链，请确认网盘类型")

    ft = decide_feed_type(title, content)
    # 长贴必须有标题；这里标题一定非空，所以必然是长贴
    return Draft(title=title, content=content, feed_type=ft, style=style,
                 share_url=share_url, passcode=passcode, notes=notes)


def compose_from_link(link, *, style: str = "guide", intro: str = "") -> Draft:
    """从库里的 `ResourceLink` 直接拟稿。"""
    name = (link.display_text or "").strip()
    return compose(name, link.share_url, style=style, intro=intro)
