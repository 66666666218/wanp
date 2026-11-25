"""智能决策引擎 —— 「今天该发什么、发几版、用什么风格」

对接 redian 的监听结果, 对每篇候选做**多因子打分 + 硬性拦截**, 输出三选一:

    publish  值得发(分数过线 + 无拦截 + 还有配额)
    hold     存着 —— 分数不够高, 或今天配额已满, 或等信号变强
    skip     不值得发(已发过 / 冷却中 / 没我方盘链 / 标题踩硬红线)

八个基础因子 + 热度窗口 + 数据记忆(加权求和 0-100):

| 因子 | 权重 | 信号来源 | 为什么它能决定"该不该发" |
|---|---|---|---|
| 需求强度 | 0.26 | 闲鱼/迅雷群/B站网盘榜（关闲鱼后约 1.1 万条） | 有人在卖/在群里要是真需求 |
| 供给热度 | 0.14 | 同一盘链被多少篇文章引用 | 全网都在发同一资源 = 已被市场验证 |
| 对标验证 | 0.14 | 原文 read_num | 对标号发它跑出量 = 受众认 |
| 变现力   | 0.14 | 我方盘链条数 + 资源类型 | 没有我方链接 = 替别人引流 |
| 时效     | 0.09 | publish_at | 网盘资源越旧越饱和 |
| 账号匹配 | 0.04 | 本号历史类目 | 类目跳来跳去掉垂直度 |
| 风险     | 0.04 | 合规预检 | 医疗/收益承诺类直接劝退 |
| 热度窗口 | 0.07 | 生命周期剩余 + 加速比 + 拥挤度 | 现在发还能不能吃到起势期 |
| 数据记忆 | 0.08 | 最近 180 天高阅读稿的类目/资源类型/标题句式 | 同类什么标题/类目跑得好 |

★ 需求强度可单独关掉闲鱼(`DEMAND_XIANYU=0`): 本项目产出是公众号草稿,
  闲鱼属于变现侧信号; 关掉后需求分只用迅雷群 + B站网盘榜。

★ 需求因子的 conf 必须跟着信号有无走(见 `_f_demand`):
  关掉闲鱼后 4-gram 命中率只有约 5%, 大量候选是"没测到"而不是"确认没人要"。
  以前这两者都算 `score=0, conf=1`, 等于用一个 0.26 权重的强负面证据把总分往下拽,
  实测整池最高分被压到 51.8、及格线 62 一条都过不了。现在没命中给 conf 0.25。

★ 为什么 read_num 只给 0.14:
  当前库 3810 篇里 2135 篇有阅读数(56%), 近 7 天已换链的 657 篇里 495 篇有值;
  但仍有近一半候选拿不到, 拿它当主信号会让这部分候选无从判断。
  (早期实测 2077 篇只有 752 篇有值, 所以保留 conf 降权机制。)

★ 为什么风险因子不按正文长度判死:
  实测 1385/2077 篇的 content 不足 200 字(redian 只存摘要), 正文靠本项目实时抓。
  拿"没有正文"当高风险会让 2/3 候选直接淘汰, 所以只轻微减分并注明。

用法:
    python main.py decide                 # 看今天该发什么(只出方案, 不动手)
    python main.py decide --apply         # 按方案真去洗稿出稿
    python main.py decide --apply --push  # 洗稿并投草稿箱
"""
from __future__ import annotations

import json
import math
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime

from config.settings import settings
from core import db
from core.log import log as _log
from pipeline import compliance
from pipeline.filters import blocked_reason as content_block
from sources import demand
from sources.redian_source import Candidate, list_candidates, norm_title, resource_map

# 因子权重(和为 1.0)
W_DEMAND = 0.26
# ★ 热度窗口(起势期/尾声, 见 pipeline/heat.py)的权重是从 supply 和 fresh 里匀出来的:
#   这两项本来就分别在描述"扩散到什么程度"和"有多新", 而热度窗口正是二者的合成量,
#   再单独加一份就是同一件事计两次分。supply 0.18→0.14、fresh 0.12→0.09,
#   让出的 0.07 给 heat, 八项之和仍是 1.00。
W_HEAT = 0.07
W_SUPPLY = 0.14
W_BENCH = 0.14
W_MONEY = 0.14
W_FRESH = 0.09
# ★ 数据记忆(2026-10-26): 从高阅读稿学"类目/资源类型/标题句式"的可泛化信号。
#   权重从 fit/risk 各让 0.04 —— fit 那点历史类目本来就被 memory 的 category 覆盖,
#   risk 的硬红线仍由 blocks 兜底, 软风险降权不影响安全。
W_FIT = 0.04
W_RISK = 0.04
W_MEMORY = 0.08

# 时效满分的阅读数基准(实测库里最高 8933, 取 9000 做 log 归一)
_READ_REF = 9000.0

# ★ 需求侧没命中时给这个因子多少置信度。详见 _f_demand 的说明:
#   不是"确认没人要", 是"这个信号没测到", 不该按满权把总分往下拽 26 个点。
_DEMAND_NO_SIGNAL_CONF = 0.25

# 变现力: 高价值资源 vs 图集类资源
_HIGH_VALUE = ("课程", "教程", "网课", "训练营", "全套", "合集", "真题", "模拟卷",
               "模板", "素材", "插件", "源码", "软件", "工具", "字体", "笔刷",
               "预设", "lut", "资料", "讲义", "笔记", "岗位表", "报名表", "课件",
               "电子书", "pdf", "epub", "kindle", "有声书", "字帖", "题库")
_LOW_VALUE = ("壁纸", "头像", "表情包", "背景图", "图片", "高清图", "朋友圈背景")

# 类目(顺序只作为**同分时的**裁决依据, 不再是"先匹配到就算")
CATEGORIES: list[tuple[str, tuple[str, ...]]] = [
    ("考试资料", ("真题", "考试", "公务员", "考研", "教资", "四六级", "岗位表", "资格证",
                  "事业单位", "面试题", "模拟卷", "题库", "国考", "省考", "选调")),
    ("设计制图", ("ps", "ai教程", "cdr", "3d", "建模", "渲染", "cad", "图纸", "procreate",
                  "blender", "c4d", "笔刷", "lut", "预设", "调色")),
    ("课程教程", ("课程", "教程", "网课", "训练营", "讲解", "从入门到", "入门到精通",
                  "系统课", "系列课", "大模型", "python", "java", "剪辑课")),
    ("软件工具", ("软件", "插件", "工具", "破解", "安装包", "绿色版", "客户端", "脚本",
                  "小程序", "app", "导航站", "去水印", "下载器")),
    ("模板素材", ("模板", "素材", "字体", "简历", "合同", "ppt", "表格", "excel",
                  "word", "海报", "排版", "文案库", "图标", "计划表", "清单",
                  "打卡表", "日程表", "手账")),
    ("电子书", ("电子书", "pdf", "epub", "书籍", "txt", "小说", "全集", "书单", "kindle")),
    ("影视音乐", ("电影", "剧集", "动漫", "电视剧", "音乐", "无损", "专辑", "纪录片",
                  "综艺", "字幕")),
    ("壁纸头像", ("壁纸", "头像", "背景图", "表情包", "图片", "高清图", "朋友圈背景")),
]
CAT_OTHER = "其它"

# 类目 → 首选文风(多版时作为第一版, 单版时就是唯一风格)
STYLE_BY_CAT = {
    "壁纸头像": "hype",
    "影视音乐": "deep",
    "电子书": "deep",
    "课程教程": "practical",
    "考试资料": "practical",
    "设计制图": "practical",
    "软件工具": "practical",
    "模板素材": "practical",
}


# ---------------------------------------------------------------- 小工具
def _ts(s: str) -> float | None:
    """把 redian 里的各种时间字符串转成时间戳。

    ★ 实测格式是 `2026-10-17 08:04:16.662123`(带微秒), fromisoformat 在
      Python ≥3.11 能吃; 但老数据/其它源可能是 `2026/09/13` 或纯日期,
      所以必须有 strptime 兜底, 不能直接 float() 或裸 fromisoformat。
    """
    s = (s or "").strip().replace("/", "-")
    if not s:
        return None
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        pass
    for f in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:len(f) + 2].strip(), f).timestamp()
        except ValueError:
            continue
    return None


def category(title: str) -> str:
    """判断标题属于哪个类目 —— 按**关键词具体度**投票, 不是"谁先匹配到算谁"。

    ★ 旧实现是"按 CATEGORIES 顺序, 第一个命中的算数", 实测把
      「万能甘特图 Excel 项目进度模板｜附带制作教程可编辑免费下载」
      判成了「课程教程」—— 因为「教程」写在「模板」前面。
      而它实际上是模板素材, 错判会让类目多样性约束把不相干的两篇当成同类。
    现在改成: 命中的关键词按长度(越具体越长)累加得分, 分高者胜;
    同分才回退到 CATEGORIES 的顺序(那个顺序本身就是"越具体越靠前")。
    """
    t = (title or "").lower()
    if not t:
        return CAT_OTHER
    best, best_s = CAT_OTHER, 0
    for name, kws in CATEGORIES:
        s = sum(len(k) for k in kws if k in t)
        if s > best_s:
            best, best_s = name, s
    return best


def cat_slot(d: Decision) -> str:
    """类目多样性约束里用的"坑位"标识。

    ★ 「其它」是兜底桶, 里面装的是一堆互不相关的标题(无法归类 ≠ 同一类目)。
      若把它当成一个类目去限额, 就等于"两条无关的标题互相挤占名额",
      所以给每条一个独立坑位 = 不参与限额。
    """
    c = d.cat
    return c if c != CAT_OTHER else f"{CAT_OTHER}#{d.cd.article_id}"


