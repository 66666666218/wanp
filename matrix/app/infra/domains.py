"""领域分类与兼容(2026-11-04 领域错配治理)。

★ 背景:#14(考研资料→异环内鬼吧)被吧务封号的根因是**领域错配**:
  `Target.domain` 全空、`plan()` 只按平台选目标位从不看领域,
  调度器把考研内容派进游戏吧。本模块把三处领域标签(账号画像/
  素材/目标位)用同一套词汇打通:

  - `classify_forum(吧名)` → 目标位领域(采集入库/存量打标共用)
  - `infer_domain(标题, 正文)` → 素材领域(make_material 兜底推断)
  - `DOMAIN_COMPAT` → 素材领域 → 可投的目标位领域集合(plan() 过滤)

  词汇表(6 个领域,保持与账号画像 `考研资料` 一致):
  考研资料 / 资源 / 影视 / 小说 / 游戏 / 设计 / 生活
"""
from __future__ import annotations

import re

# ---------------------------------------------------------------------------
# 目标位(贴吧吧名)分类。**规则顺序即优先级**,先 match 先定:
#   游戏 → 影视 → 设计 → 教育(考研资料) → 小说 → 资源 → 生活
# 设计原则:往"考研资料/资源"桶里收必须保守——错进这两个桶的后果是
# 把内容发进完全无关的吧(=封号);错进"生活"桶只是浪费一个目标位(永不派单)。
# ---------------------------------------------------------------------------
_RULES: tuple[tuple[str, str], ...] = (
    ("游戏", r"游戏|明日方舟|终末地|原神|内鬼|卡组|影之诗|影之刃|植物大战僵尸"
             r"|最强nba|steam|dota|重装上阵|灰烬战争|航海日志"),
    ("影视", r"影视|追剧|看剧|电影|影院|剧集|电视剧|网剧|短剧|漫剧|动漫|美剧"
             r"|港剧|韩剧|泰剧|bbc|影评|推剧|剧场|影屋|影厅|大片|恐怖|惊悚"
             r"|剧分享|剧资源|视频|影剧|腐剧"),
    ("设计", r"设计|ps|ppt|笔刷|procreate|海报|线稿|矢量|模板|模版|包装|品牌"),
    ("考研资料", r"考研|研究生|大学|学院|考试|考公|公考|考编|公务员|备考|学习|教育"
                r"|网课|会计|幼师|学校|中学|小学"),
    ("小说", r"小说|笔趣阁|txt|阅读|看书|追文"),
    ("资源", r"网盘|资源|资料|素材|夸克|文库|分享|下载|拉新"),
)

#: 个别吧名规则覆盖不了的手工归类(逐个核过):
_OVERRIDES: dict[str, str] = {
    "惠学": "考研资料",          # 考研培训机构吧
    "研胜未来": "考研资料",        # 考研机构吧
    "万物推界": "影视",
    "好看的剧": "影视",
    "好剧推荐": "影视",
    "美少女战士": "影视",          # 动漫
    "蚁人资源": "影视",           # 电影资源
    "婚前试爱": "影视",
    "超人归来": "影视",
    "大白鲨": "影视",
}

Compiled = tuple[str, "re.Pattern[str]"]
_COMPILED: tuple[Compiled, ...] = tuple((d, re.compile(p)) for d, p in _RULES)

# ---------------------------------------------------------------------------
# 运行时赛道注册(2026-11-17 可自定义赛道)。
# ★ 为什么需要:**内置规则是写死的正则**,用户新建的赛道(考公/求职/美妆…)
#   一个都认不出来 —— 素材归不进域、目标位归不进域 ⇒ 那个赛道的号永远
#   派不到单,成了"有号没素材"的空转。这里让自定义赛道把自己的识别词
#   注册进来,与内置规则共用同一条推断链(同源纪律:词汇表仍是一份)。
# ★ 自定义规则**排在前面**:内置的「资源」桶太宽(网盘|资源|资料),放后面
#   的话"考公资料"这种标题会先被「资源」吃掉。用户的显式定义优先。
# ★ 用户输入一律 `re.escape` 成字面量:不许让页面上的输入变成正则注入。
_EXTRA_FORUM: list[Compiled] = []
_EXTRA_INFER: list[Compiled] = []


def register_domain(name: str, words: list[str] | tuple[str, ...]) -> None:
    """把自定义赛道的识别词注册进分类链(幂等:同名先清旧再装新)。"""
    name = (name or "").strip()
    if not name:
        return
    for bucket in (_EXTRA_FORUM, _EXTRA_INFER):
        for i in range(len(bucket) - 1, -1, -1):
            if bucket[i][0] == name:
                bucket.pop(i)
    pat = "|".join(re.escape(w.strip()) for w in words if w and w.strip())
    if not pat:
        return
    compiled = re.compile(pat, re.IGNORECASE)
    _EXTRA_FORUM.insert(0, (name, compiled))
    _EXTRA_INFER.insert(0, (name, compiled))
    #: 兼容表:自定义赛道默认可投同名域 + 泛资源吧(与内置同口径)
    DOMAIN_COMPAT.setdefault(name, {name, "资源"})


