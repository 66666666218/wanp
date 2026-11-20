"""内容红线过滤 —— 影视/短剧/文档搬运类一律不出稿。

## 为什么要这一层

公众号对"搬运型资源"的审核一直最严, 影视和短剧更是侵权投诉的重灾区
(片方会直接投诉到平台), 电子书/PDF/题库这类文档搬运同理。
而本项目的选题池里恰恰这几类占比不低 —— 实测 7 天窗口 `>=62` 分的 53 条里,
电子书 5 条 + 考试资料 10 条 = 15 条(28%)。

## 判定原则

**宁可漏, 不可误伤。** 漏一条只是少一篇稿; 误伤一条是把本来能发的正常选题
永久挡掉, 而且很难被发现 —— 人会以为是"没货了"。

所以规则分三级:

  ① **强词/强特征**: 单命中即拦。这些词正常资源不会用
     (`短剧`/`韩剧`/`1-68集`/`第12集`/`资料包`/`电子书`/`epub`)
  ② **弱词**: 需命中 **2 个** 才拦。单个出现可能是巧合
     (`全集`/`一口气`/`完整版`/`资料`/`电子版`/`pdf`)
  ③ **豁免词**: 优先级最高, 命中即放行
     视觉素材(壁纸/头像/插画...)豁免"动漫/电影"这类泛影视词 ——
     实测 "200张+精选8k横屏超清动漫壁纸" 就是这么被误判成影视的;
     模板(模板/范本/样表)豁免弱文档词 —— "Word贫困证明模板" 是模板, 不是搬运的电子书。

短剧最麻烦的一点: **标题里往往没有"短剧"两个字, 只有剧名 + 集数**
(《夫人另有所谋》第一集、《清茶湖蓝》1-84集完整版)。所以"集数结构"
(`1-84集`/`第N集`/`第N季`/`更新至N`) 单独算强特征 —— 这是区分
"剧集资源"和"教程第N讲"的关键: 后者写的是"第N课/第N节", 不是"集"。

## 配置

  BLOCK_CONTENT=0        整体关掉(不建议)
  BLOCK_EXTRA=词1,词2    额外要拦的词(逗号分隔, 子串匹配, 单命中即拦)
  BLOCK_ALLOW=词1,词2    额外放行的词(优先级最高, 命中即放)

## 第四类：盗版站 / 破解（2026-11-20 补）

前三类看的是**标题措辞**（写了"第N集"、"N页"）。但号 3 被封的复盘说明，
真正的封号风险来自**资源本身**：Zlibrary 盗版书站、付费软件破解，
标题写得再干净也一样违规。所以补一层按**站点名/工具名**判的规则 ——
换一百种标题写法都躲不掉。

  PIRACY_SITES   盗版书站/影视站，单命中即拦
  CRACK_STRONG   注册机/keygen/破解补丁，单命中即拦
  CRACK_WEAK     破解/绿色版/激活码…，需命中 2 个
                 （单个"绿色版"在软件站是"免安装"的中性说法，不能单杀）
"""
from __future__ import annotations

import re

from config.settings import settings

# ---------------------------------------------------------------- ① 强词
#: 影视类型词: 正常资源/教程不会这么自称
FILM_STRONG = (
    "短剧", "微短剧", "电视剧", "连续剧", "网剧", "番剧", "美剧", "韩剧", "日剧",
    "泰剧", "港剧", "台剧", "综艺", "纪录片", "追剧", "影视", "剧场版",
    "高清中字", "蓝光原盘", "超前点播", "预告片", "片花",
    # 盗版影视圈的暗语(实测抖音标题里大量出现): "无雾"=无码/无删减, "未删"=未删减
    "无雾版", "无雾", "无删减", "未删减",
)