def cat_distribution(ds: list[Decision]) -> str:
    """一行说明当前建议发的稿子在类目上的分布 —— 扎堆要看得见。"""
    pub = [d for d in ds if d.action == "publish"]
    if not pub:
        return ""
    c = Counter(d.cat for d in pub)
    return "、".join(f"{k}×{v}" for k, v in c.most_common())


def _age_days(cd: Candidate) -> float | None:
    """原文发布至今多少天。优先 publish_at(真实发文时间), 退回 created_at(抓取时间)。

    ★ 用 created_at 会失真: 一次补采会把半年前的旧文全部刷成"今天"。
    """
    t = _ts(cd.publish_at) or _ts(cd.created_at)
    if not t:
        return None
    return max(0.0, (time.time() - t) / 86400)


def age_block(cd: Candidate) -> str | None:
    """时效硬上限: 发布超过 MAX_AGE_DAYS 的资源直接拦。

    ★ 与 fresh 因子不同: fresh 只是降分, 这条是硬拦截。
      原因见 settings.max_age_days 注释 —— created_at 窗口会被补采污染。
    """
    limit = int(getattr(settings, "max_age_days", 0) or 0)
    if limit <= 0:
        return None
    age = _age_days(cd)
    if age is not None and age > limit:
        return f"原文发布 {age:.0f} 天前(超过时效上限 {limit} 天)"
    return None


def burst_evidence(cd: Candidate) -> int:
    """这条候选的爆款旁证阅读数(同标题/同资源里最高的一篇)。

    ★ 口径必须和 pipeline/burst.py 一致(max(own, peer)), 否则会出现
      "降级器认为它爆款、爆款扫描却不认"的分裂行为。
    """
    return max(int(getattr(cd, "read_num", 0) or 0),
               int(getattr(cd, "peer_read", 0) or 0))


def is_burst(cd: Candidate) -> bool:
    """是不是「当下还在传播的爆款」—— 用于豁免同资源/同标题冷却。

    两个条件都要满足(与 burst.detect 的判定对齐):
      1. 同标题/同资源的最高阅读 >= BURST_READ;
      2. 原文发布时间在 BURST_MAX_AGE_DAYS 天内(太老的是历史数据, 不是当下机会)。

    ★ 为什么「老爆款」不放行: 生命周期已经走完, 再发就是吃尾巴, 那是
      tail_block 的管辖范围, 由它单独拦截, 不在这里放水。
    """
    if not getattr(settings, "decide_cooldown_burst_exempt", True):
        return False
    th = max(1, int(getattr(settings, "burst_read", 0) or 0))
    if burst_evidence(cd) < th:
        return False
    max_age = getattr(settings, "burst_max_age_days", 0) or 0
    age = _age_days(cd)
    if max_age and age is not None and age > float(max_age):
        return False
    return True


# ---------------------------------------------------------------- 因子
@dataclass
class Factor:
    key: str
    label: str
    score: float          # 0-100
    weight: float
    note: str
    conf: float = 1.0     # 这个分数有多可信(0-1)。数据缺失时必须降, 不能装成 1

    @property
    def contrib(self) -> float:
        return self.score * self.weight * self.conf

    @property
    def eff_weight(self) -> float:
        """实际生效权重 —— 置信度低时自动让位给其它因子。"""
        return self.weight * self.conf


def combined_score(factors: list[Factor]) -> float:
    """加权归一 —— 数据缺失的因子自动让位，而不是用中性值冒充有效信号。

    conf 全为 1 时等价于 Σ(score×weight)（七个权重之和正好是 1），
    所以这个改动对"数据齐全"的情形完全无影响。
    """
    num = sum(f.contrib for f in factors)
    den = sum(f.eff_weight for f in factors)
    return round(num / den, 1) if den else 0.0


@dataclass
class Decision:
    cd: Candidate
    score: float = 0.0
    action: str = "skip"
    factors: list[Factor] = field(default_factory=list)
    blocks: list[str] = field(default_factory=list)
    # notes: 不否决、但用户该知道的提醒(类目扎堆、破例放出等)。
    # ★ 必须和 blocks 分开 —— 塞进 blocks 会让 grade 变成 "×"、action 变成 skip,
    #   等于把一个"建议"说成"封杀"。
    notes: list[str] = field(default_factory=list)
    variants: int = 0
    style: str = "auto"
    theme: str = "auto"
    decision_id: int = 0
    dem: demand.Demand | None = None
    # 同题材簇（4-gram）标识与当天总负载，供 allocate 做软上限
    topic_key: str = ""
    topic_load: int = 0
    # 该资源**今天**已经被哪些号铺过（数量 + 是否包含本号），供"每资源每天最多
    # 几个号"的软上限。res_self=True 时本号今天已发过它，不受上限约束。
    res_cov: int = 0
    res_self: bool = False
    # 实体台账（见 pipeline/entity.py）：这个词历史上有没有搜一搜需求、哪个号吃过量。
    # entity_live=True 且 entity_owner 指向别的号时，本号不该再摊一份
    # （同实体同日多号组里赢家占中位 72.7%，换号摊量是把同一份额度浪费 N-1 次）。
    entity: str = ""
    entity_live: bool = False
    entity_owner: int = 0
    entity_owner_src7: int = 0

    # ---------------- 展示 ----------------
    @property
    def cat(self) -> str:
        return category(self.cd.title)

    @property
    def action_cn(self) -> str:
        return {"publish": "建议发", "hold": "先存着", "skip": "不值得发"}.get(self.action, self.action)

    @property
    def grade(self) -> str:
        # 被拦下的条目给"×"而不是 A/B/C/D —— 否则会出现"83.5 分 / A 级 / 不值得发"
        # 这种自相矛盾的展示, 让人以为分数算错了
        if self.blocks:
            return "×"
        if self.score >= 80:
            return "A"
        if self.score >= settings.decide_pass:
            return "B"
        if self.score >= settings.decide_hold:
            return "C"
        return "D"

    def pros(self, th: float = 8.0) -> list[str]:
        """支持点: 贡献值大的因子。"""
        out = []
        for f in sorted(self.factors, key=lambda x: -x.contrib):
            if f.contrib < th:
                continue
            low = f"（置信度 {f.conf:.2f}，权重已折算）" if f.conf < 0.99 else ""
            out.append(f"{f.label} {f.score:.0f} × {f.weight:.2f} = {f.contrib:.1f}{low} —— {f.note}")
        return out

    def cons(self) -> list[str]:
        """减分点: 单项分数偏低的因子。"""
        return [f"{f.label} {f.score:.0f} —— {f.note}"
                for f in sorted(self.factors, key=lambda x: x.score) if f.score < 45]

    def brief(self) -> str:
        """表格里用的一句话: 拦截原因, 或领跑的两个因子。"""
        if self.blocks:
            return self.blocks[0]
        top = sorted(self.factors, key=lambda f: -f.contrib)[:2]
        return " / ".join(f"{f.label}{f.score:.0f}" for f in top)

    def chain(self) -> str:
        """理由链: 一句话说清"为什么是这个结论"。"""
        if self.blocks:
            return "拦截: " + self.blocks[0]
        return f"{self.brief()}; 减分项 {len(self.cons())} 个"

    def lines(self) -> list[str]:
        """完整可读审计明细(同时写进 decisions.reasons)。"""
        out = [f"[{self.grade}] {self.score:.1f} 分 → {self.action_cn}"
               f"({self.variants} 版 / {self.style} / {self.theme}) 类目: {self.cat}"]
        if self.blocks:
            out += [f"  ⛔ {b}" for b in self.blocks]
        out += [f"  ℹ {n}" for n in self.notes]
        out += [f"  ▲ {p}" for p in self.pros()]
        out += [f"  ▼ {c}" for c in self.cons()]
        return out

    def table_row(self) -> str:
        # 有提醒时优先显示提醒 —— "因为类目扎堆而顺延"比"需求强度 88"更该被看见
        reason = f"ℹ {self.notes[0]}" if self.notes else self.brief()
        return (f"{self.cd.article_id:>6} {self.grade} {self.score:>5.1f} {self.action_cn:<5} "
                f"{self.variants:>1}版  {self.cat:<5} {self.cd.title[:34]:<34} {reason[:44]}")


def _f_demand(cd: Candidate, days: int) -> tuple[float, str, demand.Demand, float]:
    """需求强度(score, 说明, Demand 明细, 置信度)。

    ★ 没命中时必须**降置信度**, 不能给 conf=1 的 0 分 —— 这两件事含义完全不同:
      `score=0, conf=1.0` 读作"确认全网没人要"(强负面证据, 把总分往下拽 26 个点);
      `score=0, conf=0.25` 读作"这个信号我们没测到"(让位给其它因子)。
      实测 2026-11-17 账号1 一轮评估: 64 条无硬拦截候选里 **63 条需求分是 0**,
      却都按满权参与加权, 直接把最高分压到 51.8 —— 而 `DECIDE_PASS` 是 62,
      于是一整天 0 篇是"分数过线的", 15 篇全靠第三遍的爆款例外破例放出。
      根因不是阈值高低, 是这个因子在**数据覆盖不到的地方冒充了有效信号**。

      为什么给 0.25 而不是 0: 需求池现在只剩迅雷群(2539) + B站榜(3743),
      4-gram 命中率约 5%, 没命中里确实混着"真没人要"。完全让位会把这个
      0.26 权重的信号永久作废, 将来数据恢复也拿不回来。
      0.25 = "参考一下, 但不让它主导"; 实测过线条数正好落在当天需求上。

      与 pipeline/heat.py 同一条原则: 0 表示"确认没人要", 关闭数据源
      表示"没有这个信号" —— 两者不能共用同一个分数。
    """
    d = demand.demand_score(cd.title, days=days)
    if d.level == "none":
        return (0.0, "需求侧无信号(闲鱼/迅雷群/B站榜都没人提) → 本因子降权让位",
                d, _DEMAND_NO_SIGNAL_CONF)
    top = "、".join(f"{e.term}×{e.count}" for e in d.evidences[:3])
    # 有人在闲鱼**标价卖**比"有人在卖"更强 —— 它是需求侧唯一能证明"真有人掏钱"的证据
    paid = ""
    if d.paid:
        paid = f" / 闲鱼 {d.paid_n} 条在卖, 中位 ¥{d.price_p50:.2f}"
    # ★ 命中但很弱(weak, 实测最高也就 26 分)同样不该满权: 只命中一两个
    #   4-gram 的词法重合, 说明不了"很多人在要"。按命中强度给 0.5-0.75。
    conf = 1.0 if d.level == "strong" else 0.75 if d.level == "medium" else 0.5
    return d.score, f"需求 {d.level} 命中 {top}{paid}", d, conf


