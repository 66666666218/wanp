"""对标画像 —— 让洗稿"知道这类内容在这里长什么样"。

★ 这里要解决的是一个真实缺陷:
   原来的"对标"只做了两件事 —— 给候选打一个阅读数分(decider 的 bench 因子),
   以及数一数同一资源被几个号发过(supply 因子)。但**洗稿本身完全没用到对标**:
   模型只看到"这一篇原文", 不知道同类内容在市场上是什么标题、多长、要不要分点。

   结果就是: 洗出来的稿子文风再好, 也是"闭着眼睛写"的 —— 标题长度、信息密度、
   是否用数字/括号, 全凭模型自己的习惯, 和对标号实际跑出来的东西没关系。

这个模块把"同类文章"提炼成一段**可执行的写作参考**, 注入 prompt:
  - 发布密度: 几个号在发、跨度多少天(判断题材是长尾还是一波流)
  - 标题结构: 长度中位数、多少比例带数字/带括号
  - 示例标题: 最多 3 条, **明令禁止复用**, 只用来理解风格

★ 两条硬约束:
  1. 只给**结构统计 + 少量示例**, 绝不把别人的正文喂给模型(那是抄袭, 不是对标);
  2. 出稿后必须回检标题有没有和对标标题撞 —— `title_clash()`, 撞了就重写。
     去重闸(dedup)只比"自己发过的", 比不到"别人发过的", 这个盲区由这里补上。
"""
from __future__ import annotations

import statistics
from dataclasses import dataclass, field

from sources.redian_source import Candidate, Peer, similar_articles

# 样本太少时不给参考 —— 3 条同类就总结"规律", 只会把噪声当规律
MIN_PEERS = 3
# 标题撞车阈值: 与任一示例标题的最长公共子串达到这个长度就判撞
CLASH_CHARS = 8


@dataclass
class Profile:
    n_peers: int = 0
    n_benchmarks: int = 0          # 多少个不同对标号在发
    bench_names: list[str] = field(default_factory=list)   # 这些号的名字(给界面/日志用)
    bench_active: int = 0          # 其中还在正常更新的有几个
    n_same_res: int = 0            # 同一网盘资源被几篇引用
    read_known: int = 0            # 其中多少抓到阅读数
    read_p50: int = 0
    read_max: int = 0
    title_len_p50: int = 0
    title_len_min: int = 0
    title_len_max: int = 0
    pct_number: float = 0.0        # 标题含阿拉伯数字的比例
    pct_bracket: float = 0.0       # 含【】（）() 等补充
    pct_question: float = 0.0      # 设问/感叹
    first_seen_days: float = 0.0
    samples: list[str] = field(default_factory=list)
    peers: list[Peer] = field(default_factory=list)

    @property
    def enough(self) -> bool:
        return self.n_peers >= MIN_PEERS


def _mask_shared(title: str, own: str, min_len: int = 6, rounds: int = 2) -> str:
    """把示例标题里与原文标题共有的长片段替换成「资源名」。

    ★ 实测的坑: 同类文章的标题几乎都以同一个前缀开头(比如都以【某课程名】起头)。
      原样喂给模型, 模型很自然就会沿用这个前缀 —— 写出来的标题和原文、和对标号
      同时撞车。既学不到东西, 又制造风险。
      所以保留**结构**(括号、数字、后缀), 只抹掉**共有的具体词**。
    """
    from pipeline.originality import _longest_common

    out = title or ""
    for _ in range(rounds):
        n, seg = _longest_common(out, own or "")
        # seg 必须在 out 里才替换得动; 已经替换过的不再重复处理
        if n < min_len or not seg or seg not in out or "「资源名」" in seg:
            break
        out = out.replace(seg, "「资源名」", 1)
    return out


def profile(cd: Candidate, days: int = 60, limit: int = 40) -> Profile:
    peers = similar_articles(cd, days=days, limit=limit)
    p = Profile(n_peers=len(peers), peers=peers)
    if not peers:
        return p

    p.n_same_res = sum(1 for x in peers if x.same_resource)
    p.n_benchmarks = len({x.author for x in peers if x.author})
    # 这些号是谁、还活不活 —— 以前只有 author 名, 不知道是不是僵尸号。
    # 一个半年不更新的号在发某个资源, 说明不了当下的市场热度。
    try:
        from sources.redian_source import benchmark_map

        bm = benchmark_map()
        names: list[str] = []
        active = 0
        for bid, x in bm.items():
            if x["name"] and any((p.author or "") == x["name"] for p in peers):
                names.append(x["name"])
                if x["active"]:
                    active += 1
        p.bench_names = names[:8]
        p.bench_active = active
    except Exception:  # noqa: BLE001
        pass

    reads = sorted(x.read_num for x in peers if x.is_hit)
    p.read_known = len(reads)
    if reads:
        p.read_p50 = int(statistics.median(reads))
        p.read_max = reads[-1]

    lens = sorted(len(x.title) for x in peers if x.title)
    if lens:
        p.title_len_p50 = int(statistics.median(lens))
        p.title_len_min, p.title_len_max = lens[0], lens[-1]
    titles = [x.title for x in peers if x.title]
    if titles:
        p.pct_number = round(100 * sum(any(ch.isdigit() for ch in t) for t in titles) / len(titles))
        p.pct_bracket = round(100 * sum(any(b in t for b in "【】（）()[]") for t in titles) / len(titles))
        p.pct_question = round(100 * sum(("？" in t or "?" in t or "！" in t) for t in titles) / len(titles))

    # 最早出现距今多少天 —— 判断是"长尾还在被发"还是"一波流"
    from datetime import datetime

    from core.timeutil import parse_local

    olds = [parse_local(x.created_at) for x in peers]
    olds = [d for d in olds if d]
    if olds:
        p.first_seen_days = round((datetime.now() - min(olds)).total_seconds() / 86400, 1)

    # 示例只取"跑得好的"或"最新的一批": 有阅读数就按阅读取, 没有就按相似度取前 3。
    # ★ 必须排除与原文标题归一后相同的那些 —— 模型已经拿到原标题了, 再把同标题的
    #   另一篇文章塞给它, 唯一的效果就是诱发照抄(实测示例里就混进过与原文一字不差的标题)。
    from sources.redian_source import norm_title

    own = norm_title(cd.title)
    ranked = sorted(peers, key=lambda x: (-x.read_num, -x.sim)) if p.read_known else peers
    p.samples = [_mask_shared(x.title, cd.title) for x in ranked
                 if x.title and norm_title(x.title) != own][:3]
    return p


