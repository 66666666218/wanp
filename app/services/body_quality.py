# -*- coding: utf-8 -*-
"""正文排版体检与修复 —— 只管"读者看起来像不像人写的",不管合规。

合规是 `content_guard`(引流动作)和 `rewriter.risky_hit`(高危词)的事;
这里管的是**发出去丢人的那些毛病**:

| 毛病 | 长什么样 | 怎么来的 |
|---|---|---|
| 悬空引导句 | `需要的自己转存,地址在这:` + 空行 | 去链化剥掉 URL,留下的引子没人管 |
| 空行连片 | 三段之间 4~5 个换行 | 剥链/剥段落后没折叠 |
| CTA 重复 | 两遍"去主页简介自取" | LLM 自己写了一句,封口又追加一句 |
| 零宽超密 | 正文 5% 是不可见字符 | 旧混淆密度 0.3 的存量 |

## 为什么单独一个模块
去链化在 `rewriter`、发布前卫生在 `publisher`。放任何一边都会让另一边
反向依赖(rewriter 被 publisher 依赖)。这里两边都只依赖本模块。

## 一条纪律:fix_* 只做**确定性**变换
不调模型、不随机、不删有信息的句子。同一份文本跑两次结果必须一致 ——
否则发布会每次改一遍正文,日志里永远分不清"哪次才是最终版"。
"""
from __future__ import annotations

import re

from app.services.obfuscator import ZW_RATIO_MAX, strip_zw, zw_ratio

#: 一行里"引出链接"的引导词。剥链后若整行只剩这些,就是悬空引子。
_LEAD_TOKENS = ("链接", "传送门", "地址", "资源", "网盘", "下载", "获取",
                "自取", "领取", "提取码", "提取", "入口", "方式", "在这里",
                "在这", "如下")

#: 引导词 + 修饰 + 冒号收尾:`地址在这:` / `链接如下:` / `下载地址:`
_LEADONLY_RE = re.compile(
    r"^[（(【\[]?(?:" + "|".join(_LEAD_TOKENS) + r")[^。！？!?：:\n]{0,12}[:：]\s*$")

#: 句末标点(用来切最后一个分句)
_SENT_END = "。！？!?；;"
_CLAUSE_SEP = "，,、"

#: **行内**残留的引导片段(2026-11-20)。剥链后 URL 没了,但"链接在这:"留在
#: 句子中间 —— 实测素材 #45:`资料都整理好放网盘里了,链接在这: 需要的拿走,
#: 转存到自己盘里再慢慢挑…`。行尾判定(下面那套)抓不到它:它不是整行引导,
#: 也不在行尾。读者看到的是"你要给链接又没给"。
#: ★ 只认 链接/传送门/地址 三个词(它们后面本来就该跟 URL);**不认**
#:   `提取码:` `资源:` `步骤如下:` —— 那些后面跟的是正文信息,删了就丢内容。
_INLINE_LEAD_RE = re.compile(
    r"\s*(?:链接|传送门|地址)\s*(?:在这|在这里|在下面|在下边|如下|看这里)?"
    r"\s*[:：，,]\s*")

#: 尾部 CTA 识别:出现这些词即认为正文自己已经给了**获取指向**。
#: ★ 不含"评论区"/"私信":"评论区唠唠"是互动话术不是获取指引,"私信"本身
#:   是引流风险词 —— 拿它当"已有 CTA"会让真正缺指引的稿子蒙混过关。
_CTA_HINTS = ("主页", "简介", "签名", "资料站", "自取", "领取")
#: 尾部免责声明识别。★ 不用裸"侵权"(正文讨论侵权很正常),要成句线索。
_DISCLAIMER_HINTS = ("侵删", "仅供学习", "请勿商用", "禁止商用",
                     "支持正版", "来源网络", "如有侵权")

#: 连续空行上限(段落之间留 1 个空行 = 2 个换行)
_MAX_NEWLINES = 2


def collapse_blank_lines(text: str, max_newlines: int = _MAX_NEWLINES) -> str:
    """把连续空行折叠到 `max_newlines` 个换行,并去掉首尾空白。"""
    s = re.sub(r"\n{%d,}" % (max_newlines + 1), "\n" * max_newlines, text or "")
    return s.strip("\n").strip()