def _f_supply(cd: Candidate) -> tuple[float, str]:
    n = max(cd.res_repost, cd.repost)
    if n <= 0:
        return 0.0, "无其他文章引用该资源(孤例, 未经市场验证)"
    if n == 1:
        # res_repost=1 的真实含义是"只有当前这一篇在引用", 等于孤例 ——
        # 不能跟着说"已被反复验证", 那会把孤例说成已被验证, 理由链就是假的
        return 8.0, "只有本篇引用 → 孤例, 尚未形成复发现象"
    s = min(100.0, 100 * math.log1p(n) / math.log1p(20))
    parts = []
    if cd.res_repost > 1:
        parts.append(f"同盘链 {cd.res_repost} 篇")
    if cd.repost > 1:
        parts.append(f"同标题 {cd.repost} 个号")
    return round(s, 1), " + ".join(parts) + " → 已被反复验证"


def _f_bench(cd: Candidate) -> tuple[float, str, float]:
    """对标验证(score, 说明, 置信度)。

    ★ 这里踩到的是**数据现实**, 不是算法问题:
      实测全库 2158 篇只有 752 篇有 read_num(34.8%), 近 7 天 535 篇只有 40 篇(7.5%),
      而"近 7 天已换链的 146 篇候选"里 **read_num 全部是 0**;
      redian 的 wechat_traffic_samples 表也是空的(0 行)。

      旧实现无阅读数时返回恒定 40 分 —— 等于这个 0.14 权重的因子在近期候选上
      **完全失效**, 但表面上看它还在参与打分, 理由链还会说"按偏低中性计"。
      这种"看起来在工作、实际是常数"的因子比没有更糟。

      现在改成: 没有阅读数就**如实降低置信度**, 让 0.14 的权重按比例还给
      需求(0.26)/供给(0.18)/变现(0.14) 这些真有数据的因子。
      有阅读数时行为与以前一致。
    """
    if cd.read_num > 0:
        s = 25 + 75 * math.log1p(cd.read_num) / math.log1p(_READ_REF)
        return round(min(100.0, s), 1), f"原文阅读 {cd.read_num}", 1.0

    # 自己没有阅读数, 但同标题/同资源里有一篇跑出过阅读 → 这是直接的市场证据。
    # ★ 以前这里只用"被几篇引用"做覆盖面推断, 把 1863 阅读的同题爆款当成
    #   "无阅读数"处理(conf 0.3), 等于把最该参考的数据扔了。
    #   conf 0.6: 不是这篇自己的数据, 不能给满权, 但远比"无法对标"可信。
    if getattr(cd, "peer_read", 0) > 0:
        s = 25 + 75 * math.log1p(cd.peer_read) / math.log1p(_READ_REF)
        return (round(min(100.0, s), 1),
                f"同题/同资源最高阅读 {cd.peer_read}", 0.6)

    # 没有阅读数时，用"覆盖面"做一个弱推断 —— 但只给 0.3-0.5 的置信度
    n = max(cd.res_repost, cd.repost)
    if n >= 8:
        return 55.0, f"无阅读数; 但同资源被 {n} 篇引用 → 覆盖面强", 0.5
    if n >= 3:
        return 50.0, f"无阅读数; 同资源 {n} 篇引用 → 覆盖面一般", 0.4
    return (45.0,
            "无阅读数(近期候选 100% 缺失) → 无法对标，本因子已按低置信度降权",
            0.3)


def _f_money(cd: Candidate, dem: demand.Demand | None = None) -> tuple[float, str]:
    if not cd.my_pan_urls:
        return 0.0, "无我方网盘链接 → 发出去等于替别人引流"
    s = 58.0 + min(24.0, (len(cd.my_pan_urls) - 1) * 12)
    t = (cd.title or "").lower()
    if any(k in t for k in _HIGH_VALUE):
        s += 18
        note = "高价值资源(课程/模板/软件), 转存意愿强"
    elif any(k in t for k in _LOW_VALUE):
        s += 5
        note = "图集类资源, 量大但单用户价值低"
    else:
        note = "一般资源"
    # 有人在闲鱼明码标价卖这个东西 = 已经验证过有人愿意付钱。
    # ★ 只给 +8 不加满: 别人的付费能力只能说明"这个品类能卖钱", 说明不了
    #   "我们的转存链接能变现" —— 那还取决于我们自己的资源质量和触达。
    if dem is not None and dem.paid:
        s += 8
        note += f"; 闲鱼有人在卖 ¥{dem.price_p50:.2f}(已验证有人付费)"
    return min(100.0, s), f"我方 {len(cd.my_pan_urls)} 条盘链 / {note}"


def _f_fresh(cd: Candidate) -> tuple[float, str]:
    d = _age_days(cd)
    if d is None:
        return 50.0, "无发布时间, 按中性计"
    if d <= 1:
        s = 100.0
    elif d <= 3:
        s = 92.0
    elif d <= 7:
        s = 82.0
    elif d <= 14:
        s = 68.0
    elif d <= 30:
        s = 52.0
    elif d <= 60:
        s = 34.0
    else:
        s = 18.0
    return s, f"原文发布于 {d:.0f} 天前"


def _f_fit(cd: Candidate, hist: list[str]) -> tuple[float, str]:
    cat = category(cd.title)
    # "其它"是兜底桶, 不是真类目 —— 让兜底类目和兜底类目互相"匹配"等于自欺欺人
    if cat == CAT_OTHER:
        return 50.0, "标题无法归类到具体类目 → 按中性计"
    if len(hist) < 5:
        return 50.0, f"本号历史仅 {len(hist)} 篇, 样本不足 → 按中性计"
    cats = Counter(c for c in (category(t) for t in hist) if c != CAT_OTHER)
    if not cats:
        return 50.0, "本号历史也无明确类目 → 按中性计"
    if cat in cats:
        return 100.0, f"「{cat}」是本号已发类目({cats[cat]} 篇), 受众画像一致"
    top, n = cats.most_common(1)[0]
    return 55.0, f"「{cat}」是新类目(本号以「{top}」为主 {n} 篇), 会拉低垂直度"


def _f_memory(cd: Candidate, account_id: int | None = None) -> tuple[float, str, float]:
    """数据记忆分：这个标题/类目/资源类型，历史上是否容易跑出高阅读。

    ★ 只学"选什么/怎么写"层面的模式，不重复计原文阅读数（那是 bench 因子）。
      account_id 给了就优先用"这个号自己的历史"（同题材在哪个号跑得动）。
      没有足够样本时 conf=0，combined_score 会自动让位，不假装有信号。
    """
    try:
        from pipeline import memory
        sc, note, conf = memory.score(cd.title, cd.pan_urls, account_id=account_id,
                                      res_key=cd.res_key)
        return sc, note, conf
    except Exception as e:  # noqa: BLE001 - 记忆坏了不能拖垮决策
        return 50.0, f"记忆不可用: {type(e).__name__}", 0.0


def _f_risk(cd: Candidate) -> tuple[float, str, list[str]]:
    """返回 (安全分, 说明, 标题级硬红线)。"""
    s, notes, hard = 100.0, [], []
    c = compliance.check((cd.title or "") + "\n" + (cd.content or "")[:2000])
    title_c = compliance.check(cd.title or "")
    if title_c.risky_hits:
        s -= 50
        hard.append("标题含" + "/".join(sorted({n for n, _ in title_c.risky_hits})))
    if c.risky_hits:
        s -= 20
        notes.append("原文含" + "/".join(sorted({n for n, _ in c.risky_hits})))
    if c.induce_hits:
        s -= 15 * min(3, len(c.induce_hits))
        notes.append(f"原文诱导话术 {len(c.induce_hits)} 处(洗稿会清)")
    if c.ad_hits:
        s -= 8 * min(3, len(c.ad_hits))
        notes.append(f"原文极限词 {len(c.ad_hits)} 处(洗稿会清)")
    if len(cd.content or "") < 200:
        s -= 8
        notes.append("无正文缓存, 完全依赖实时抓取")
    return max(0.0, s), "、".join(notes) or "无合规风险", hard


# ---------------------------------------------------------------- 尾声拦截
def tail_block(h) -> str | None:
    """生命周期走完的资源 → 返回拦截原因; 否则 None。纯函数, 便于单测。

    ★ 为什么归到 blocks(硬拦截)而不是 notes(提醒):
      "现在发是吃尾巴"不是建议, 是这个资源真的已经没有流量了 —— 再发就是白烧一个配额。
    ★ 为什么能信它: remaining 只由"首发多久"决定, 与采集量完全无关,
      采集塌方时 score 不可信, remaining 依然准。
    ★ posts >= 2 是护盾: 只有 1 篇的很可能是回补老文(采到时就已过期),
      它还没被我们发过, 给一次机会; 被 ≥2 篇发过还停在尾声, 才是真打完了。
    ★ 实测必要性(2026-10-21, 60 条候选): 17 条(28%)剩余窗口 ≤5%,
      首发 12.8~38.5 天前、已发 2~15 篇, 却占了总分前八里的五个位子 ——
      系统当时正在优先吃尾巴。砍掉后剩 43 条, 配额 6 篇/天完全够。
    ★ 这一层只看**单条盘链**。跨盘链的同一题材要看 `topic_block`（2026-11-24）。
    """
    if not settings.tail_guard or not h:
        return None
    if h.remaining > settings.tail_remaining:
        return None
    if h.posts < 2:
        return None
    return (f"生命周期已走完(首发 {h.age_days:.0f} 天前、已发 {h.posts} 篇、"
            f"剩余窗口 {h.remaining:.0%}), 现在发是吃尾巴")


