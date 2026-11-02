"""服务端内容策略（只依赖标准库）。

这是 license-server 的权威判定，规则与客户端 `pipeline/filters.py` /
`pipeline/compliance.py` 保持一致；客户端只负责展示，生成必须拿服务端
签名的 decision_token。

返回 verdict:
- allow: 无红线、无极限词
- hold:  有广告法极限词（可生成，但发布前需人工确认）
- deny:  影视/短剧/文档搬运/诱导/收益承诺等硬红线
"""
from __future__ import annotations

import re

POLICY_VERSION = "2026-11-02"

# ---------------- 内容红线（同 pipeline/filters.py） ----------------
FILM_STRONG = (
    "短剧", "微短剧", "电视剧", "连续剧", "网剧", "番剧", "美剧", "韩剧", "日剧",
    "泰剧", "港剧", "台剧", "综艺", "纪录片", "追剧", "影视", "剧场版",
    "高清中字", "蓝光原盘", "超前点播", "预告片", "片花",
    "无雾版", "无雾", "无删减", "未删减",
)
FILM_EPISODE = (
    r"第\s*[0-9一二三四五六七八九十百]+\s*[集话話]",
    r"第\s*[0-9一二三四五六七八九十]+\s*季",
    r"\d+\s*[-~—至]\s*\d+\s*[集话話]",
    r"\d+\s*[集话話]\s*(全|完)",
    r"更新至\s*\d+",
    r"\d{2,3}\s*分钟",
)
DOC_STRONG = (
    "电子书", "epub", "mobi", "扫描版", "影印版", "扫描件",
    "资料包", "资料合集", "题库", "讲义", "课件", "真题",
    "教材pdf", "课本pdf", "答案pdf",
)
DOC_PAGES = (
    r"\d{2,4}\s*页",
    r"共\s*\d{2,4}\s*页",
    r"[一二三四五六七八九十]百[一二三四五六七八九十]?\s*多?\s*页",
    r"[一二三四五六七八九十]千[一二三四五六七八九十百]?\s*多?\s*页",
    r"[一二三四五六七八九十]十[一二三四五六七八九几]?\s*多?\s*页",
)
FILM_WEAK = (
    "动漫", "动画片", "电影", "全集", "完结", "连载中", "大结局", "番外",
    "未删减", "无删减", "完整版", "一口气", "熬夜", "上头", "刷剧", "看剧",
    "剧集", "剧情", "男主", "女主", "演技", "古偶", "嗑", "磕", "红果",
)
DOC_WEAK = (
    "资料", "文档", "pdf", "电子版", "汇总", "大全", "大全集",
    "知识点", "笔记", "整理", "合集", "打印",
)
FILM_EXEMPT = ("壁纸", "头像", "表情包", "背景图", "插画", "海报", "贴纸",
               "图片", "图片集", "照片", "素材图")
DOC_EXEMPT = ("模板", "模版", "范本", "样表", "表单")

_film_strong_rx = re.compile("|".join(re.escape(w) for w in FILM_STRONG), re.I)
_film_ep_rx = re.compile("|".join(FILM_EPISODE), re.I)
_film_weak_rx = re.compile("|".join(re.escape(w) for w in FILM_WEAK), re.I)
_doc_strong_rx = re.compile("|".join(re.escape(w) for w in DOC_STRONG), re.I)
_doc_pages_rx = re.compile("|".join(DOC_PAGES), re.I)
_doc_weak_rx = re.compile("|".join(re.escape(w) for w in DOC_WEAK), re.I)