def render(p: Profile) -> str:
    """渲染成注入 prompt 的文本。样本不足时返回空串（宁可不给, 也不给噪声）。"""
    if not p.enough:
        return ""

    lines = [f"【对标参考】同类内容近 60 天被 {max(p.n_benchmarks, 1)} 个对标号发了 "
             f"{p.n_peers} 次" + (f"，最早的已 {p.first_seen_days:.0f} 天" if p.first_seen_days else "") + "。"]
    if p.n_same_res:
        lines.append(f"其中 {p.n_same_res} 篇用的是同一个网盘资源（说明这份资源当下正热）。")
    if p.read_known:
        line = f"抓到阅读数的 {p.read_known} 篇里，中位数 {p.read_p50}、最高 {p.read_max}。"
        if p.read_max < 500:
            line += "量级不大——说明这类内容靠标题带不来多少量，正文价值比标题更重要。"
        lines.append(line)
    else:
        lines.append("这批样本没抓到阅读数，所以只参考它们的**结构**，不参考数据表现。")

    # ★ 对标号的标题普遍很长(实测中位 31-50 字), 那是靠堆关键词吃微信搜索;
    #   直接把这个长度当目标会让稿子变成关键词堆砌, 所以必须同时给出我们的取舍。
    struct = [f"对标号标题长度中位 {p.title_len_p50} 字（{p.title_len_min}-{p.title_len_max} 字）"]
    if p.pct_number >= 30:
        struct.append(f"{p.pct_number:.0f}% 带具体数字")
    if p.pct_bracket >= 30:
        struct.append(f"{p.pct_bracket:.0f}% 用括号补规格")
    if p.pct_question >= 30:
        struct.append(f"{p.pct_question:.0f}% 用设问/感叹")
    lines.append("；".join(struct) + "。")
    lines.append("对标号的高阅读标题，几乎都把「资源名 + 动作词（入口/直达/附链接/自取）」"
                 "放在显眼位置 —— 这是主页列表里能认出来、搜一搜能命中的关键。"
                 "长度控制在 15-30 字：资源名和动作词必须有，卖点可以精简；"
                 "不要为了显得高级写成“值不值得/适合谁”这种认不出资源的评测标题。")

    if p.samples:
        lines.append("参考标题（**只用来理解这类号的写法，严禁复用其中任何连续 5 字以上片段 —— "
                     "但资源名是专有名词，必须保留**；标题要自己重新组织）：")
        for t in p.samples:
            lines.append(f"- {t}")

    lines.append("要学的：标题的信息密度与规格交代方式、正文里「是什么/适合谁/怎么用」的展开顺序。"
                 "不要学：它们的原句、它们的夸张程度、它们的账号标识。")
    return "\n".join(lines)


def title_clash(new_title: str, p: Profile, threshold: int = CLASH_CHARS,
                ignore: str | None = None) -> tuple[str, int]:
    """出稿标题是否与对标标题撞车。返回 (最像的那条, 最长公共子串长度)。

    ★ 必须做这一步: dedup 只比"自己发过的稿", 比不到"别人发过的"。
      模型看了示例标题之后, 很容易顺手写一个跟示例高度相似的标题 ——
      发出去就是和对标号撞车, 平台侧一眼能看出同源。

    ignore: 资源名。同行都在发同一个资源，标题里出现同一个资源名是**事实**，
      不是撞车。以前不剔除，系统会把「演唱会座位模拟器」当成重合，逼模型
      改掉资源名，最后写出一堆认不出内容的评测标题。
    """
    from pipeline.originality import _longest_common

    def _strip(text: str) -> str:
        out = text or ""
        if ignore:
            out = out.replace(ignore, "")
        return out

    best, best_n = "", 0
    for t in p.samples:
        n, seg = _longest_common(_strip(new_title), _strip(t))
        if n > best_n:
            best, best_n = seg, n
    if best_n < threshold:
        return "", best_n
    return best, best_n