def topic_block(cd, th=None) -> str | None:
    """题材级过气拦截 —— 同一个热点被很多号各用自己的盘链追发时用它。

    ★ 为什么 tail_block 不够（2026-11-24 麦穗事故）：热度按盘链算，15 个号
      各转存一次就是 15 个不同 share id，每条链上 authors=1，拥挤度惩罚
      `1/(1+0.30*max(0,authors-2))` 永远满值 → 全库都在追的题材被判"加速期"。
      麦穗首发 9 天、剩余窗口还有 23%，也根本触发不了"尾声"。
      按题材聚合后：101 篇 / 15 个号 / 加速比 0.59 → 明确过气。
    th: 已经在算 heat 因子时顺手算过的题材热度，传进来避免重复扫描。
    """
    if not getattr(settings, "topic_guard", True):
        return None
    try:
        from pipeline import heat as _heat

        return _heat.topic_over(cd.title or "", th)
    except Exception:  # noqa: BLE001 - 题材算不出来不能拖垮决策
        return None


def today_entity_accounts() -> dict[str, set[int]]:
    """今天每个**词**已经交给了哪些号 —— 供"一词一天一个号"判断。

    ★ 为什么不能只看 `decider.evaluate` 本批: 调度每小时一轮、每个号各自 evaluate,
      只看本批等于没约束 —— 号5 09:00 铺了刺绣打字机, 号6 10:00 那一轮又会从 0 开始数。
    ★ 为什么不能复用 `today_resource_accounts`: 那按盘链统计, 同一资源换号转存后
      share id 不同, 一个词在盘链层面会散成好几条, 统计不到一起。
    """
    out: dict[str, set[int]] = {}
    try:
        rows = db.today_account_targets()
    except Exception:  # noqa: BLE001 - 统计失败退化成"不限制", 不能拖垮决策
        return out
    try:
        from pipeline import entity as ent
    except Exception:  # noqa: BLE001
        return out
    for aid, title, _aid_article in rows:
        key = ent.entity_key(title or "")
        if key:
            out.setdefault(key, set()).add(int(aid))
    return out


def today_resource_accounts() -> dict[str, set[int]]:
    """今天每个资源已经铺到了哪些号 —— 供"每资源每天最多几个号"判断。

    ★ 必须按"今天"统计而不是"本轮": 调度每小时一轮、每个号各自 evaluate,
      只看本批等于没约束 —— 一个资源在一轮里铺完 8 个号后, 下一轮又从 0 开始数。
    ★ rewrite_tasks.res_key 对早期记录是空串(这一列后加), 用 redian 的
      resource_map() 按 article_id 反查兜底, 否则老数据统计不到。
    """
    out: dict[str, set[int]] = {}
    try:
        rows = db.today_resource_accounts()
    except Exception:  # noqa: BLE001 - 统计失败退化成"不限制", 不能拖垮决策
        return out
    per_article, _ = resource_map()
    for res_key, aid, acct in rows:
        k = res_key or per_article.get(aid, "")
        if k:
            out.setdefault(k, set()).add(int(acct))
    return out


# ---------------------------------------------------------------- 冷却
def cooldown_sets(days: int, account_id: int | None = None) -> tuple[set[str], set[str]]:
    """冷却期内的 (资源key 集合, 归一标题集合)。

    ★ 必须用 redian 的 resource_map() 反查历史 article_id 对应的盘链 share id:
      本项目的 rewrite_tasks.res_key 是最近才加的列, 32 篇历史成稿这一列还是空的,
      只用自己库里的 res_key 判断 → 同一个资源会被反复发出去。

    account_id: None = 跨账号冷却(默认，同一个资源两个号都发等于自己抢自己流量);
                给值 = 只冷却这个号发过的。
    """
    hist = db.history_articles(days, account_id=account_id)
    if not hist:
        return set(), set()
    per_article, _ = resource_map()
    keys: set[str] = set()
    titles: set[str] = set()
    for aid, title, _t in hist:
        k = per_article.get(aid)
        if k:
            keys.add(k)
        if title:
            titles.add(norm_title(title))
    # 自己库里已记录 res_key 的也一并纳入
    cond, args = db._acct_clause(account_id)
    try:
        with db.session() as c:
            for r in c.execute("SELECT DISTINCT res_key FROM rewrite_tasks "
                               "WHERE TRIM(COALESCE(res_key,''))<>''" + cond, args):
                keys.add(r[0])
    except Exception:  # noqa: BLE001
        pass
    return keys, titles


# ---------------------------------------------------------------- 实体台账
def entity_status(cd: Candidate, account_id: int = 0,
                  enabled: set[int] | None = None) -> tuple[str, str, int, int]:
    """这个词在搜一搜里的历史结论 → (entity_key, verdict, owner, owner_src7)。

    verdict 只有三态，见 pipeline/entity.verdict：
      live    历史上跑出过 ≥ DEAD_SRC7 的搜一搜阅读 → 值得发，且优先给赢家号
      dead    我们自己发够多篇但一篇都没流量 → 这个词没人搜，铺多少号都是 0
      unknown 样本不足 → **不惩罚**（"没测到"不等于"确认没人搜"）

    ★ 这里必须只读台账、不做任何写操作：evaluate 每小时每号跑一次，
      写库会拖垮调度。台账本身有 5 分钟缓存。
    """
    if not getattr(settings, "decide_entity_guard", True):
        return "", "off", 0, 0
    try:
        from pipeline import entity as ent

        key = ent.entity_key(cd.title or "")
        if not key:
            return "", "unknown", 0, 0
        en = enabled if enabled is not None else ent.enabled_account_ids()
        v = ent.verdict(key, en,
                        min_posts=settings.decide_entity_min_posts,
                        dead_src7=settings.decide_entity_dead_src7)
        owner, top = ent.ledger().owner(key, en)
        return key, v, owner, top
    except Exception as e:  # noqa: BLE001 - 台账坏了不能拦掉所有候选
        _log(f"  实体台账跳过: {type(e).__name__}: {e}")
        return "", "off", 0, 0


# ---------------------------------------------------------------- 主流程
#: 最近一次 evaluate 拉候选失败的原因（空串 = 正常）。
#: Web 决策页必须能看见云端 429/503，否则用户只会看到“没有候选”而不知道原因。
#: 用线程本地变量：FastAPI 的同步路由跑在线程池里，并发请求不能互相串错误。
_TLS = threading.local()


def last_candidate_error() -> str:
    return str(getattr(_TLS, "candidate_error", "") or "")


@dataclass
class _EvalCtx:
    """一轮决策内**跨候选共享**的只读上下文。

    ★ 里面每个集合都是"一次读库"的结果: evaluate 每小时每号跑一轮,
      放进候选循环里逐条读会把调度拖垮(而且对同一轮决策毫无信息增量)。
    """
    account_id: int              # 原始入参: res_self / 实体台账用它判号
    acct: int | None             # 进度口径: None = 全局视角(见 PER_ACCOUNT_PROGRESS)
    demand_days: int             # 需求因子的回看窗口(settings.demand_days)
    done: set[int]               # 已试过/已拉黑的 article_id
    hist: list[str]
    cool_keys: set[str]
    cool_titles: set[str]
    res_accounts: dict[str, set[int]]
    ent_today: dict[str, set[int]]
    ent_enabled: set[int] | None
    used: int
    cap: int
    seed: list[str]
    topic_titles: list[str]


def _load_pool(*, days: int, pool: int, only_swapped: bool,
               include_processed: bool, acct: int | None
               ) -> tuple[list[Candidate], set[int]]:
    """取候选池 = redian 主源 + 其它项目的外部源, 同时返回"已试过"集合。

    ★ 两路各自吞异常, 互不拖累: redian 库不存在/被锁时看板仍要能打开并说明原因;
      外部源的价值是"多一份料", 它挂了不能拖垮整个决策。
    """
    # 撞车作废的也算"已经花钱试过"，否则 cron 每小时会重洗同一篇、再撞一次
    done: set[int] = set() if include_processed else db.attempted_ids(acct)
    if not include_processed:
        # 内容红线失败的稿子全局拉黑: failed 本身允许重试(网络抖动),
        # 但"成稿标题命中内容红线"重试多少次都一样, 5 个号会轮流烧 token。
        try:
            done |= db.content_blocked_ids()
        except Exception:  # noqa: BLE001
            pass
    cds: list[Candidate] = []
    try:
        cds = list_candidates(days=days, only_swapped=only_swapped, limit=pool,
                              exclude_ids=done, dedupe_title=True)
    except Exception as e:  # noqa: BLE001
        # redian 库不存在/被锁时不能让看板 500, 决策页要还能打开告诉人原因
        _TLS.candidate_error = str(e)
        _log(f"取候选失败: {e}")
    # 第二数据源: 其它项目(举报监控/爬虫/资源监控)攒的文章也能进选题池。
    try:
        from sources import extra as _extra

        more = _extra.list_candidates(days=days, limit=pool, exclude_ids=done)
        if more:
            seen_t = {norm_title(c.title) for c in cds}
            add = [c for c in more if norm_title(c.title) not in seen_t]
            if add:
                _log(f"  外部数据源贡献 {len(add)} 条候选")
                cds += add
    except Exception as e:  # noqa: BLE001
        _log(f"外部数据源跳过: {e}")
    return cds, done


