"""标题工艺 —— 用本号真实阅读数据校准标题。

## 为什么需要它（2026-10-27 复盘）

流量结构决定了标题必须"可被认出"：
- mp 后台最近 120 天 22,739 次阅读里 **89.6% 来自公众号主页**（渠道 7），
  订阅消息只占 0.3%。读者是在主页列表里扫标题点进来的。
- 本号真正跑量的标题长这样：
  「身高差模拟器 附链接 【自取】」1147、「刺绣打字机直达链接入口」1122、
  「刹车小游戏|入口」959、「10.17野草助手复活版 2026 最新版｜口令一键安装」367。
- 洗稿模型写出来的是：
  「603条建议标了成本收益，这份指南PDF适合谁」、
  「Win11镜像瘦一半，Tiny11 Builder实测可用」。

统计最近 300 条成稿：标题含「入口/直达/附链接/自取」的只有 **16%**，
含资源核心词的只有 **32%**。问题不是文笔，而是把最有搜索/点击价值的词丢了。

## 本模块做三件事

1. `profile()`：从 `data/memory.db` 的 `read_snapshots` 学本号真实标题规律
   （带样本量；n<5 的规律不生效，避免把噪声当规律）；
2. `render_hint()`：把规律写成 prompt 里的一段**硬要求**；
3. `apply()`：出稿后做**确定性修补** —— 缺资源名就补、缺动作词就补。
   提示词写了三遍"必须带入口"模型仍会丢，所以最后必须有一道程序化的兜底。
"""
from __future__ import annotations

import re
import sqlite3
import statistics
from dataclasses import dataclass, field
from pathlib import Path

# 动作词：读者一眼看出"这里能拿到东西"，也是搜一搜/主页列表里的高频点击词
ENTRY_RE = re.compile(r"(入口|直达|附链接|自取|链接|获取|下载|地址)")
# 方括号标签：号 6 连发 3 天的「身高差模拟器 附链接 【自取】」跑了 1147/996/729，
# 带标签的 6 篇中位 366，不带的中位 13 —— 是实盘里最强的单条规律之一。
BRACKET_RE = re.compile(r"【[^】]{1,8}】")
# 纯观点式标题：这类标题把资源名丢了，主页列表里认不出是什么
EDITORIAL_RE = re.compile(
    r"(值不值得|值不值|怎么用|怎么玩|适合谁|拆解|实测|避坑|劝你|别靠猜|要不要|该不该)")

# 通用前缀/后缀：抽资源名时剥掉，只留专有名词
_PREFIXES = (
    "最近", "近期", "今日", "今天", "超火", "爆火", "火爆全网", "火爆", "全网",
    "美爆了", "绝美", "超美", "宝藏", "小众", "免费", "限时", "亲测", "最新",
    "新版", "重磅", "紧急", "分享一个", "推荐一个",
)
_SUFFIXES = (
    "最新版", "最新", "免费版", "免费", "入口", "直达", "附链接", "附教程",
    "教程", "下载", "获取", "链接", "地址", "自取", "完整版", "复活版",
    "更新", "可用", "测试可用", "来了", "来咯", "来啦", "分享", "推荐",
    "无广", "高清", "超清", "一键安装", "口令一键安装", "首次公布",
)
# 括号里是这些词 → 整段是补充说明，不是资源名的一部分
_GENERIC_BRACKET = re.compile(
    r"(附|下载|链接|获取|教程|入口|直达|自取|最新|免费|完整版|复制|提取码|"
    r"全文|官网|安装|更新|备注|点击)")

#: 标题长度上限：微信主页列表超过 30 字会被截断，"入口"可能正好被截掉
MAX_CHARS = 30
#: 低于这个长度，资源名/卖点都说不清
MIN_CHARS = 10


# ---------------------------------------------------------------- 资源名
def _clean_resource(text: str) -> str:
    """去掉通用前后缀，返回剩下的专有名词片段。"""
    t = (text or "").strip()
    for _ in range(3):
        changed = False
        for p in _PREFIXES:
            if t.startswith(p) and len(t) > len(p) + 1:
                t = t[len(p):]
                changed = True
        for s in _SUFFIXES:
            if t.endswith(s) and len(t) > len(s) + 1:
                t = t[:-len(s)]
                changed = True
        if not changed:
            break
    return t.strip(" -—_:：·.。[]【】()（）「」『』“”\"'|｜")