def unregister_domain(name: str) -> None:
    """删赛道时摘掉规则,否则删掉的赛道的词还在抢分类。"""
    for bucket in (_EXTRA_FORUM, _EXTRA_INFER):
        for i in range(len(bucket) - 1, -1, -1):
            if bucket[i][0] == name:
                bucket.pop(i)
    DOMAIN_COMPAT.pop(name, None)


def classify_forum(name: str) -> str:
    """吧名 → 目标位领域。都不命中归「生活」(杂谈类,不派业务内容)。"""
    name = (name or "").strip()
    if name in _OVERRIDES:
        return _OVERRIDES[name]
    for dom, pat in _EXTRA_FORUM:
        if pat.search(name):
            return dom
    for dom, pat in _COMPILED:
        if pat.search(name):
            return dom
    return "生活"


# ---------------------------------------------------------------------------
# 素材领域推断(make_material 未显式传 domain 时的兜底)。
# 素材的核心是"分享一个网盘链接+主题",主题词优先于"资源"本身。
# ---------------------------------------------------------------------------
_INFER_RULES: tuple[tuple[str, str], ...] = (
    # ★ 2026-11-18 收紧：原来带 `大学|考试|网课|笔记|课程|学习资料` ——
    #   这些词**任何学习/资源类内容都有**，于是「自媒体副业资料合集」
    #   「小学奥数精讲」也被判成考研域，补料器照着生成、最后发给考研号
    #   ⇒ 号设立场当场崩（实测：考研号拿到一篇自媒体副业帖 #31/#33/#36）。
    #   判据只留**考研特有**的词，泛资源一律落到下面的「网盘资源」。
    #   实测 406 条带链源帖：命中 131 → 113，剔除的全是影视/小学/副业料。
    ("考研资料", r"考研|研究生|考公|四六级|真题|复试|调剂|上岸|择校|保研|备考"),
    ("影视", r"影视|电影|电视剧|追剧|短剧|动漫|剧集|高清|4[kK]|全集|\d{1,3}集"),
    ("小说", r"小说|笔趣阁|txt|全文阅读|完结"),
    ("游戏", r"游戏|攻略|steam|手游|端游"),
    #: ★ ps/ppt 必须 \b 词边界 —— 裸 "ps" 会命中 **https** 里的 "ps"
    #:   (素材正文必带网盘链接,一链接全成"设计")。
    ("设计", r"设计|\bps\b|\bppt\b|笔刷|procreate|海报|模板|模版|教程"),
    ("网盘资源", r"网盘|夸克|百度网盘|阿里云盘|资源|资料|合集"),
)

_INFER_COMPILED = tuple((d, re.compile(p)) for d, p in _INFER_RULES)


def infer_domain(title: str = "", body: str = "") -> str:
    """素材文本 → 领域。推不出返回 ""(调用方保留原语义:无标签不过滤)。"""
    text = f"{title}\n{body}"
    for dom, pat in _EXTRA_INFER:
        if pat.search(text):
            return dom
    for dom, pat in _INFER_COMPILED:
        if pat.search(text):
            return dom
    return ""


# ---------------------------------------------------------------------------
# 领域兼容表:素材领域 → 可投的目标位领域(含自身)。
#   - 考研资料内容 → 教育吧(考研资料) + 泛资源分享吧(资源):资源吧本来就是
#     交换网盘链接的场合,考研资料帖在那完全在题。
#   - 网盘资源(主题不明的网盘分享) → 只进资源吧,别打擦边。
#   - 影视 → 影视吧 + 资源吧(影视资源互换吧一直在做这事)。
#   - 未列出的领域 → 只进同名领域;素材无领域("") → 不过滤(历史语义)。
# ---------------------------------------------------------------------------
DOMAIN_COMPAT: dict[str, set[str]] = {
    "考研资料": {"考研资料", "资源"},
    "网盘资源": {"资源"},
    "影视": {"影视", "资源"},
    "小说": {"小说", "资源"},
    "设计": {"设计", "资源"},
    "游戏": {"游戏"},
    "生活": {"生活"},
}


def target_ok(material_domain: str, target_domain: str) -> bool:
    """素材能否投进该领域目标位。目标位无领域 = 通配(历史行为保留)。"""
    if not material_domain:
        return True
    if not target_domain:
        return True
    return target_domain in DOMAIN_COMPAT.get(material_domain, {material_domain})