def _build_eval_ctx(*, account_id: int, acct: int | None,
                    done: set[int], quota: int | None) -> _EvalCtx:
    """一次性读齐本轮要用的历史/配额/台账, 避免在候选循环里逐条读库。"""
    hist = db.own_titles(account_id=acct)
    # 冷却默认跨账号: 同一个资源两个号都发, 平台侧就是自己抢自己流量
    cool_keys, cool_titles = cooldown_sets(
        settings.cooldown_days,
        account_id=None if settings.cross_account_cooldown else acct)
    used = db.advanced_today(acct)
    cap = quota if quota is not None else settings.quota_for(acct)
    # 今天已经发出去的类目也要占坑位 —— 否则每小时一轮调度里
    # 每轮都看到"本批没有重复类目", 一天下来照样全是同一类。
    try:
        today_titles = db.today_titles(acct)
        seed = [category(t) for t in today_titles]
        # ★ 题材上限必须**跨号**统计: 只看当前号, 6 个号各 6 篇 = 36 篇。
        topic_titles = db.today_titles(None)
    except Exception:  # noqa: BLE001
        topic_titles, seed = [], []
    # 今天每个资源已经铺到哪些号 —— "每资源每天最多 N 个号"的统计基础。
    # 只统计、不在这里拦截: 已经铺过的号要放行, 只有**新号**才受上限约束。
    res_accounts = today_resource_accounts()
    # 今天每个词已经被哪些号打过("一词一天一个号"的统计基础, 见 allocate)。
    ent_today = (today_entity_accounts()
                 if getattr(settings, "decide_entity_guard", True) else {})
    # 实体维度的历史成绩(一次取全量, 避免每个候选读一次 memory.db)。
    ent_enabled: set[int] | None = None
    if getattr(settings, "decide_entity_guard", True):
        try:
            from pipeline import entity as _ent

            ent_enabled = _ent.enabled_account_ids()
        except Exception:  # noqa: BLE001
            ent_enabled = None
    return _EvalCtx(
        account_id=int(account_id or 0), acct=acct,
        demand_days=settings.demand_days, done=done,
        hist=hist, cool_keys=cool_keys, cool_titles=cool_titles,
        res_accounts=res_accounts, ent_today=ent_today,
        ent_enabled=ent_enabled, used=used, cap=cap, seed=seed,
        topic_titles=topic_titles)


def _score_one(cd: Candidate, ctx: _EvalCtx, seen_res: set[str],
               seen_title: set[str]) -> Decision:
    """给单个候选算完全部分数 + 拦截理由, 返回一条 Decision。

    ★ blocks 与 notes 的边界: blocks = "真的不该发"(配额填不满时也不放出来);
      notes = "这轮先让一让"。写错一边会让红线稿在配额不足时被二次放行。
    """
    dem_score, dem_note, dem, dem_conf = _f_demand(cd, ctx.demand_days)
    factors = [Factor("demand", "需求强度", dem_score, W_DEMAND, dem_note, dem_conf)]

    sp, sp_note = _f_supply(cd)
    factors.append(Factor("supply", "供给热度", sp, W_SUPPLY, sp_note))
    be, be_note, be_conf = _f_bench(cd)
    factors.append(Factor("bench", "对标验证", be, W_BENCH, be_note, be_conf))
    mo, mo_note = _f_money(cd, dem)
    factors.append(Factor("money", "变现力", mo, W_MONEY, mo_note))
    fr, fr_note = _f_fresh(cd)
    factors.append(Factor("fresh", "时效", fr, W_FRESH, fr_note))
    fi, fi_note = _f_fit(cd, ctx.hist)
    factors.append(Factor("fit", "账号匹配", fi, W_FIT, fi_note))
    mm, mm_note, mm_conf = _f_memory(cd, account_id=ctx.acct if ctx.acct else None)
    factors.append(Factor("memory", "数据记忆", mm, W_MEMORY, mm_note, mm_conf))
    rk, rk_note, hard = _f_risk(cd)
    factors.append(Factor("risk", "风险", rk, W_RISK, rk_note))

    # 热度窗口: 现在发还能不能吃到起势期(见 pipeline/heat.py)。
    # ★ conf 跟着采集状况走: 数据够 → 满权; 采集塌方但仍有样本 → 0.35 降级参考;
    #   样本太少 → 0 完全让位。降权而不是一刀切归零, 否则采集一抖这模块就废了。
    heat_h = None
    topic_h = None
    try:
        from pipeline import heat as _heat

        # ★ 闲鱼信号关闭时, 不要传 0: 0 的含义是"确认没人要",
        #   而关闭数据源的含义是"没有这个信号"。用中性 0.5, 避免热度的
        #   D 项被无理由地从 1.0 压到 0.6(所有候选一起变冷, 阈值失真)。
        xy = int(dem.paid_n or 0) if settings.demand_xianyu else 0
        neutral = None if settings.demand_xianyu else 0.5
        h = _heat.measure(cd.res_key, xianyu=xy, demand_n=neutral)
        if h:
            heat_h = h
            if h.conf > 0:
                factors.append(Factor("heat", "热度窗口", h.score, W_HEAT, h.note,
                                      h.conf))
        # ★ 同一热点被多个号各用自己的盘链追发时, 盘链层的 authors 恒为 1,
        #   拥挤度惩罚失效 → 题材级热度才是真实位置。只在这种情况替换, 其余
        #   情况保留盘链口径(题材覆盖太宽会把"同一大类不同资源"误伤)。
        if getattr(settings, "topic_heat_factor", True):
            th = _heat.measure_topic(cd.title or "", xianyu=xy, demand_n=neutral)
            topic_h = th
            if th and th.conf > 0 and th.authors >= _heat.TOPIC_FACTOR_MIN_AUTHORS:
                f = next((x for x in factors if x.key == "heat"), None)
                if f is None:
                    factors.append(Factor("heat", "热度窗口", th.score, W_HEAT,
                                          th.note, th.conf))
                else:
                    f.score, f.note, f.conf = th.score, th.note, th.conf
                # ★ 不覆盖 heat_h: 尾声拦截(tail_block)必须仍按**单条盘链**的
                #   生命周期判 —— 题材覆盖更宽, 拿它判尾声会误伤同题材下的新资源。
    except Exception:  # noqa: BLE001 - 热度算不出来不能拖垮决策
        pass

    score = combined_score(factors)
    nt = norm_title(cd.title)
    blocks: list[str] = []
    stale = age_block(cd)
    if stale:
        blocks.append(stale)
    if cd.article_id in ctx.done:
        blocks.append("已出过稿")
    if not cd.my_pan_urls:
        blocks.append("未换取我方网盘链接(发了就是替别人引流)")
    # 内容红线: 影视/短剧/文档搬运一律不发(见 pipeline/filters.py)。
    # ★ 写 blocks 而不是 notes —— 这类是"真的不该发"(侵权投诉重灾区),
    #   不是"这轮先让一让"。写 notes 的话配额填不满时还会被放出来。
    ban = content_block(cd.title)
    if ban:
        blocks.append(ban)
    # ★ 资源维度与标题维度必须**分别**判断:
    #   实测存在"同一标题、不同盘链"(不同号各转存一次, share id 不同)的情况,
    #   只按 res_key 判会漏掉, 同一个号连发两条一模一样标题的稿, 数据上很难看。
    # ★ 爆款豁免(2026-11-13): 运营决策是「可以发重复的, 只要是爆款文章就行」。
    #   同资源/同标题 N 天冷却只拦非爆款; 还在传播的爆款(见 is_burst)放行,
    #   但**本批去重仍然保留** —— 一轮里同资源只出分数最高的一篇,
    #   否则一次任务就会在 13 个号上同时铺同一个资源, 平台侧一眼看出批量搬运。
    repeat_ok = is_burst(cd)
    if repeat_ok and ((cd.res_key and cd.res_key in ctx.cool_keys) or
                      (nt and nt in ctx.cool_titles)):
        _log(f"  爆款豁免冷却: {(cd.title or '')[:28]} "
             f"(旁证阅读 {burst_evidence(cd)} ≥ {settings.burst_read})")
    if cd.res_key and cd.res_key in ctx.cool_keys and not repeat_ok:
        blocks.append(f"同资源 {settings.cooldown_days} 天内发过")
    elif cd.res_key and cd.res_key in seen_res:
        blocks.append("本批已有同一资源, 取分数更高的那篇")
    if nt and nt in ctx.cool_titles and not repeat_ok:
        blocks.append(f"同标题 {settings.cooldown_days} 天内发过")
    elif nt and nt in seen_title:
        blocks.append("本批已有同一标题")
    # 每资源每天最多铺到几个号 —— 分散风险用的软上限, 不是"这稿不该发"。
    # ★ 统计今天铺过该资源的**全部号**; 本号在内就放行(见 _res_blocked),
    #   不光拦爆款, 普通稿同样受限。
    res_cov = 0
    res_self = False
    if cd.res_key:
        who = ctx.res_accounts.get(cd.res_key, set())
        res_self = ctx.account_id in who
        res_cov = len(who)
    # 生命周期已走完 → 直接拦掉。这不是"建议", 是这个资源真的没流量了。
    tail = tail_block(heat_h)
    if tail:
        blocks.append(tail)
    # 题材级过气(多号拥挤 + 扩散停摆) → 同样硬拦。跨盘链口径, 补 tail 的盲区。
    topic_ban = topic_block(cd, topic_h)
    if topic_ban:
        blocks.append(topic_ban)
    blocks += hard

    d = Decision(cd=cd, score=score, factors=factors, blocks=blocks, dem=dem)
    d.res_cov, d.res_self = res_cov, res_self
    # 实体台账: 这个词有没有人搜、历史上是哪个号吃到的量。
    # ★ 这是"要不要铺"的判断，不是分数的一部分 —— 词没人搜时分数再高也是 0 流量，
    #   分数模型里没有"用户会不会去搜"这个维度（bench 只看对标号有没有量，
    #   拼豆/壁纸这类对标号自己也 0 阅读，于是给的是"无阅读数"的中性分）。
    ek, ev, eowner, etop = entity_status(cd, ctx.account_id, ctx.ent_enabled)
    d.entity, d.entity_live = ek, (ev == "live")
    d.entity_owner, d.entity_owner_src7 = eowner, etop
    if ev == "dead":
        # ★ 写 blocks 而不是 notes: "这个词我们发过 N 篇、一篇都没进搜一搜"
        #   是这个选题真的没有需求，不是"这轮先让一让"。写 notes 的话配额
        #   填不满时第二遍还会把它放出来，等于罚了又赦。
        blocks.append(
            f"实体「{ek}」已发 {getattr(settings, 'decide_entity_min_posts', 3)} 篇以上"
            f"但搜一搜单篇最高 < {settings.decide_entity_dead_src7} → 这个词没人搜"
            f"(铺多少号都是 0, 想放行设 DECIDE_ENTITY_DEAD_SRC7=0)")
    elif ev == "live" and eowner and ctx.account_id != eowner:
        d.notes.append(
            f"这个词的历史赢家是号{eowner}(搜一搜合计 {etop}) → 建议让它连续打，"
            f"而不是换号摊量")
    if cd.res_key:
        seen_res.add(cd.res_key)
    if nt:
        seen_title.add(nt)
    return d