def _strip_brackets(text: str) -> str:
    """括号处理：内容是通用说明就整段删掉，是资源名就保留内容。"""
    def _br(m: re.Match) -> str:
        inner = (m.group(1) or "").strip()
        return "" if _GENERIC_BRACKET.search(inner) else inner

    return re.sub(r"[【（(\[]([^】）)\]]*)[】）)\]]", _br, text or "")


def resource_name(src_title: str) -> str:
    """从原标题抽「资源名」（专有名词），用于标题/封面的硬性保留。

    例：
      「最近爆火的高性价比人生指南PDF最新版（附下载链接）」→ 高性价比人生指南PDF
      「演唱会座位模拟器 入口直达链接 【自取】」        → 演唱会座位模拟器
      「【身高差模拟器】教程入口链接」                  → 身高差模拟器
      「21.2k Star | Win11 原版镜像8.9G，用这工具…」    → Win11 原版镜像8.9G
    """
    t = (src_title or "").strip()
    if not t:
        return ""
    # 书名号里通常就是资源名本身（影视/小说/游戏），优先取
    m = re.search(r"《([^》]{1,24})》", t)
    if m:
        core = _clean_resource(m.group(1)).lstrip("的")
        if len(core) >= 2:
            return core[:18].rstrip(" 的与和")
    # "21.2k Star | xxx" 这种前缀是热度背书，不是资源名
    t = re.sub(r"^\s*[\d.,]+\s*[kK]?\s*Star\s*[|｜]\s*", "", t)
    # ★ 关键词顺序: 先剥通用前缀 → 再处理括号 → 再切段 → 最后剥后缀。
    #   反过来的话 "（附下载链接）" 会把 "最新版" 挡在结尾，后缀永远剥不掉。
    t = _clean_resource(_strip_brackets(t))
    for part in re.split(r"[|｜，,！!？?：:；;]", t):
        cand = _clean_resource(_strip_brackets(part)).lstrip("的")
        if len(cand) >= 2:
            return cand[:18].rstrip(" 的与和")
    return ""


def has_entry(text: str) -> bool:
    return bool(ENTRY_RE.search(text or ""))


def _need_entry(src_title: str, require_entry: bool | None) -> bool:
    """要不要强制动作词。

    默认看原标题：原标题有「入口/直达/…」就要求，没有就不强求。
    调用方显式传 require_entry 时以调用方为准 —— 资源稿即使原标题没写
    "入口"，只要它有网盘链接，就该在标题里告诉读者"这里能拿到"。
    """
    return bool(require_entry) if require_entry is not None else has_entry(src_title)


def has_bracket(text: str) -> bool:
    return bool(BRACKET_RE.search(text or ""))


def is_editorial(text: str) -> bool:
    return bool(EDITORIAL_RE.search(text or ""))


def _norm(text: str) -> str:
    """比较用归一：去空白/标点、统一小写。"""
    return re.sub(r"[\s\W_]+", "", (text or "").lower())


def core_present(title: str, core: str) -> bool:
    """标题里有没有资源名。

    ★ 不能只做全文包含: 模型会把 "Win11 原版镜像8.9G" 写成 "Win11原版镜像"，
      也会把 "演唱会座位模拟器" 简写成 "座位模拟器"。规则：
      - 完整资源名包含，或
      - 资源名里有一段 ≥ max(5, 60% 长度) 的连续片段出现。
      这样 "座位模拟器"(5/8) 算认得出；"指南PDF"(5/11) 不算——"高性价比人生"
      才是这个名字的辨识点，丢了就认不出。
    """
    nt, nc = _norm(title), _norm(core)
    if not nc:
        return True
    if nc in nt:
        return True
    need = min(len(nc), max(5, int(len(nc) * 0.6)))
    for i in range(len(nc) - need + 1):
        if nc[i:i + need] in nt:
            return True
    return False