# ---------------- 合规（同 pipeline/compliance.py） ----------------
AD_WORDS = [
    "国家级", "世界级", "全球第一", "全国第一", "最先进", "最高级", "最高端",
    "最佳", "最好", "最强", "最优", "最便宜", "最低价", "最流行", "最受欢迎",
    "第一品牌", "销量第一", "排名第一", "顶级", "极致", "绝对", "百分百",
    "100%", "百分百有效", "永久免费", "永久有效", "终身免费", "终身有效",
    "100%有效", "永不", "彻底根治", "唯一", "独家首发", "史上最强", "史无前例",
    "无与伦比", "前所未有", "perfect", "NO.1",
]
INDUCE_PATTERNS = [
    (r"转发到\s*\d+\s*个群", "诱导转发"),
    (r"分享给\s*\d+\s*(个|位)(好友|人)", "诱导分享"),
    (r"关注(后|即可)?(回复|领取|获取)", "诱导关注"),
    (r"(点赞|在看)\s*(满|超过)\s*\d+", "诱导点赞"),
    (r"回复\s*[「\"']?[\w一-龥]{1,8}[」\"']?\s*(领取|获取|下载)", "诱导回复"),
    (r"点击(阅读原文|领取|下方)", "外部引导"),
    (r"加(微信|VX|vx|QQ)\s*[:：]?\s*\w+", "导流到私域"),
]
RISKY_PATTERNS = [
    (r"(治疗|治愈|根治|药到病除|包治)", "医疗夸大"),
    (r"(稳赚|保本|零风险|包赚|日入过万|月入十万)", "收益承诺"),
]
SAFE_CONTEXT = [
    ("最好", r"(先|再|查|问|确认|核实|提前|别|不要|还是|记得|尽量|能|把|多|自己|"
             r"手动|去|看|留|等|做|用[^，。]{0,4}之前|在[^，。]{0,8}前|"
             r"在[^，。]{0,10}(下|环境|情况|时候))", None),
    ("第一", r"(次|步|天|轮|批|年|学期|个?星期|周|口|手|现场|印象|反应|时间)", None),
    ("绝对", r"(不|没|无法|不能)", None),
    ("唯一", r"((的)?(办法|途径|来源|出路|选择)?是)", None),
    ("治愈", r"(系|感|风|色|向|画|图|动漫|风格|氛围|音|歌|笑|故事|美食|值|力|"
            r"$|[，。！？、；…）\n\]】〕」》])",
     r"(可以|可|能够|能|无法|难以|彻底|根治)$"),
]


def _hits(rx: re.Pattern, text: str) -> list[str]:
    return list(dict.fromkeys(m.group(0) for m in rx.finditer(text)))


def _has(text: str, words: tuple[str, ...]) -> str:
    low = text.lower()
    for w in words:
        if w.lower() in low:
            return w
    return ""


def blocked_reason(title: str) -> str | None:
    title = (title or "").strip()
    if not title:
        return None
    visual = _has(title, FILM_EXEMPT)
    m = _film_strong_rx.search(title)
    if m:
        return f"影视/短剧类内容(命中「{m.group(0)}」)"
    m = _film_ep_rx.search(title)
    if m:
        return f"影视/短剧类内容(集数特征「{m.group(0)}」)"
    if not visual:
        w = _hits(_film_weak_rx, title)
        if len(w) >= 2:
            return f"影视/短剧类内容(语境词: {'/'.join(w[:3])})"
    m = _doc_strong_rx.search(title)
    if m:
        return f"文档/资料搬运类内容(命中「{m.group(0)}」)"
    m = _doc_pages_rx.search(title)
    if m:
        return f"文档/资料搬运类内容(页数特征「{m.group(0)}」)"
    if not _has(title, DOC_EXEMPT):
        w = _hits(_doc_weak_rx, title)
        if len(w) >= 2:
            return f"文档/资料搬运类内容(语境词: {'/'.join(w[:3])})"
    return None


def _safe_positions(text: str) -> set[int]:
    safe: set[int] = set()
    for word, suf, bad_prefix in SAFE_CONTEXT:
        for m in re.compile(re.escape(word) + suf).finditer(text or ""):
            if bad_prefix and re.search(bad_prefix, (text or "")[:m.start()]):
                continue
            safe.add(m.start())
    return safe


def compliance_reasons(text: str) -> tuple[str, list[str]]:
    """返回 (level, reasons)。level: clean/warn/block。"""
    text = text or ""
    safe = _safe_positions(text)
    ad: list[str] = []
    for w in AD_WORDS:
        for m in re.finditer(re.escape(w), text):
            if m.start() in safe:
                continue
            if w not in ad:
                ad.append(w)
            break
    induce: list[str] = []
    risky: list[str] = []
    for pat, name in INDUCE_PATTERNS:
        for m in re.finditer(pat, text):
            induce.append(f"{name}「{m.group(0)[:20]}」")
    for pat, name in RISKY_PATTERNS:
        for m in re.finditer(pat, text):
            if m.start() in safe:
                continue
            risky.append(f"{name}「{m.group(0)[:20]}」")
    if induce or risky:
        return "block", induce + risky
    if ad:
        return "warn", [f"广告法极限词「{'/'.join(ad[:6])}」"]
    return "clean", []


def evaluate(title: str, content: str = "") -> tuple[str, list[str]]:
    """服务端权威判定：返回 (allow/hold/deny, reasons)。"""
    reason = blocked_reason(title)
    if reason:
        return "deny", [reason]
    level, reasons = compliance_reasons(f"{title}\n{content}")
    if level == "block":
        return "deny", reasons
    if level == "warn":
        return "hold", reasons
    return "allow", []