def _apply_cloud_scores(out: list[Decision], *, acct: int | None,
                        hist: list[str]) -> None:
    """云端权威打分: 客户端只上传因子分数, 服务端用它的权重/阈值定 score/action。

    本地 allocate 仍负责配额/类目/题材等运营约束, 但分数与红线以服务端为准。
    """
    if not out:
        return
    from core import cloud_license

    def _sig(dec, key):
        for f in dec.factors:
            if f.key == key:
                return {"score": f.score, "conf": f.conf, "note": f.note}
        return None

    payload = {
        "account_id": int(acct or 0),
        "candidates": [
            {
                "article_id": int(d.cd.article_id),
                "title": d.cd.title,
                "blocks": list(d.blocks),
                # 2.1.3：原始字段上云，服务端重算 supply/bench/money/fresh/fit/risk；
                # demand/memory/heat 依赖本地 redian/记忆库，只能带上提炼后的信号。
                "raw": {
                    "title": d.cd.title,
                    "content": (d.cd.content or "")[:2000],
                    "res_repost": int(getattr(d.cd, "res_repost", 0) or 0),
                    "repost": int(getattr(d.cd, "repost", 0) or 0),
                    "read_num": int(getattr(d.cd, "read_num", 0) or 0),
                    "peer_read": int(getattr(d.cd, "peer_read", 0) or 0),
                    "my_pan_urls": list(d.cd.my_pan_urls or []),
                    "pan_urls": list(getattr(d.cd, "pan_urls", []) or []),
                    "res_key": str(getattr(d.cd, "res_key", "") or ""),
                    "account_id": int(acct or 0),
                    "demand_xianyu": bool(getattr(settings, "demand_xianyu", True)),
                    "publish_at": str(getattr(d.cd, "publish_at", "") or ""),
                    "created_at": str(getattr(d.cd, "created_at", "") or ""),
                    "history_titles": list(hist)[:120],
                    "signals": {
                        **({"demand": {
                            **_sig(d, "demand"),
                            "paid": bool(getattr(d.dem, "paid", False)),
                            "price_p50": float(getattr(d.dem, "price_p50", 0) or 0),
                        }} if _sig(d, "demand") else {}),
                        **({"memory": _sig(d, "memory")} if _sig(d, "memory") else {}),
                        **({"heat": _sig(d, "heat")} if _sig(d, "heat") else {}),
                    },
                },
                "factors": [
                    {"key": f.key, "score": f.score, "conf": f.conf}
                    for f in d.factors
                ],
            }
            for d in out
        ],
    }
    try:
        cloud = cloud_license.decide(payload)
    except cloud_license.CloudLicenseError as exc:
        raise RuntimeError(f"云端选题打分失败: {exc}") from exc
    weights = cloud.get("weights") or {}
    by_id = {int(x.get("article_id") or 0): x
             for x in (cloud.get("items") or [])}
    for d in out:
        item = by_id.get(int(d.cd.article_id))
        if not item:
            continue
        d.score = float(item.get("score") or 0)
        d.action = str(item.get("action") or "skip")
        for b in item.get("blocks") or []:
            if b and b not in d.blocks:
                d.blocks.append(str(b))
        for n in item.get("notes") or []:
            d.notes.append(str(n))
        # 服务端重算后的因子覆盖本地值；本地没有的（例如无本地 redian 时的
        # heat）也要补进列表，否则界面显示与最终 score 对不上。
        for sf in item.get("factors") or []:
            key = str(sf.get("key") or "")
            if key not in weights:
                continue
            target = next((f for f in d.factors if f.key == key), None)
            if target is None:
                d.factors.append(Factor(
                    key, str(sf.get("label") or key),
                    float(sf.get("score") or 0), float(weights[key]),
                    str(sf.get("note") or ""),
                    float(sf.get("conf", 1.0))))
            else:
                target.score = float(sf.get("score") or 0)
                target.note = str(sf.get("note") or target.note)
                target.conf = float(sf.get("conf", target.conf))
        for f in d.factors:
            if f.key in weights:
                f.weight = float(weights[f.key])


def _assign_topics(out: list[Decision], topic_titles: list[str]) -> Counter:
    """同题材簇: 用 4-gram 把"同一题材换皮"聚起来, 返回各类目已占坑数。

    ★ 类目多样性只看大类, 抓不到 2026-10-25 那种"一天 14/19 篇都是演唱会
      座位模拟器" —— 所以这一层必须单独做。
    """
    topic_seed: Counter = Counter()
    if settings.decide_max_per_topic <= 0 or not out:
        return topic_seed
    from sources.demand import grams as _grams

    gram_articles: dict[str, set] = {}
    for i, t in enumerate(topic_titles):
        for g in set(_grams(t or "")):
            gram_articles.setdefault(g, set()).add(("s", i))
    for d in out:
        for g in set(_grams(d.cd.title or "")):
            gram_articles.setdefault(g, set()).add(("b", d.cd.article_id))

    _cache: dict[str, str] = {}

    def _topic_of(t: str) -> str:
        if t in _cache:
            return _cache[t]
        gs = set(_grams(t or ""))
        if not gs:
            _cache[t] = ""
            return ""
        best = max(len(gram_articles.get(x, ())) for x in gs)
        if best < 2:
            _cache[t] = ""
            return ""
        # 同一簇里多个 4-gram 的负载相同; 用字典序取一个固定代表,
        # 否则 set 的迭代顺序会让同一簇被拆成多个 key, 上限形同虚设。
        v = min(x for x in gs if len(gram_articles.get(x, ())) == best)
        _cache[t] = v
        return v

    for t in topic_titles:
        k = _topic_of(t)
        if k:
            topic_seed[k] += 1
    for d in out:
        d.topic_key = _topic_of(d.cd.title)
        d.topic_load = len(gram_articles.get(d.topic_key, ()))
    return topic_seed


def evaluate(days: int = 7, pool: int = 0, only_swapped: bool = True,
             include_processed: bool = False, quota: int | None = None,
             account_id: int = 0) -> list[Decision]:
    """对候选池做一次完整决策, 按分数从高到低返回。

    quota: 覆盖每日配额(默认取配置)。人工强制出稿时传一个大值。
    account_id: 按哪个号的视角评估 —— 进度、配额、自有标题、冷却都跟它走。
                多账号下这是必须的: 否则 A 号发过的资源 B 号永远排不上,
                配额也会被 A 号吃掉。
    """
    _TLS.candidate_error = ""
    pool = pool or settings.decide_pool
    # 跨账号还是按号算进度, 由 PER_ACCOUNT_PROGRESS 决定(None = 全局视角)
    acct = int(account_id) if settings.per_account_progress else None
    cds, done = _load_pool(days=days, pool=pool, only_swapped=only_swapped,
                           include_processed=include_processed, acct=acct)
    if not cds:
        return []

    ctx = _build_eval_ctx(account_id=account_id, acct=acct, done=done,
                          quota=quota)
    out: list[Decision] = []
    seen_res: set[str] = set()
    seen_title: set[str] = set()
    for cd in cds:
        out.append(_score_one(cd, ctx, seen_res, seen_title))

    # 云端权威打分(可选): 分数/红线以服务端为准, 本地只上传因子。
    if settings.decide_via_license_server and out:
        _apply_cloud_scores(out, acct=acct, hist=ctx.hist)

    # 分档 + 配额(必须在定档之后才能规划版本数 —— 拦掉的稿不该占洗稿预算)
    topic_seed = _assign_topics(out, ctx.topic_titles)
    out.sort(key=lambda x: (bool(x.blocks), -x.score))   # 无拦截的排前面
    allocate(out, used=ctx.used, cap=ctx.cap, max_cat=settings.decide_max_per_cat,
             seed=ctx.seed,
             proven_read=settings.decide_proven_read,
             proven_max=settings.decide_proven_max,
             max_topic=settings.decide_max_per_topic,
             topic_seed=topic_seed,
             max_res_acc=settings.decide_max_accounts_per_res,
             entity_seed=ctx.ent_today, account_id=account_id)
    for d in out:
        d.variants, d.style, d.theme = _plan_for(d)
    out.sort(key=lambda x: -x.score)
    return out