# ---------------------------------------------------------------- 本号画像
@dataclass
class TitleProfile:
    account_id: int = 0
    n: int = 0
    entry_n: int = 0
    entry_med: float = 0.0
    noentry_n: int = 0
    noentry_med: float = 0.0
    bracket_n: int = 0
    bracket_med: float = 0.0
    nobracket_med: float = 0.0
    samples: list[tuple[str, int]] = field(default_factory=list)

    @property
    def entry_worth(self) -> bool:
        """带动作词的标题明显更好吗（样本≥5 且中位阅读至少高 30%）。"""
        return (self.entry_n >= 5 and self.noentry_n >= 5
                and self.entry_med >= max(self.noentry_med * 1.3, 10))

    @property
    def bracket_worth(self) -> bool:
        return (self.bracket_n >= 5 and self.n - self.bracket_n >= 5
                and self.bracket_med >= max(self.nobracket_med * 1.5, 50))

    def summary(self) -> str:
        if not self.n:
            return "无本号阅读数据"
        bits = [f"{self.n} 篇"]
        if self.entry_n and self.noentry_n:
            bits.append(f"带动作词 {self.entry_n} 篇/中位 {self.entry_med:.0f}"
                        f" vs 不带 {self.noentry_n} 篇/中位 {self.noentry_med:.0f}")
        if self.bracket_n:
            bits.append(f"带方括号标签 {self.bracket_n} 篇/中位 {self.bracket_med:.0f}")
        return "；".join(bits)


def _snapshot_rows(account_id: int | None, days: int) -> list[tuple[str, int]]:
    """读已发布阅读快照（按 msg_id 去重，阅读取累计最大值）。读不到返回空。"""
    try:
        from pipeline.memory import memory_path

        p = memory_path()
    except Exception:  # noqa: BLE001
        return []
    if not Path(p).exists():
        return []
    sql = ("SELECT account_id, msg_id, item_idx, title, MAX(total_reads) AS reads "
           "FROM read_snapshots")
    args: list = []
    where = ["snap_date >= date('now', 'localtime', ?)"]
    args.append(f"-{max(int(days), 1)} day")
    if account_id:
        where.append("account_id=?")
        args.append(int(account_id))
    sql += " WHERE " + " AND ".join(where)
    # ★ 按 msg_id 去重，而不是按标题：同一个标题可能发过多次（举例「身高差模拟器
    #   附链接【自取】」连发 3 天），按标题会把 3 次验证压成 1 条样本。
    sql += " GROUP BY account_id, msg_id, item_idx, title"
    try:
        c = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        rows = c.execute(sql, tuple(args)).fetchall()
        c.close()
    except Exception:  # noqa: BLE001
        return []
    out = []
    for _aid, _mid, _idx, title, reads in rows:
        if title:
            out.append((str(title), int(reads or 0)))
    return out


def profile(account_id: int | None, days: int = 120) -> TitleProfile:
    rows = _snapshot_rows(account_id, days)
    p = TitleProfile(account_id=int(account_id or 0), n=len(rows))
    if not rows:
        return p
    entry = [r for t, r in rows if has_entry(t)]
    noentry = [r for t, r in rows if not has_entry(t)]
    brackets = [r for t, r in rows if has_bracket(t)]
    nobrackets = [r for t, r in rows if not has_bracket(t)]
    p.entry_n, p.noentry_n = len(entry), len(noentry)
    p.entry_med = float(statistics.median(entry)) if entry else 0.0
    p.noentry_med = float(statistics.median(noentry)) if noentry else 0.0
    p.bracket_n = len(brackets)
    p.bracket_med = float(statistics.median(brackets)) if brackets else 0.0
    p.nobracket_med = float(statistics.median(nobrackets)) if nobrackets else 0.0
    ranked = sorted(rows, key=lambda x: -x[1])
    # 只留结构参考，不鼓励照抄原句；同名标题（连发多天）只留一条
    seen_titles: set[str] = set()
    samples: list[tuple[str, int]] = []
    for title, reads in ranked:
        key = _norm(title)
        if not key or key in seen_titles:
            continue
        seen_titles.add(key)
        samples.append((title, reads))
        if len(samples) >= 3:
            break
    p.samples = samples
    return p