#: 集数结构 / 片长: 单命中即拦。★ 只认"集/话/季", 不认"课/节/讲" ——
#:   "第3课"是教程, "第3集"是剧集, 这是两类东西的分界线。
#:   "130分钟" 是电影时长写法(实测《生化危机爆发夜》130分钟 就是这么标的)。
FILM_EPISODE = (
    r"第\s*[0-9一二三四五六七八九十百]+\s*[集话話]",          # 第12集 / 第三话
    r"第\s*[0-9一二三四五六七八九十]+\s*季",                   # 第二季
    r"\d+\s*[-~—至]\s*\d+\s*[集话話]",                        # 1-68集
    r"\d+\s*[集话話]\s*(全|完)",                              # 68集全
    r"更新至\s*\d+",                                          # 更新至23集
    r"\d{2,3}\s*分钟",                                        # 130分钟(电影片长)
)

#: 文档搬运强词: 命中即认定是搬运, 模板豁免洗不白
DOC_STRONG = (
    "电子书", "epub", "mobi", "扫描版", "影印版", "扫描件",
    "资料包", "资料合集", "题库", "讲义", "课件", "真题",
    "教材pdf", "课本pdf", "答案pdf",
)

#: 文档强特征: 页数是文档特有的写法(实测《高性价比人生指南》原文100页 ——
#: 标题里既没有 pdf 也没有"资料", 靠页数才认得出来)
DOC_PAGES = (
    r"\d{2,4}\s*页",                                          # 338页 / 原文100页
    r"共\s*\d{2,4}\s*页",
    # ★ 中文数字绕过: 实测模型把 "388页" 改写成 "三百多页" 就躲过了上面的
    #   阿拉伯数字规则, 结果一篇 338 页的 PDF 手册照样进了草稿箱。
    #   只认"百/千/十"量级, 避免把「第一页」「两页纸」这类正常表述误伤。
    r"[一二三四五六七八九十]百[一二三四五六七八九十]?\s*多?\s*页",
    r"[一二三四五六七八九十]千[一二三四五六七八九十百]?\s*多?\s*页",
    r"[一二三四五六七八九十]十[一二三四五六七八九几]?\s*多?\s*页",
)

# ---------------------------------------------------------------- ② 弱词
#: 影视语境词: 需命中 2 个
FILM_WEAK = (
    "动漫", "动画片", "电影", "全集", "完结", "连载中", "大结局", "番外",
    "未删减", "无删减", "完整版", "一口气", "熬夜", "上头", "刷剧", "看剧",
    "剧集", "剧情", "男主", "女主", "演技", "古偶", "嗑", "磕",
    "红果",          # 红果短剧 —— 短剧平台名, 出现基本就是短剧推广
)

#: 文档语境词: 需命中 2 个
DOC_WEAK = (
    "资料", "文档", "pdf", "电子版", "汇总", "大全", "大全集",
    "知识点", "笔记", "整理", "合集", "打印",
)

# ---------------------------------------------------------------- ①b 盗版 / 破解
#: 盗版书站 / 影视站：都是专有名词，正常资源稿不会出现，单命中即拦。
#: ★ 依据（2026-11-20 封号复盘）：号 3（测试号）10-26 被封，当批实际投出去的是
#:   「Zlibrary访问地址实测与使用建议」「iPad 横屏动漫壁纸搬运」这类内容，
#:   而**当时全部规则一条都没拦住**（集数/页数/无删减都判 clean）。
#:   原因：原有规则抓的是"标题措辞"，封号风险却来自"资源本身就是盗版站"。
#:   这一层按站点名判，与怎么写标题无关 —— 换一百种说法也躲不掉。
PIRACY_SITES = (
    "zlibrary", "z-library", "zlib", "libgen", "library genesis",
    "annas-archive", "anna's archive", "annas archive",
    "鸠摩搜书", "书栈网", "熊猫搜书", "苦瓜书盘", "sobooks",
    "电子书下载网", "txt下载网", "小说下载网",
    "茶杯狐", "低端影视", "人人影视", "人人视频", "奈飞中文",
)