def allocate(ds: list[Decision], used: int, cap: int, max_cat: int,
             seed: list[str] | None = None, proven_read: int = 0,
             proven_max: int = 0, max_topic: int = 0,
             topic_seed: Counter | None = None,
             max_res_acc: int = 0,
             entity_seed: dict[str, set[int]] | None = None,
             account_id: int = 0) -> None:
    """分档 + 配额 + 类目多样性(就地改 ds，不涉及数据库，便于单测)。

    入参 ds 必须已按 (有拦截, -score) 排好序 —— 即"能发的高分优先"。
    seed: 今天**已经发出去**的类目(可能来自上一轮调度), 会被预先占坑。

    三个约束按顺序生效:
      1. blocks 非空 → skip(硬拦截)
      2. 分数不到 pass 线 → hold/skip(信号不够)
      3. 名额: 今日配额 room 用完 → hold; 同一类目已排满 max_cat → hold 并记 note;
         同一资源今天已铺满 max_res_acc 个号 → hold 并记 note

    ★ 类目约束是**软**的: 受限后如果今天填不满配额(候选本来就全是一类),
      第二遍会破例放出来并留痕。反过来(硬卡)会出现"今天只更新 1 篇",
      而更新频率对账号权重的影响比类目单一更大。
    ★ 资源覆盖上限(max_res_acc)**不参与**上述破例: 它存在的目的就是阻止
      一个资源占满所有号, 被"宁可同类目也不断更"放出来就等于没有。
    """
    room = max(0, cap - used)
    max_cat = max(0, max_cat)
    max_res_acc = max(0, int(max_res_acc or 0))
    max_entity = max(0, int(getattr(settings, "decide_entity_max_accounts", 1) or 0))
    granted = 0
    slots: Counter = Counter(seed or [])
    topic_slots: Counter = Counter(topic_seed or {})
    acct = int(account_id or 0)
    # 词 → 今天已经打过它的号。预置今天早几轮已经推进的（跨号统计）。
    # ★ seed(早几轮) 和 batch(本轮) 必须分开记:
    #   seed 里的本号要放行（否则每小时一轮会把早上发过的号重判成顺延）,
    #   但本轮同一个号不能因为"它已经在 seed 里"就把同一个词发第二遍。
    entity_seed_today: dict[str, set[int]] = {
        str(k): set(v) for k, v in (entity_seed or {}).items()}
    entity_batch: dict[str, set[int]] = {}
    deferred: list[Decision] = []

    def _entity_blocked(d: Decision) -> bool:
        """这个词今天已经由别的号在打了, 本号不该再摊一份。

        ★ 依据（2026-11-20 归因）：同实体同日多号 73 组里，赢家占该组搜一搜的
          中位 **72.7%**；按实体全周期看最大号占比中位 **100%**（85/102 个 ≥80%）。
          刺绣打字机：号5=1272 / 号6=101 / 其余 1-3；七宗罪：号15=1249 / 号16=112。
          换号摊量不是"多一次机会", 是把同一份额度重复浪费。
        ★ 只约束**已经吃到过量**的词(live)。unknown 的词照样铺多个号去试探 ——
          没试过就锁一个号, 等于永远发现不了新的赢家。
        ★ 今天已经打过它的号要放行: 否则调度每小时一轮, 会把早上发过的号
          重新判成"顺延", 面板上前后矛盾。
        ★ 赢家号优先: 本号就是历史上吃到量最多的那个号时直接放行,
          让"一词一号"真的落在会跑量的号上, 而不是先到先得把词判给弱号。
        """
        if not max_entity or not d.entity or not d.entity_live:
            return False
        # 本轮这个号已经为同一个词出过一篇 —— 再出就是自己跟自己抢排名
        if acct and acct in entity_batch.get(d.entity, set()):
            return True
        # 赢家号直接放行（让它连续打, 而不是把词判给先到先得的弱号）
        if d.entity_owner and acct == int(d.entity_owner):
            return False
        taken = entity_seed_today.get(d.entity, set()) | entity_batch.get(d.entity, set())
        # 今天已经打过它的号要放行, 否则每小时一轮会把早上发过的号重判成顺延
        if acct and acct in taken:
            return False
        return len(taken) >= max_entity

    def _take_entity(d: Decision) -> None:
        if max_entity and d.entity:
            entity_batch.setdefault(d.entity, set()).add(acct)

    def _topic_blocked(d: Decision) -> bool:
        if not max_topic or not d.topic_key:
            return False
        if topic_slots[d.topic_key] < max_topic:
            return False
        # ★ 爆款资源豁免题材上限: 玩的就是爆款蹭流量, 每个号都发。
        #   普通同题材换皮仍然受限。
        if settings.decide_topic_burst_exempt:
            n = max(int(getattr(d.cd, "read_num", 0) or 0),
                    int(getattr(d.cd, "peer_read", 0) or 0))
            if n >= settings.burst_read:
                return False
        return True

    def _res_blocked(d: Decision) -> bool:
        """该资源今天已经铺满 max_res_acc 个号, 且本号不在其中。

        ★ 和题材上限不同, 这一条**不豁免爆款** —— 它的目的恰恰是限制爆款铺量,
          把风险摊到不同资源上, 而不是让一个资源占满所有号。
        ★ 今天已铺过的号一律放行: 否则每小时一轮的调度会把当天已发的号重判成
          "顺延", 显示上很混乱, 而且第二遍/第三遍可能又把它放出来, 前后矛盾。
        """
        if not max_res_acc or d.res_self:
            return False
        return d.res_cov >= max_res_acc
    for d in ds:
        if d.blocks:
            d.action = "skip"
        elif d.score >= settings.decide_pass:
            if granted >= room:
                # ★ 配额满不是"不值得发", 是"今天排不下" —— 所以写 note 不写 blocks。
                #   写进 blocks 会让 grade 变成 "×", 表格里出现 "× 74.6 先存着"
                #   这种自相矛盾的展示, 而且 web 端"够分待发"的统计会把它漏掉。
                d.action = "hold"
                d.notes.append(
                    f"本轮 {room} 个名额已排满(今日已推进 {used}/{cap}) → 顺延到明天")
            elif _topic_blocked(d):
                d.action = "hold"
                d.notes.append(
                    f"今天同题材「{d.topic_key}」已排 {topic_slots[d.topic_key]} 篇"
                    f"(上限 {max_topic}, 当天共 {d.topic_load} 篇) → 顺延"
                    f"(想放宽设 DECIDE_MAX_PER_TOPIC=0)")
            elif _res_blocked(d):
                # ★ 不放进 deferred: 分散资源是这个开关的唯一目的,
                #   第二遍"宁可同类目也不断更"的破例会把它一笔勾销。
                d.action = "hold"
                d.notes.append(
                    f"该资源今天已铺 {d.res_cov} 个号(上限 {max_res_acc}) → 本轮顺延"
                    f"(一个资源占满所有号, 一旦被投诉/限流会全号连坐; "
                    f"想放宽设 DECIDE_MAX_ACCOUNTS_PER_RES=0)")
            elif _entity_blocked(d):
                # ★ 不放进 deferred: "一词一号"存在的目的就是停止摊量,
                #   第二遍"宁可同类目也不断更"的破例会把它一笔勾销。
                d.action = "hold"
                who = "、".join(f"号{a}" for a in sorted(
                    entity_seed_today.get(d.entity, set())
                    | entity_batch.get(d.entity, set())))
                d.notes.append(
                    f"这个词「{d.entity}」今天已交给 {who} → 本号顺延"
                    f"(同词多号摊量: 赢家吃走中位 72.7% 的搜一搜量, 其余基本是 0; "
                    f"想放宽设 DECIDE_ENTITY_MAX_ACCOUNTS=0)")
            elif max_cat and slots[cat_slot(d)] >= max_cat:
                d.action = "hold"
                d.notes.append(
                    f"今天「{d.cat}」已排 {slots[cat_slot(d)]} 篇(上限 {max_cat}) → 顺延"
                    f"(同类目扎堆会拉低账号垂直度; 想放宽设 DECIDE_MAX_PER_CAT=0)")
                deferred.append(d)
            else:
                d.action = "publish"
                granted += 1
                slots[cat_slot(d)] += 1
                _take_entity(d)
                if d.topic_key:
                    topic_slots[d.topic_key] += 1
        elif d.score >= settings.decide_hold:
            d.action = "hold"
        else:
            d.action = "skip"
    # 第二遍: 宁可发两条同类目, 也不要"今天更新 1 篇"
    if granted < room and deferred:
        for d in deferred:
            if granted >= room:
                break
            if _topic_blocked(d) or _entity_blocked(d):
                continue
            d.action = "publish"
            d.notes.append("够分的候选全挤在同一类目 → 破例放出(宁可同类目, 也不让今天断更)")
            granted += 1
            slots[cat_slot(d)] += 1
            _take_entity(d)
            if d.topic_key:
                topic_slots[d.topic_key] += 1

    # 第三遍: 爆款例外 —— 只吃**剩余配额**, 不动正常高分稿的位置。
    # ★ 实测「刺绣打字机 1863 / 梦女模拟器 1197 / 恋爱年龄差 956」的候选
    #   都因为分数不到 62 被 hold; 但它们有同题/同资源的真实阅读证据。
    #   不放宽全局阈值, 只在配额有余量时最多放 proven_max 条。
    if proven_read > 0 and proven_max > 0 and granted < room:
        proven = 0
        for d in ds:
            if granted >= room or proven >= proven_max:
                break
            if d.action != "hold" or d.blocks or d.score < settings.decide_hold:
                continue
            n = max(int(getattr(d.cd, "read_num", 0) or 0),
                    int(getattr(d.cd, "peer_read", 0) or 0))
            if n < proven_read:
                continue
            if _topic_blocked(d):
                continue
            if _res_blocked(d):
                continue
            if _entity_blocked(d):
                continue
            if max_cat and slots[cat_slot(d)] >= max_cat:
                continue
            d.action = "publish"
            d.notes.append(f"同题/同资源最高阅读 {n} → 爆款例外放出(配额剩余)")
            granted += 1
            proven += 1
            _take_entity(d)
            slots[cat_slot(d)] += 1
            if d.topic_key:
                topic_slots[d.topic_key] += 1