# ---------------------------------------------------------------- prompt 提示
def render_hint(account_id: int | None, src_title: str,
                prof: TitleProfile | None = None,
                require_entry: bool | None = None) -> str:
    """写成注入 prompt 的一段硬要求。"""
    core = resource_name(src_title)
    p = prof if prof is not None else profile(account_id)
    need_entry = _need_entry(src_title, require_entry)
    lines = ["【标题硬性要求（否则不合格）】"]
    if core:
        lines.append(f"- 资源名「{core}」必须原样出现在标题里。"
                     f"不要写成“这个工具/这份资料/它”。")
        lines.append(f"- 正文里提到它时也用「{core}」称呼，"
                     f"不要把标题整句当成工具名（会出现“有个叫『……』的工具”这种别扭句子）。")
    if need_entry:
        lines.append("- 标题必须带一个动作词：入口 / 直达 / 附链接 / 自取 / 链接。")
    if p.entry_worth:
        lines.append(f"- 本号实测：带动作词的标题阅读中位 {p.entry_med:.0f}，"
                     f"不带的 {p.noentry_med:.0f}（各 {p.entry_n}/{p.noentry_n} 篇）。"
                     f"这次必须带。")
    if p.bracket_worth:
        lines.append(f"- 本号实测：带【自取】这类方括号标签的标题阅读中位 "
                     f"{p.bracket_med:.0f}（{p.bracket_n} 篇），明显更高，建议带上。")
    lines.append(f"- 长度 {MIN_CHARS}-{MAX_CHARS} 字。不要只写“值不值得/怎么用/适合谁”"
                 f"这类评测标题 —— 读者在主页列表里认不出是什么资源就不会点。")
    if p.samples:
        # 不要把"这篇稿子自己的原标题"当示例喂回去，否则等于暗示模型照抄
        own = _norm(src_title)
        ex_titles = [t for t, _ in p.samples if _norm(t) != own][:2]
        if ex_titles:
            ex = "；".join(f"「{t[:28]}」" for t in ex_titles)
            lines.append(f"- 本号跑量标题示例（只参考结构，禁止照抄原句）：{ex}")
    return "\n".join(lines)


# ---------------------------------------------------------------- 正文称呼
_QUOTE_RES = (
    re.compile(r"「([^」]{2,80})」"),
    re.compile(r"“([^”]{2,80})”"),
)


def clean_body_names(text: str, core: str) -> tuple[str, int]:
    """把正文里"把标题整句当资源名"的写法收敛成资源名。

    实测：模型会在正文写「有个叫『演唱会座位模拟器抢票前先看视角再下单』的工具」——
    引号里是整句标题，读起来像机器拼的。只处理引号内容里**包含资源名且明显更长**
    的情况；《我的女友景甜》这种资源名本身不会被误伤。
    """
    if not text or not core:
        return text, 0
    n = 0
    out = text
    for rx in _QUOTE_RES:
        def _rep(m: re.Match) -> str:
            nonlocal n
            inner = m.group(1)
            whole = m.group(0)
            if core in inner and len(inner) > len(core) + 4:
                n += 1
                return whole[0] + core + whole[-1]
            return whole

        out = rx.sub(_rep, out)
    return out, n


# ---------------------------------------------------------------- 出稿后修补
_SUFFIX_BY_SLOT = ("（入口）", "｜附链接", " 入口直达")


def audit(title: str, src_title: str, prof: TitleProfile | None = None,
          require_entry: bool | None = None) -> list[str]:
    """检查标题是否丢了资源名/动作词，返回问题列表（空 = 合格）。"""
    t = (title or "").strip()
    issues: list[str] = []
    if not t:
        return ["标题为空"]
    core = resource_name(src_title)
    if core and not core_present(t, core):
        issues.append(f"缺资源名「{core}」")
    if _need_entry(src_title, require_entry) and not has_entry(t):
        issues.append("缺动作词(入口/直达/附链接/自取)")
    if len(t) > MAX_CHARS:
        issues.append(f"标题 {len(t)} 字，超过 {MAX_CHARS} 字会被列表截断")
    elif len(t) < MIN_CHARS:
        issues.append(f"标题只有 {len(t)} 字，信息量不足")
    if _norm(t) == _norm(src_title):
        issues.append("标题与原标题完全一致")
    if (prof is not None and prof.bracket_worth and not has_bracket(t)
            and len(t) + len("【自取】") <= MAX_CHARS):
        issues.append("本号带【自取】标签的标题跑得更好")
    return issues


def _selling_point(title: str, core: str) -> str:
    """从模型标题里抽一句可用的卖点（去掉资源名/动作词/评测套话）。"""
    s = title or ""
    # ★ 只替换完整资源名不够: 模型会把 "演唱会座位模拟器" 简写成 "座位模拟器"。
    #   把资源名里 4 字以上的片段也一起清掉，否则拼出来会出现两遍同一个名字。
    for k in (6, 5, 4):
        for i in range(max(len(core) - k + 1, 0)):
            s = s.replace(core[i:i + k], " ")
    for junk in (core, "值不值得", "值不值", "怎么用", "怎么玩", "适合谁",
                 "拆解", "实测", "避坑", "这份", "这个", "它", "？", "?"):
        s = s.replace(junk, " ")
    s = ENTRY_RE.sub(" ", s)
    s = re.sub(r"[｜|：:，,。！!；;、\s]+", " ", s).strip()
    s = re.sub(r"^(是|的|了|能|可以|就|也|还)+", "", s)
    # 清掉残留的资源名前缀（"演唱会座位模拟器" 简写后常剩 "演唱会"）
    if len(core) > 3 and s.startswith(core[:3]):
        s = s[len(core[:3]):].lstrip(" 的")
    # 不在这里硬截断: 交给 _clip 按长度上限剪，避免把英文单词砍成两半
    return _clip(s, 24)