#: 破解工具：正常教程/工具稿不会自称"注册机/keygen"，单命中即拦。
CRACK_STRONG = (
    "注册机", "keygen", "破解补丁", "序列号生成器", "授权码生成",
    "激活工具", "破解版下载", "绕过付费", "免授权版",
)
#: 破解语境词：需命中 2 个。单看"破解/绿色版"会误伤正规软件教程
#: （"绿色版"在不少软件站是"免安装"的中性说法）。
CRACK_WEAK = (
    "破解", "绿色版", "免安装", "免激活", "激活码", "授权码", "无限试用",
)

# ---------------------------------------------------------------- ③ 豁免
#: 视觉素材: 命中时豁免泛影视词(动漫/动画片/电影)
FILM_EXEMPT = ("壁纸", "头像", "表情包", "背景图", "插画", "海报", "贴纸",
               "图片", "图片集", "照片", "素材图")
#: 泛影视词: 只有这几个会被视觉素材豁免, 强类型词(短剧/韩剧)不豁免
FILM_SOFT = ("动漫", "动画片", "电影")

#: 模板: 命中时豁免弱文档词
DOC_EXEMPT = ("模板", "模版", "范本", "样表", "表单")

# ---------------------------------------------------------------- 编译
_film_strong_rx = re.compile("|".join(re.escape(w) for w in FILM_STRONG), re.IGNORECASE)
_film_ep_rx = re.compile("|".join(FILM_EPISODE), re.IGNORECASE)
_film_weak_rx = re.compile("|".join(re.escape(w) for w in FILM_WEAK), re.IGNORECASE)
_doc_strong_rx = re.compile("|".join(re.escape(w) for w in DOC_STRONG), re.IGNORECASE)
_doc_pages_rx = re.compile("|".join(DOC_PAGES), re.IGNORECASE)
_doc_weak_rx = re.compile("|".join(re.escape(w) for w in DOC_WEAK), re.IGNORECASE)
_piracy_rx = re.compile("|".join(re.escape(w) for w in PIRACY_SITES), re.IGNORECASE)
#: 去空格版: 站名本身带空格("library genesis"), 中文标题常写成 "librarygenesis",
#: 光把标题去空格没用 —— 正则里的空格照样匹配不上, 必须两边一起去。
_piracy_compact_rx = re.compile(
    "|".join(re.escape(re.sub(r"\s+", "", w)) for w in PIRACY_SITES), re.IGNORECASE)
_crack_strong_rx = re.compile("|".join(re.escape(w) for w in CRACK_STRONG), re.IGNORECASE)
_crack_weak_rx = re.compile("|".join(re.escape(w) for w in CRACK_WEAK), re.IGNORECASE)


def _rx(pat: str) -> re.Pattern | None:
    words = [w.strip() for w in (pat or "").split(",") if w.strip()]
    if not words:
        return None
    return re.compile("|".join(re.escape(w) for w in words), re.IGNORECASE)


def _hits(rx: re.Pattern, text: str) -> list[str]:
    return list(dict.fromkeys(m.group(0) for m in rx.finditer(text)))


def _has(text: str, words: tuple[str, ...]) -> str:
    low = text.lower()
    for w in words:
        if w.lower() in low:
            return w
    return ""