# ---------------------------------------------------------------------------
# 校名一致性(2026-11-20 实测工单)
# ★ 现场:素材 #32 标题「南航考研专业课真题有人要吗」被派进 **长安大学吧**
#   (task#68)。领域闸判得出来「考研资料 → 大学吧」是兼容的,所以放行 ——
#   可读者看到的是"在长安大学的吧里卖南航的真题",这不是错配领域,是
#   **错配学校**,比领域错配更容易被当成广告删帖。
# ★ 判据只对**学校类吧名**生效(吧名里带 大学/学院/研究生院);「考研吧」
#   这种通用吧谁都能投 —— 把通用吧也管起来等于把 204 个目标位砍掉大半。
# ---------------------------------------------------------------------------
_SCHOOL_RE = re.compile(
    r"([\u4e00-\u9fa5]{2,10}?(?:大学|学院|研究生院|职院|高职|中专|中学))")

#: 素材**标题开头**「校名缩写 + 考研词」的形态:`南航考研…` `华科专业课…`
#: ★ 必须锚在开头(2026-11-20 实测):不锚的话「考研英语一真题」会被切成
#:   `英语一` + `真题`,于是所有通用考研稿都被判成"写了某所学校" —— 一个
#:   假阳性就能把 204 个学校吧全挡掉。锚在开头后,"南航考研专业课真题"
#:   抓到 `南航`,`考研英语一真题` 因为是"考研"打头而抓不到。
_ABBR_TITLE_RE = re.compile(
    r"^[\s【\[（(「]*(?:20\d{2}|2[6-9])?[\s]*"
    r"([\u4e00-\u9fa5]{2,4}?)(?:考研|专业课|复试|真题|保研)")

#: 上一条会把"跨考考研""二战考研"这种也抓成校名,用白名单挡掉。
#: 原则:这些词本身**不是学校**,而真正的校名缩写不会出现在这张表里。
_GENERIC_LEAD: frozenset[str] = frozenset({
    "考研", "考公", "考编", "公共课", "专业课", "统考", "联考", "初试", "复试",
    "备考", "择校", "调剂", "压分", "二战", "三战", "四战", "一战", "在职",
    "应届", "往届", "双非", "二本", "三本", "一本", "本科", "专科", "跨考",
    "跨专业", "全日制", "非全", "专硕", "学硕", "双一流", "文科", "理科",
    "工科", "历年", "全套", "这套", "那套", "几套", "一份", "整理", "资料",
    "课程", "网课", "真题", "英语", "数学", "政治", "部分", "这些", "其他",
    "各种", "我的", "分享", "免费", "最新",
})


#: 全称匹配会顺手抓到"另外人文学院""我们学院"这种**泛指**说法(实测素材 #32
#: 正文里的"另外人文学院那边还有…")。泛指不是校名,拿来判冲突会误杀 ——
#: 带这些前缀的一律不算。
_GENERIC_PREFIX = ("另外", "其他", "其它", "这个", "那个", "某个", "我们",
                   "你们", "他们", "所在", "整个", "某个", "各", "本")


def school_name(text: str) -> str:
    """从吧名里提校名;不是学校类吧名返回 ""。"""
    m = _SCHOOL_RE.search(text or "")
    if not m:
        return ""
    name = m.group(1)
    return "" if name.startswith(_GENERIC_PREFIX) else name


def mentioned_schools(text: str, title: str = "") -> set[str]:
    """素材点到的学校。

    - **全称**在正文任何位置都算(`南京航空航天大学`)—— 全称没有歧义;
    - **缩写**只在标题开头算(`南航考研…`)—— 正文里"…一份南航的考研…"
      这种切分不可靠,宁可放过也不要误杀通用稿(见 `_ABBR_TITLE_RE`)。
    """
    out = {m.group(1) for m in _SCHOOL_RE.finditer(
        f"{title or ''}\n{text or ''}")
        if not m.group(1).startswith(_GENERIC_PREFIX)}
    m = _ABBR_TITLE_RE.match(title or "")
    if m:
        tok = m.group(1)
        if tok not in _GENERIC_LEAD and not tok.isdigit():
            out.add(tok)
    return out


def school_conflict(material_text: str, target_key: str,
                    title: str = "") -> str:
    """素材点名的学校 ≠ 目标吧所属学校 → 返回冲突说明;空串 = 放行。

    `target_key` 是贴吧吧名(不带"吧")。通用吧(考研/资源/影视)一律放行。
    """
    tgt = school_name(target_key)
    if not tgt:
        return ""
    core = tgt.replace("研究生院", "").replace("大学", "").replace("学院", "")
    named = mentioned_schools(material_text, title)
    if not named:
        return ""
    for tok in named:
        # 互相包含即视为同一所:"长安大学" ↔ "长安";"南航" ↔ 目标含"南航"
        if tok in tgt or tgt in tok or (core and (core in tok or tok in core)):
            return ""
    return f"素材写的是「{'/'.join(sorted(named))}」,目标是「{tgt}」"