def _tidy_lead_line(line: str) -> str:
    """修一行"剥完 URL 之后剩下的残句"。

    三种情况:
    - 整行只有引导(`地址在这:`)      → 整行删掉(没有信息)
    - 行尾挂着引导(`...自己转存,地址在这:`) → 砍掉最后一个分句,补句号
    - 行中间被掏空(`资料在 ... 自取吧`)     → 只清掉多余空格
    """
    s = line.rstrip()
    bare = s.strip()
    if not bare:
        return ""
    # ★ 行内悬空引导先清(2026-11-20):只在**被剥过 URL 的行**上调用,所以
    #   "链接在这:" 这种引子此时已经不可能指向任何真实链接,留着只会让读者
    #   以为下面该有链接。删完顺手收一下因此产生的"两个逗号"/"句首逗号"。
    if _INLINE_LEAD_RE.search(s):
        # ★ 换成"，"而不是""（2026-11-20 实测）:直接删会把两个分句粘成
        #   "…放网盘里了需要的拿走"，读起来像漏字。留一个逗号再收重。
        s = _INLINE_LEAD_RE.sub("，", s)
        s = re.sub(r"^\s*[，,、]\s*", "", s)
        s = re.sub(r"[，,]\s*[，,、]", "，", s)
        s = re.sub(r"[ \t]{2,}", " ", s)
        bare = s.strip()
        if not bare or bare in ("，", ","):
            return ""
    if not bare.endswith((":", "：")):
        # 掏空处会留下成串空格或悬空标点,收一下
        s = re.sub(r"[ \t]{2,}", " ", re.sub(r"\s+([,，。；;、])", r"\1", s))
        # ★ 行尾孤零零一个逗号:剥链前它是"…,地址在这:URL"的中间分句,
        #   剥完就剩 `…自己转存,`。补句号,别让它悬在半空。
        if s.endswith((",", "，", "、", "；", ";")):
            s = s[:-1] + "。"
        return s
    if _LEADONLY_RE.match(bare):
        return ""
    # 行尾挂引导:从最后一个分句边界砍掉
    cut = max(bare.rfind(c) for c in (_CLAUSE_SEP + _SENT_END))
    if cut > 0:
        return bare[:cut] + "。"
    # ★ 不是纯引导、也没有可分句 —— **原样留着**。以前这里返回 "" 会把
    #   "记住三件事:"这种正常收尾整行删掉(全量扫存量正文时必现)。
    return bare


def tidy_after_delink(text: str, touched: set[int] | None = None) -> str:
    """`touched` 给定时只修这些行号(去链时记录),否则全量扫。

    ★ 为什么要行号:正文里 `步骤如下:` 后面跟列表是正常写法,全量扫会误删。
      只有"刚刚被剥过 URL"的行才值得怀疑。
    ★ 为什么还要看**上一行**(2026-11-20):实际素材里 URL 常常单独占一行
      (`地址在这:` ⏎ `https://pan...`),被剥空的是 URL 那行,而真正该删的
      "地址在这:"在**上一行**、本身不含 URL。只修 touched 行会把它留下。
      扩展条件收紧到"上一行是纯引导词+冒号",不是无脑往前看。
    """
    lines = (text or "").split("\n")
    if touched is None:
        idxs = range(len(lines))
    else:
        idxs = set(touched)
        for i in list(touched):
            j = i - 1
            while j >= 0 and not lines[j].strip():
                j -= 1
            if j >= 0 and _LEADONLY_RE.match(lines[j].strip()):
                idxs.add(j)
        idxs = sorted(idxs)
    for i in idxs:
        if 0 <= i < len(lines):
            lines[i] = _tidy_lead_line(lines[i])
    return collapse_blank_lines("\n".join(lines))


def tail(text: str, n: int = 220) -> str:
    """尾部窗口(CTA/声明只在文末才算数,正文中间提一句不算)。"""
    return strip_zw(text or "")[-n:]


def has_cta(text: str) -> bool:
    return any(h in tail(text) for h in _CTA_HINTS)


def has_disclaimer(text: str) -> bool:
    return any(h in tail(text) for h in _DISCLAIMER_HINTS)


def lint(text: str, *, require_cta: bool = False,
         require_disclaimer: bool = False) -> list[dict]:
    """体检。返回 `[{"kind","level","detail"}]`,空列表 = 没毛病。

    `level`: `bad` = 明显丢人/结构坏了;`warn` = 值得记一笔。
    ★ 只报告,不做决定 —— 拦不拦由调用方按平台/通道决定(开放接口和
      协议路的容忍度不一样)。

    ⚠️ `require_disclaimer` **不要再传 True**(2026-11-23)。免责声明
    ("仅供学习/侵删/请支持正版")在平台侧读作**盗版自认**,不是保护。
    参数留着只为兼容既有调用,新代码一律不传;正文里出现该声明由
    `risk_rules.scan` 判 `rewrite` 并要求删。
    """
    s = text or ""
    out: list[dict] = []

    plain = strip_zw(s)
    if len(plain.strip()) < 40:
        out.append({"kind": "too_short", "level": "bad",
                    "detail": f"正文只有 {len(plain.strip())} 字符"})

    r = zw_ratio(s)
    if r > ZW_RATIO_MAX:
        out.append({"kind": "zw_high", "level": "warn",
                    "detail": f"零宽占比 {r:.1%} > {ZW_RATIO_MAX:.0%}"})

    if re.search(r"\n{3,}", s):
        out.append({"kind": "blank_run", "level": "warn",
                    "detail": "存在连续空行"})

    # 悬空引导:任何一行只剩引导词+冒号,或全篇以冒号收尾
    dangling = [ln.strip() for ln in plain.split("\n")
                if ln.strip() and _LEADONLY_RE.match(ln.strip())]
    if dangling:
        out.append({"kind": "dangling_leadin", "level": "bad",
                    "detail": f"悬空引导句 {len(dangling)} 处,例:{dangling[0][:24]}"})
    if plain.strip().endswith((":", "：")):
        out.append({"kind": "end_with_colon", "level": "bad",
                    "detail": "正文以冒号结尾"})

    if require_cta and not has_cta(plain):
        out.append({"kind": "no_cta", "level": "warn",
                    "detail": "文末没有获取指引"})
    if require_disclaimer and not has_disclaimer(plain):
        out.append({"kind": "no_disclaimer", "level": "warn",
                    "detail": "文末没有免责声明"})
    return out