def blocked_reason(title: str, text: str = "") -> str | None:
    """判定这条选题要不要拦。返回人话原因, 放行返回 None。

    只看标题 —— 选稿阶段手上只有标题, 规则必须和那个时点能看到的信息一致,
    否则会出现"决策时放行、出稿时又拦"的自相矛盾。
    """
    if not getattr(settings, "block_content", True):
        return None
    title = (title or "").strip()
    if not title:
        return None

    # ③ 白名单最优先: 用户点了名的放行, 不许被任何规则推翻
    allow = _rx(getattr(settings, "block_allow", ""))
    if allow and allow.search(title):
        return None

    # 用户追加的黑名单(单命中即拦)
    extra = _rx(getattr(settings, "block_extra", ""))
    if extra:
        m = extra.search(title)
        if m:
            return f"命中禁用词「{m.group(0)}」(BLOCK_EXTRA 配置)"

    # ---- 盗版站 / 破解工具：按**资源本身**判，不看标题措辞 ----
    # ★ 这一层优先于影视/文档规则: 命中盗版站时给的原因要更准确
    #   ("Zlibrary" 不是文档搬运，是盗版书站)。
    # ★ 去空格再跑一遍: "library genesis" 这类带空格的站名，中文标题里
    #   常被写成 "librarygenesis"，用原始正则匹配不到。
    compact = re.sub(r"\s+", "", title)
    m = _piracy_rx.search(title) or _piracy_compact_rx.search(compact)
    if m:
        return f"盗版资源站内容(命中「{m.group(0)}」) —— 平台处罚重灾区"
    m = _crack_strong_rx.search(title) or _crack_strong_rx.search(compact)
    if m:
        return f"破解/绕过付费内容(命中「{m.group(0)}」)"
    w = _hits(_crack_weak_rx, title)
    if len(w) >= 2:
        return f"破解/绕过付费内容(语境词: {'/'.join(w[:3])})"

    visual = _has(title, FILM_EXEMPT)

    # ---- 影视 / 短剧: 强类型词 ----
    m = _film_strong_rx.search(title)
    if m:
        return f"影视/短剧类内容(命中「{m.group(0)}」)"
    # ---- 集数结构: 单命中即拦 ----
    m = _film_ep_rx.search(title)
    if m:
        return f"影视/短剧类内容(集数特征「{m.group(0)}」)"
    # ---- 弱词组合: 视觉素材不参与, 数量 >=2 才拦 ----
    # ★ 曾经写成 `len(w) >= 2 or (w and not soft_only)` —— 那等于"有一个非泛词就拦",
    #   单弱词即命中, 结果把「事业单位招聘…岗位表完整版」误判成影视("完整版")。
    #   "需 2 个"这条线必须守住, 否则误伤会一路蔓延。
    if not visual:
        w = _hits(_film_weak_rx, title)
        if len(w) >= 2:
            return f"影视/短剧类内容(语境词: {'/'.join(w[:3])})"

    # ---- 文档 / 资料搬运: 强词 ----
    m = _doc_strong_rx.search(title)
    if m:
        return f"文档/资料搬运类内容(命中「{m.group(0)}」)"
    # ---- 页数特征: 单命中即拦(模板豁免不适用 —— 模板不按页卖) ----
    m = _doc_pages_rx.search(title)
    if m:
        return f"文档/资料搬运类内容(页数特征「{m.group(0)}」)"
    # ---- 弱词组合: 模板豁免, 数量 >=2 才拦 ----
    if not _has(title, DOC_EXEMPT):
        w = _hits(_doc_weak_rx, title)
        if len(w) >= 2:
            return f"文档/资料搬运类内容(语境词: {'/'.join(w[:3])})"
    return None


def is_blocked(title: str, text: str = "") -> bool:
    return blocked_reason(title, text) is not None


def summarize(titles: list[str]) -> dict:
    """给体检/日志用: 统计一批标题里有多少被拦、各因什么。

    ★ 为什么不只看"拦了几条": 如果某一类的拦截数突然暴涨, 往往不是内容变了,
      而是词表误伤了 —— 分原因统计才看得出来。
    """
    out: dict[str, int] = {}
    for t in titles:
        r = blocked_reason(t)
        if not r:
            continue
        # ★ 只取到第一个「(」: 盗版站/破解的原因里带 " —— 平台处罚重灾区"，
        #   整句当 key 会把同一类拆成十几条，统计就失去意义了。
        key = r.split("(")[0].split("——")[0].strip()
        out[key] = out.get(key, 0) + 1
    return out