def _clip(text: str, room: int) -> str:
    """按字数截断，但不要把一个英文单词砍成两半（封面/标题都很难看）。"""
    t = (text or "").strip()
    if room <= 0:
        return ""
    if len(t) <= room:
        return t
    cut = t[:room]
    # 截断处还是英文字母 → 回退到上一个空格，避免 "Tiny11 Builde" 这种断词
    if cut and re.match(r"[A-Za-z0-9]", cut[-1]) and re.search(r"[A-Za-z0-9]", t[room:room + 1] or ""):
        sp = cut.rfind(" ")
        if sp >= 0:
            cut = cut[:sp]
        else:
            # 整个卖点就是一个超长英文单词（如 WinDynamicDesktop），
            # 宁可不要这句，也不要在标题里留 "WinDynamicDeskto"
            return ""
    return cut.rstrip(" 的与和｜|，,：:")


def _tidy_title(text: str) -> str:
    """收尾清理：去掉裁剪切出来的空括号/空分隔符。"""
    t = (text or "").strip()
    t = re.sub(r"[【（(\[「]\s*[】）)\]」]", "", t)
    t = re.sub(r"([｜|，,：:])\s*(?=[｜|，,：:]|$)", "", t)
    t = re.sub(r"\s{2,}", " ", t)
    return t.strip(" ｜|，,：:")


def compose(title: str, src_title: str, prof: TitleProfile | None = None,
            slot: int = 0, require_entry: bool | None = None) -> str:
    """确定性地把标题补成"资源名 + 卖点 + 动作词"，并控制在长度上限内。"""
    core = resource_name(src_title)
    t = (title or "").strip()
    entry_needed = _need_entry(src_title, require_entry)
    suffix = _SUFFIX_BY_SLOT[slot % len(_SUFFIX_BY_SLOT)]

    selling = ""
    if core and core_present(t, core):
        # 资源名还在 → 保留模型原本的表达，只补缺的动作词
        base = t
        need_suffix = entry_needed and not has_entry(t)
    else:
        # 资源名被写丢 → 用原标题里的资源名重起一句，卖点取模型那句
        selling = _selling_point(t, core)
        base = core or t
        need_suffix = entry_needed and not has_entry(base) and not has_entry(selling)

    out = f"{base}｜{selling}" if selling else base
    if need_suffix:
        out += suffix

    # 长度控制：优先砍卖点，资源名和动作词必须在
    if len(out) > MAX_CHARS:
        if core and core_present(out, core):
            head = core + (suffix if entry_needed and not has_entry(core) else "")
            room = MAX_CHARS - len(head) - 1
            extra = selling or _selling_point(t, core)
            tail = _clip(extra, max(room, 0))
            out = f"{head}｜{tail}" if tail else head[:MAX_CHARS]
        else:
            out = _clip(out, MAX_CHARS)

    # 本号方括号偏好：还有空间就带【自取】
    if prof is not None and prof.bracket_worth and not has_bracket(out):
        tag = "【自取】"
        if len(out) + len(tag) <= MAX_CHARS:
            out = out + tag

    # 绝不能和原标题一模一样（dedup 会判重）
    out = _tidy_title(out)
    if _norm(out) == _norm(src_title):
        alt = _SUFFIX_BY_SLOT[(slot + 1) % len(_SUFFIX_BY_SLOT)]
        out = _tidy_title(_clip((core or out) + alt, MAX_CHARS))
    return out


def apply(title: str, src_title: str, account_id: int | None = None,
          prof: TitleProfile | None = None, slot: int = 0,
          require_entry: bool | None = None) -> tuple[str, list[str]]:
    """出稿后调用：合格就原样返回，不合格就补。返回 (标题, 修补前的问题)。"""
    p = prof if prof is not None else profile(account_id)
    issues = audit(title, src_title, p, require_entry)
    if not issues:
        return title, []
    return compose(title, src_title, p, slot, require_entry), issues