def _plan_for(d: Decision) -> tuple[int, str, str]:
    """决定出几版、什么风格、什么排版(必须在定档之后调用)。"""
    style = STYLE_BY_CAT.get(d.cat, "auto")
    if d.action == "publish":
        n = max(1, settings.default_variants)
    elif d.action == "hold":
        # 存着的稿先出 2 版够人挑, 不值得为它烧 3 版预算
        n = min(2, max(1, settings.default_variants))
    else:
        n = 0
    return n, style, "auto"


def top(n: int | None = None, **kw) -> list[Decision]:
    """只取建议发的(默认取满今日配额)。"""
    ds = evaluate(**kw)
    pub = [d for d in ds if d.action == "publish"]
    return pub[:n] if n else pub


def explain(ds: list[Decision], limit: int = 0, account_id: int | None = None) -> str:
    # ★ 能发的必须排前面。evaluate 末尾是按分数统一排序的, 于是被硬拦的高分老稿
    #   (文档搬运 / 生命周期走完 / 冷却中)会占满榜单前几行 —— 分数很高、永远发不出去,
    #   只是噪音, 还会让人误以为"选题全是过时文章"。
    ordered = sorted(ds, key=lambda d: (bool(d.blocks), -d.score))
    rows = ordered[:limit] if limit else ordered
    if not rows:
        return "候选池为空(试试 --days 30, 或 redian 里还没有换取我方盘链的文章)"
    head = (f"{'ID':>6} 级 {'分数':>5} {'结论':<5} {'版':>2}  {'类目':<5} "
            f"{'标题':<38} 理由")
    lines = [head, "-" * 118]
    lines += [d.table_row() for d in rows]
    n_pub = sum(1 for d in rows if d.action == "publish")
    n_hold = sum(1 for d in rows if d.action == "hold")
    n_skip = sum(1 for d in rows if d.action == "skip")
    acct = account_id if settings.per_account_progress else None
    scope = f"账号 {account_id}" if acct is not None else "全部账号"
    lines.append(f"\n共 {len(rows)} 条 · 建议发 {n_pub} · 存着 {n_hold} · 弃 {n_skip} "
                 f"· {scope}今日已推进 {db.advanced_today(acct)}/{settings.quota_for(acct)}"
                 f"(其中投草稿 {db.drafted_today(acct)})")
    dist = cat_distribution(rows)
    if dist:
        lines.append(f"建议发的类目分布: {dist}")
    n_note = sum(1 for d in rows if d.notes)
    if n_note:
        lines.append(f"其中 {n_note} 条带提醒(类目扎堆/破例放出), 详见表头 ℹ 行")
    return "\n".join(lines)


def detail(d: Decision) -> str:
    return "\n".join([f"#{d.cd.article_id} 「{d.cd.title}」"] + d.lines())


# ---------------------------------------------------------------- 落库
def _same_decision(d: Decision, p) -> bool:
    """这轮结论与库里最新一条是否**完全没变**。

    比较 action / 分数(容差 0.05) / blocks / 版本规划 / 风格 / 排版。
    任意一项变了就重记 —— 分数漂移本身就是复盘时想看的信号。
    """
    try:
        return (p["action"] == d.action
                and abs(float(p["score"]) - float(d.score)) < 0.05
                and (p["blocks"] or "") == "\n".join(d.blocks)
                and int(p["variants"] or 0) == int(d.variants)
                and (p["style"] or "") == (d.style or "")
                and (p["theme"] or "") == (d.theme or ""))
    except Exception:  # noqa: BLE001 - 老库字段缺失时按"变了"处理, 宁可多记
        return False


def record(ds: list[Decision], acted: bool = False, account_id: int = 0) -> None:
    """把一批决策写进审计表 —— **只记变化**，不记每小时重复的同一结论。

    ★ 为什么不再整池写: evaluate 每小时给约 260 条各写一行, 一天 6 千行、
      30 天约 200MB。绝大多数 hold/skip 的结论一天都不变, 重复写没有信息量。
      现在: publish / acted / 结论有任何变化才写; 其余复用上一条的 id。
      审计能力不降(变化点都在), 体量降一个数量级。
    """
    prev = db.latest_decision_map(account_id)
    for d in ds:
        p = prev.get(d.cd.article_id)
        if (p is not None and not acted and d.action != "publish"
                and _same_decision(d, p)):
            # 结论没变: 复用旧行, 后续 mark_decision(acted) 仍能落到真实记录上
            try:
                d.decision_id = int(p["id"])
            except Exception:  # noqa: BLE001
                pass
            continue
        try:
            d.decision_id = db.save_decision({
                "article_id": d.cd.article_id,
                "account_id": int(account_id or 0),
                "title": d.cd.title,
                "res_key": d.cd.res_key,
                "score": d.score,
                "action": d.action,
                "factors": json.dumps(
                    [{"key": f.key, "label": f.label, "score": f.score,
                      "weight": f.weight, "note": f.note} for f in d.factors],
                    ensure_ascii=False),
                "reasons": "\n".join(d.lines()),
                "blocks": "\n".join(d.blocks),
                "variants": d.variants,
                "style": d.style,
                "theme": d.theme,
                "acted": acted,
            })
        except Exception as e:  # noqa: BLE001
            _log(f"  ! 决策落库失败 #{d.cd.article_id}: {e}")


# ---------------------------------------------------------------- 执行
def apply(limit: int = 0, days: int = 7, push: bool = False,
          variants: int = 0, pool: int = 0, force: bool = False,
          account_id: int = 0, progress=None) -> dict:
    """按决策结果真去洗稿(可选投草稿)。返回本轮统计。

    force=True 忽略每日配额 —— 配额是防刷屏的, 人工明确要求时该让路。
    account_id: 出稿与投放都落到这个公众号(0 = 默认号: .env 官方号优先,
                否则 mp 后台默认号; 详见 dispatch._cookie_account 的归一)。
    progress: 可选回调 progress(done, total, message), 供 Web 层显示进度条。
    """
    from pipeline import runner
    from pipeline.scheduler import auto_pick_best

    # ★ account_id=0 是 CLI"没指定"的默认值, 不是真实号的 id。在这里归一成
    #   默认号的真实 id, 进度/配额/养号节奏/own_titles 才记在真号账上 ——
    #   不停留影子号 0, 是 5 号矩阵"分清楚"的前提(dispatch 侧同步归一)。
    if not account_id:
        from publishers import dispatch as _dsp

        account_id = _dsp._target_id(0)

    ds = evaluate(days=days, pool=pool, quota=(9999 if force else None),
                  account_id=account_id)
    pubs = [d for d in ds if d.action == "publish"]
    if limit:
        pubs = pubs[:limit]
    record(ds, account_id=account_id)
    if not pubs:
        _log(explain(ds, limit=8, account_id=account_id))
        return {"decided": len(ds), "published": 0, "tasks": 0}

    if progress:
        progress(0, len(pubs), f"共 {len(pubs)} 篇待出稿")

    ok_tasks, ok_articles = 0, 0
    for i, d in enumerate(pubs, 1):
        if progress:
            progress(i - 1, len(pubs), f"[{i}/{len(pubs)}] {d.cd.title[:30]}")
        plan_n = variants or d.variants or settings.default_variants
        _log(f"\n▶ #{d.cd.article_id} {d.score:.1f} 分 → 出 {plan_n} 版 "
             f"({d.style} / {d.cat})")
        for n in d.notes:
            _log(f"  ℹ {n}")
        try:
            tasks = runner.process(d.cd, variants=plan_n, style=d.style,
                                   push=False, theme=d.theme, account_id=account_id)
        except Exception as e:  # noqa: BLE001
            _log(f"  ! 洗稿失败: {e}")
            continue
        good = [t for t in tasks if t.status == "rewritten"]
        if not good:
            _log("  ! 无有效版本")
            continue
        ok_articles += 1
        ok_tasks += len(good)
        if d.decision_id:
            db.mark_decision(d.decision_id, acted=True)
        # ★ 无论是否自动投放, 都让调度器挑出**最优的一版**(safe + 原创度最高)。
        #   以前 push=False 只打印"去控制台挑一版", 于是 37 篇成稿里 26 篇一直
        #   没有选定版, 草稿箱那条链路就断在最后一步。选定版不会投放,
        #   只是把"该投哪一版"提前定好, 人工一键即可。
        msg = auto_pick_best(d.cd.article_id, push, account_id=account_id)
        _log(f"  → {msg}" if push else f"  ✓ 已出 {len(good)} 版; {msg}")
        time.sleep(1.0)

    if progress:
        progress(len(pubs), len(pubs), "收尾中")
    res = {"decided": len(ds), "published": len(pubs),
           "tasks": ok_tasks, "articles": ok_articles}
    try:
        db.prune_decisions(30)      # 流水只留 30 天, 否则一天上千行
    except Exception:  # noqa: BLE001
        pass
    _log(f"\n本轮完成: 评估 {len(ds)} 条, 建议发 {len(pubs)} 条, "
         f"出稿 {ok_articles} 篇 / {ok_tasks} 版")
    return res


if __name__ == "__main__":
    import sys as _sys

    n = int(_sys.argv[1]) if len(_sys.argv) > 1 else 10
    for d in evaluate()[:n]:
        print(detail(d))
        print()