#: ★ 编造数据特征(2026-11-27)。「我见过80%的人死在3月的资料囤积症」
#:   里的 80% 是模型自己编的 —— 读者拿它对号入座,一眼就假。
#:   质量分只提示不拦,所以这里宁可宽一点;硬拦仍由 `risk_rules` 负责。
_FABRICATED_NUM_RE = re.compile(r"\d{1,3}\s*%|百分之\s*\d{1,3}")

#: 模板开头/收尾 —— 人设轮换救不了句子撞车,必须从文本侧看得见
#: ★ 用 search 而非 match:实际稿子里套话常在第二分句
#:   (「考研全年时间线,说点大实话:」),锚死行首会漏。
_CLICHE_OPEN_RE = re.compile(
    r"(?:说点实在的|说几句大实话|说点大实话|先说结论|"
    r"我踩过的坑你别踩|别等[^，。\n]{0,12}才反应过来)")
_CLICHE_TAIL_RE = re.compile(r"(?:就这些[,，]?想到再补|想到再补|话不多说)$")
_OVERUSED_CTA = "我按几类理了一遍"
_CLICKBAIT_RE = re.compile(r"震惊|必看|不看后悔|惊呆|速看|最后一天|全网最")

#: lint 的 kind → 扣分。与 `worst` 的 bad/warn 分级**解耦**:
#: 排版坏了不代表内容差,内容差也不代表排版坏,质量分要把两者都看见。
_LINT_DEDUCT = {
    "too_short": 25, "zw_high": 12, "blank_run": 5,
    "dangling_leadin": 20, "end_with_colon": 12, "no_cta": 3,
}


def score(text: str, *, title: str = "") -> dict:
    """文案质量评分 0-100(只评分,不做决定)。

    ★ 为什么要有分:原来只有 `lint()` 的 bad/warn 二分,看板上一片
      "没告警"不等于文案好 —— 换皮重发、编造百分比、套话开头全都
      不触发 lint。用户要"能看到质量",就得有一个能排序的数字。

    返回 `{"score": int, "level": "good|fair|poor", "issues": [...]}`。
    `issues` 每项带 `deduct`,方便回溯分是怎么扣掉的。
    """
    s = text or ""
    plain = strip_zw(s)
    issues: list[dict] = []
    left = 100

    def deduct(kind: str, detail: str, points: int) -> None:
        nonlocal left
        left -= points
        issues.append({"kind": kind, "detail": detail, "deduct": points})

    for p in lint(s):
        deduct(p["kind"], p["detail"], _LINT_DEDUCT.get(p["kind"], 5))

    if _FABRICATED_NUM_RE.search(plain):
        deduct("fabricated_number", "正文出现具体百分比/数字,疑似编造", 12)
    if _CLICHE_OPEN_RE.search(plain[:40]):
        deduct("cliche_open", "开头是套话,与其他帖撞句", 10)
    if _CLICHE_TAIL_RE.search(plain.rstrip()):
        deduct("cliche_tail", "结尾是套话", 6)
    if _OVERUSED_CTA in plain:
        deduct("overused_cta", f"用了用烂的句式「{_OVERUSED_CTA}」", 8)
    if len(re.findall(r"需要的(?:拿走|自取)|整理好了|自取", plain)) >= 3:
        deduct("cta_spam", "同一类获取话术重复 3 次以上", 8)
    if has_disclaimer(plain):
        deduct("disclaimer", "含免责声明(平台侧读作盗版自认)", 10)
    if _CLICKBAIT_RE.search(title or ""):
        deduct("clickbait", "标题含标题党/极限词", 10)

    left = max(0, left)
    level = "good" if left >= 85 else ("fair" if left >= 70 else "poor")
    return {"score": left, "level": level, "issues": issues}


def worst(problems: list[dict]) -> str:
    """最严重级别(`bad` > `warn` > 空串),给调用方一行判断用。"""
    if any(p["level"] == "bad" for p in problems or ()):
        return "bad"
    if problems:
        return "warn"
    return ""


def summary(problems: list[dict]) -> str:
    return "; ".join(f"{p['kind']}({p['detail']})" for p in problems or ())
