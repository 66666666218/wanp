"""热度窗口 —— 算「现在发还能不能吃到起势期」。

## 先讲清楚这份数据能算什么、不能算什么（别自欺）

用户的想法是"越新鲜、没人发过的能抓住起势期；都在发了流量见顶，我们再发就是吃尾巴"。
方向是对的，但**用这份库验证不了"阅读数随发布时点下降"**，原因是测量的：

- `read_num` 是**单次快照**（`sample_count` 全是 1，`read_num == first_read_num`），
  采到时刻 `traffic_at` 距发布 7~61 小时不等（中位 34h）→ 不同文章读的不是同一个时间点。
- 唯一能控住这个偏差的子集只有 **160 篇**（账号有 ≥5 篇基线 + 采样窗口 12-48h）。
  在这 160 篇里跑出来的结果是：**首发那篇相对自己账号基线是 0.67，第 3-8 篇反而 1.2-1.3**
  —— 和数据要证明的结论相反。这个反直觉结果 n 太小、且混着"小号抢先发、大号跟风"的选择偏差，
  **不能当结论用**。

所以这里**不猜阅读数**，只算能可靠测到的三件事：

1. **生命周期位置**：一个资源从首发到现在走完了它传播周期的百分之几；
2. **当前密集度**：近 48 小时有多少篇在发它（拥挤度），以及相对前段是加速还是熄火；
3. **需求侧温度**：闲鱼在卖条数（有人真在花钱买）。

## 生命周期曲线（实测, 不是拍脑袋）

989 个带盘链的资源里，取 123 个被发过 ≥4 篇的，按"首发后第 N 天为止已发的篇数 / 总篇数"
取中位数得到（`LIFECYCLE`）：

    第1天 25% · 第2天 36% · 第3天 45% · 第4天 50% · 第5天 50%
    第7天 60% · 第10天 86% · 第14天 100%

⇒ **一半的传播在头 4 天完成，86% 在头 10 天**。这就是窗口期的硬事实：
波跨度中位 10.1 天、p90 22 天；首发当天通常只有 1 篇在发（中位 1、p90 3）
—— 也就是说绝大多数资源是"某个号先发，其他号陆续跟"，而不是一夜爆开。

## 公式

    U  = 1 - R(age)                     剩余窗口（1=刚起势, 0=已被发完）
    f  = 1.0 / 0.75 / 0.40              按加速比分档(加速/平台/熄火)
    C  = 已有多少个不同号在发它            拥挤度（号越多越是吃尾气）
    D  = 需求归一（闲鱼在卖条数, 对数归一)

    窗口分 W = 100 · U · f · 1/(1+0.30·max(0,C-2)) · (0.6 + 0.4·D)

分档：**W≥60 立刻发 / 40-60 可以发 / <40 吃尾气**。
"""
from __future__ import annotations

import math
import os
import re
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from core.log import log as _log

#: 实测生命周期累计曲线（首发后第 N 天 → 已发篇数占比中位）
LIFECYCLE: tuple[tuple[float, float], ...] = (
    (0.0, 0.10), (1.0, 0.25), (2.0, 0.36), (3.0, 0.45), (4.0, 0.50),
    (5.0, 0.50), (7.0, 0.60), (10.0, 0.86), (14.0, 1.00),
)


def cum_ratio(age_days: float) -> float:
    """首发后 `age_days` 天, 这个资源在生态里已经被发掉了多少比例的"份额"。

    线性插值, 超出 14 天按 1.0（已经发完）。
    """
    a = max(float(age_days or 0), 0.0)
    pts = LIFECYCLE
    if a >= pts[-1][0]:
        return 1.0
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if a <= x1:
            if x1 == x0:
                return y1
            return y0 + (y1 - y0) * (a - x0) / (x1 - x0)
    return 1.0


@dataclass
class Heat:
    res_key: str = ""
    posts: int = 0
    authors: int = 0
    age_days: float = 0.0
    recent48: int = 0        # 近 48h 新增篇数
    prior_rate: float = 0.0  # 48h 之前那段的日均篇数
    accel: float = 1.0       # 份额加速比(见下)
    remaining: float = 0.0   # 剩余窗口
    demand_n: float = 0.0    # 需求归一 0-1
    xianyu: int = 0
    score: float = 0.0
    stage: str = "未知"
    data_ok: bool = True     # 采集是否足以支撑判断
    conf: float = 1.0        # 进决策时该给多少权重(见 measure 里的降级档)
    note: str = ""

    def __bool__(self) -> bool:
        return self.posts > 0


def _accel_factor(accel: float) -> float:
    if accel >= 1.5:
        return 1.0
    if accel >= 0.7:
        return 0.75
    return 0.40


def _demand_norm(n: int) -> float:
    """闲鱼在卖条数 → 0-1。300 条封顶（实测最热的模板类也就 200+）。"""
    try:
        n = max(int(n or 0), 0)
    except (TypeError, ValueError):
        return 0.0
    if n <= 0:
        return 0.0
    return min(1.0, math.log10(1 + n) / math.log10(1 + 300))


def stage_of(age_days: float, accel: float, posts: int,
             remaining: float | None = None) -> str:
    """阶段标签。

    ★ 只有 1 篇的资源算不出加速比(没有"前段"可比), 只能按年龄判 ——
      硬套 accel=1.0 会把一条 3 天前的孤帖说成"平台期", 与窗口分的结论打架。
    ★ "尾声"**只给生命周期真的走完的**(剩余窗口 ≤5%)。踩过的坑: 原先 age>3 天的孤帖
      也返回"尾声", 而那时曲线才走到 45%、还剩一半窗口 —— 同一个词被用在
      "扩散停了"和"周期结束了"两件事上, 看报表的人(包括我自己)会误判。
      停了的叫"孤帖停滞", 在减速的叫"衰退期", 都还有窗口可吃。
    """
    if remaining is not None and remaining <= 0.05:
        return "尾声"
    if posts < 2:
        if age_days <= 1.5:
            return "起势期"
        if age_days <= 3.0:
            return "平台期"
        return "孤帖停滞"
    if accel >= 1.5:
        return "加速期"
    if accel >= 0.7:
        return "平台期"
    return "衰退期"


def score_of(h: Heat) -> float:
    """窗口分 0-100。公式见模块顶部。

    ★ 拥挤度用的是**已经有多少个不同的号在发它**, 不是"近48h有几篇"。
      后者会跟加速比打架: 一个刚起来、48 小时被 2 个号发的资源,
      用篇数算会被打成"拥挤", 而它恰恰是最该抢的。真正的竞争压力来自
      "这个资源已经被多少个号占过位"。
    """
    u = max(0.0, min(1.0, h.remaining))
    f = _accel_factor(h.accel)
    crowd = 1.0 / (1.0 + 0.30 * max(0, h.authors - 2))
    d = 0.6 + 0.4 * max(0.0, min(1.0, h.demand_n))
    return round(100.0 * u * f * crowd * d, 1)


#: 近 48h 全库带盘链文章少于这个数 → 采集不足以判断, 不给结论
MIN_CORPUS_48H = 20

#: 采集塌方但样本仍大于这个数 → 降级使用(给 conf 0.35, 不归零)。
#: ★ 为什么不一刀切归零: 2026-10-19 起 redian 采集从 140/天掉到 20/天,
#:   但 48h 内仍有 39 篇——39 个样本做**相对排序**是有信息量的,
#:   全归零等于这个模块在采集修好之前彻底报废。降权的意思是"信一半", 不是"当没有"。
MIN_DEGRADE_48H = 8

#: 降级档的置信度。故意不设 0.5: 采集率只剩两成时, 排序方向可信、绝对值不可信。
DEGRADE_CONF = 0.35


# ---------------------------------------------------------------- 题材级聚合
#
# ★ 为什么必须有"题材级"这一层（2026-11-24 归因）：
#   一个热点被 15 个号追发时，**每个号都用自己的盘链**。按 res_key 统计时
#   posts=12 但 authors=1，`crowd = 1/(1+0.30*max(0,authors-2))` 永远是满值，
#   于是全库都在追的过气题材在 res_key 层面被判成"加速期"，系统继续出稿。
#   实测：麦穗与羊 15 个号共 101 篇，res_key 层各自 authors=1 → 热度 10.3(衰退期)；
#   题材层 authors=15、近 48h 加速比 0.58 → 热度 1.1，这才是真实位置。

#: 题材键最短长度。低于它的（"资料"/"收藏"）是通用词，会把不相干资源并成一族。
MIN_TOPIC_KEY = 4
#: 允许把碎片键并回父键的两个门槛：父键自身至少这么多篇，且至少含 2 个汉字。
#: （"2026"这种纯年份键能匹配到全库几千篇，不加中文门槛会把一切吞进一个题材）
MIN_PARENT_POSTS = 5
MIN_PARENT_CJK = 2
#: 题材级"过气"判据：多少个不同号、总共多少篇、近 48h 加速比低于多少。
#: 与 server/cloud_data/heat.py 同名常量保持一致，均可用环境变量覆盖。

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_GENERIC_TOPIC = re.compile(
    r"(入口直达|直达链接|附链接|一键安装|测试可用|绿色版|无水印|附教程|附获取教程|"
    r"入口|直达|链接|直链|连接|获取|自取|教程|安装|下载|领取|地址|"
    r"最新|免费|限时|速存|亲测|完整版|复活版|更新|口令|一键|高清|超清|"
    r"破解|无广|最近|近期|今日|今天|全网|爆火|爆款|超火|火爆|宝藏|小众)")
_TOPIC_NOISE = re.compile(r"[\s\W_]+", re.UNICODE)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return float(default)


TOPIC_OVER_AUTHORS = int(_env_float("TOPIC_GUARD_AUTHORS", 8))
TOPIC_OVER_POSTS = int(_env_float("TOPIC_GUARD_POSTS", 20))
TOPIC_OVER_ACCEL = _env_float("TOPIC_GUARD_ACCEL", 0.7)
#: 多少个号在发同一题材时，就把热度因子切成题材级（res_key 的 authors 已失真）
TOPIC_FACTOR_MIN_AUTHORS = int(_env_float("TOPIC_FACTOR_MIN_AUTHORS", 3))


def topic_key(title: str) -> str:
    """把一个标题归到「题材」—— 同一资源被不同号换皮后仍能并到一起。

    优先复用实体台账的键（`pipeline.entity.entity_key`，与决策的"一词一号"
    同源），拿不到时退回本模块的正则剥离。太短/太泛的键返回空串。
    """
    try:
        from pipeline import entity as _ent

        k = _ent.entity_key(title or "")
    except Exception:  # noqa: BLE001 - 实体键不可用不能拖垮热度
        k = ""
    if not k:
        k = _TOPIC_NOISE.sub(
            "", _GENERIC_TOPIC.sub(" ", (title or "").lower()))
    return k if len(k) >= MIN_TOPIC_KEY else ""


def _rollup(raw: dict[str, list]) -> dict[str, str]:
    """把「麦穗与羊原稿pdf哪里找」这类碎片键并回更短的父键。

    ★ 只看"父键自身够不够多篇"会误伤：`2026` 这种纯年份键在全库有几千篇，
      一定要含 ≥2 个汉字才允许当父键，否则整个库会被并成一个题材。
    """
    memo: dict[str, str] = {}

    def _up(k: str) -> str:
        if k in memo:
            return memo[k]
        best = k
        for n in range(len(k) - 1, MIN_TOPIC_KEY - 1, -1):
            p = k[:n]
            if (len(raw.get(p) or ()) >= MIN_PARENT_POSTS
                    and len(_CJK_RE.findall(p)) >= MIN_PARENT_CJK):
                best = p
                break
        memo[k] = k if best == k else _up(best)
        return memo[k]

    for k in raw:
        _up(k)
    return memo


def _topic_index(ttl: int = 300) -> tuple[dict[str, list], dict[str, str]]:
    """题材键 → [(发布时间, 作者)]，以及碎片键到题材键的归并表。

    与 `_post_index` 同源同缓存周期；单独扫一遍是因为那里只有盘链维度，
    拿不到标题。
    """
    with _lock:
        hit = _CACHE.get("topic")
    if hit and time.time() - hit[0] < ttl:
        return hit[1], hit[2]
    from sources.redian_source import connect_redian

    sql = ("SELECT a.title, a.publish_at, COALESCE(a.author,''), a.created_at "
           "FROM wechat_pan_links p JOIN wechat_articles a ON a.id=p.article_id")
    try:
        with connect_redian() as c:
            rows = list(c.execute(sql))
    except Exception as e:  # noqa: BLE001
        _log(f"热度窗口: 读题材失败 {e}")
        rows = []
    raw: dict[str, list] = defaultdict(list)
    for title, pub, au, made in rows:
        t = _parse(pub) or _parse(made)
        k = topic_key(title or "")
        if t and k:
            raw[k].append((t, au))
    resolve = _rollup(raw)
    idx: dict[str, list] = defaultdict(list)
    for k, lst in raw.items():
        idx[resolve[k]].extend(lst)
    data = dict(idx)
    with _lock:
        _CACHE["topic"] = (time.time(), data, resolve)
    return data, resolve


def topic_of(title: str) -> str:
    """标题 → 归并后的题材键（碎片键会并回父键）。空串表示无法归类。"""
    k = topic_key(title)
    if not k:
        return ""
    _idx, resolve = _topic_index()
    return resolve.get(k, k)


# ---------------------------------------------------------------- 打分
def verdict(score: float, data_ok: bool = True, conf: float | None = None) -> str:
    """窗口分 → 行动建议。

    ★ 三档, 别混:
      · conf = 0(采集样本都不够) → 直接说"采集不足", 不给行动建议;
      · 0 < conf < 1(塌方降级)   → 给出真实结论, 但带 `*` 标记"方向可信、绝对值不可信";
      · conf = 1                 → 干净结论。
      不传 conf 时按 data_ok 二值化, 保持老调用方行为不变。
    """
    c = (1.0 if data_ok else 0.0) if conf is None else conf
    if c <= 0:
        return "采集不足"
    if score >= 60:
        v = "抢发"
    elif score >= 40:
        v = "可发"
    elif score >= 25:
        v = "观望"
    else:
        v = "别发"
    return v if c >= 1.0 else v + "*"


# ---------------------------------------------------------------- 数据

def _parse(s: str) -> datetime | None:
    try:
        return datetime.strptime((s or "")[:19], "%Y-%m-%d %H:%M:%S")
    except Exception:  # noqa: BLE001
        return None


_CACHE: dict[str, tuple[float, dict]] = {}
#: 全库索引可能被后台线程与请求线程同时重建
_lock = threading.Lock()


def _post_index(ttl: int = 300) -> dict[str, list]:
    """res_key → [(publish_time, author)]。一次扫全库, 5 分钟内复用。"""
    with _lock:
        hit = _CACHE.get("idx")
    if hit and time.time() - hit[0] < ttl:
        return hit[1]

    from sources.redian_source import connect_redian, resource_key

    out: dict[str, list] = defaultdict(list)
    all_times: list[datetime] = []
    # ★ publish_at 有 31% 是空的(全库 808/2618, 集中在 source='listen' 的采集路径),
    #   不兜底就等于丢掉三分之一的扩散证据。用入库时间 created_at 顶上:
    #   listen 源是准实时采的, created_at 与真实发布相差通常在小时级, 够用。
    sql = ("SELECT p.pan_url, a.publish_at, COALESCE(a.author,''), a.created_at "
           "FROM wechat_pan_links p JOIN wechat_articles a ON a.id=p.article_id")
    try:
        with connect_redian() as c:
            rows = list(c.execute(sql))
    except Exception as e:  # noqa: BLE001
        _log(f"热度窗口: 读 redian 失败 {e}")
        rows = []
    for pan, pub, au, made in rows:
        t = _parse(pub) or _parse(made)      # 没发布时间就退回入库时间
        k = resource_key(pan or "")
        if t and k:
            out[k].append((t, au))
            all_times.append(t)
    data = dict(out)
    with _lock:
        _CACHE["idx"] = (time.time(), data)
        _CACHE["all"] = (time.time(), all_times)
    return data


def clear_cache() -> None:
    """清掉全库索引缓存(测试与手动重算时用)。"""
    with _lock:
        _CACHE.clear()


def topic_note(title: str) -> str:
    """题材热度的一行说明，给决策页/日志看（无题材时返回空串）。"""
    h = measure_topic(title)
    if not h:
        return ""
    return (f"题材「{h.res_key}」{h.stage} · {h.posts} 篇/{h.authors} 个号 · "
            f"加速比 {h.accel:g} · 剩余窗口 {h.remaining:.0%} · 热度 {h.score:g}")


def _corpus(now: datetime) -> tuple[list[datetime], int, float]:
    """全库带盘链文章的发布时间表, 以及 (近48h篇数, 近期日均)。

    ★ 这是本模块的"免疫机制": 增量信号必须是**相对份额**而不是绝对篇数。
      实测 2026-10-19 起 redian 采集塌了(10-18 有 127 篇, 10-21 全天只有 10 篇),
      用绝对"近48h新增"会把所有资源都判成熄火 —— 塌的是分母, 不是资源。
    ★ 基线用**近 14 天**的日均, 不用全历史: 采集速率换过好几档,
      拿 8 月的稀疏期平均会给出一个偏低的门槛, 等于检测不出停摆。
    """
    _post_index()
    with _lock:
        hit = _CACHE.get("all")
    times: list[datetime] = hit[1] if hit else []
    if not times:
        return [], 0, 0.0
    # ★ 与 `_measure_list` 同理：回放到历史时点时，未来那些篇不能算进"近 48h"，
    #   否则采集充足度 data_ok 会用未来数据判断过去（回测里最隐蔽的一种穿越）。
    recent = sum(1 for t in times
                 if 0 <= (now - t).total_seconds() <= 48 * 3600)
    # 基线窗口: [-14天, -2天) —— 与"近48h"不重叠, 避免自己跟自己比
    base = [t for t in times
            if 2 * 86400 <= (now - t).total_seconds() < 14 * 86400]
    daily = len(base) / 12.0 if base else 0.0
    return times, recent, daily


def measure(res_key: str, xianyu: int = 0, now: datetime | None = None,
            demand_n: float | None = None) -> Heat:
    """算一个资源现在的热度窗口。取不到数据就返回空 Heat(不编数)。

    demand_n: 需求归一的显式覆盖(0-1)。用于"需求源被关掉"的场景 ——
      此时 xianyu=0 是**数据缺失**, 不是"确认没人要", 用 0.5 中性值,
      避免把整项分数无理由压低 40%。传 None 时仍按闲鱼条数归一(老行为)。
    """
    if not res_key:
        return Heat()
    idx = _post_index()
    lst = idx.get(res_key) or []
    if not lst:
        return Heat()
    return _measure_list(
        lst, key=res_key, xianyu=xianyu, now=now, demand_n=demand_n)


def _measure_list(lst: list, *, key: str, xianyu: int = 0,
                  now: datetime | None = None,
                  demand_n: float | None = None,
                  kind: str = "") -> Heat:
    """`[(发布时间, 作者)]` → Heat。res_key 与题材两个入口共用同一套公式。

    kind 只影响 note 的措辞（"个号发过"在题材维度是"个号在追"）。
    """
    now = now or datetime.now()
    # ★ 必须砍掉 `now` 之后才发布的文章（2026-11-25 修）：
    #   `_post_index()` 给的是全库时间表，不带 now 过滤。用历史时点回放时，
    #   "未来"那些篇会被算进 posts/authors，而且 `(now - t) < 0` 也满足
    #   `<=48h` → 未来文章反而被当成"近 48h 新增"，加速比直接虚高。
    #   这条只影响回放/复盘；实时调用时 lst 里本来就没有未来时间。
    lst = sorted(t for t in lst if t[0] <= now)
    if not lst:
        return Heat()
    t0 = lst[0][0]
    age = max((now - t0).total_seconds() / 86400.0, 0.0)
    recent = sum(1 for t, _ in lst
                 if 0 <= (now - t).total_seconds() <= 48 * 3600)
    older = len(lst) - recent

    _all, corpus_recent, corpus_rate = _corpus(now)
    # 采集够不够: 近 48h 全库篇数要占到"按近期速率应有的量"的四成以上。
    # ★ 固定阈值(比如 20 篇)不靠谱 —— 历史速率本身会变; 用比例才自适应。
    expect48 = max(corpus_rate * 2.0, 1.0)
    data_ok = corpus_recent >= max(MIN_CORPUS_48H, 0.4 * expect48)
    # 三档: 够用 → 满权; 塌方但还有样本 → 降权参考; 样本太少 → 完全让位
    if data_ok:
        conf = 1.0
    elif corpus_recent >= MIN_DEGRADE_48H:
        conf = DEGRADE_CONF
    else:
        conf = 0.0

    # 加速比 = 近 48h 日均 ÷ 48h 之前的日均。
    # ★ 两个坑:
    #   ① 分子必须做**采集补偿**: redian 停摆时"近48h篇数"会假性归零,
    #      塌的是分母不是资源 —— 按"近48h全库篇数 / 常规日均"折算回正常水位。
    #      只补不足、不放大(completeness 上限锁 1.0), 否则采集超量时会把一切吹成加速。
    #   ② 上限 3.0: 一两篇的小样本比值没有信息量, 放开就顶到天上。
    prior_span = max(age - 2.0, 0.5)
    prior_rate = older / prior_span
    if len(lst) < 2:
        accel = 1.0      # 只有一篇, 没有"前段"可比, 交给年龄和剩余窗口判
    else:
        recent_per_day = recent / 2.0
        if corpus_rate > 0 and corpus_recent > 0:
            completeness = min(1.0, max(corpus_recent / 2.0, 0.1) / corpus_rate)
            recent_per_day = recent_per_day / completeness
        accel = min(recent_per_day / max(prior_rate, 0.15), 3.0)

    h = Heat(
        res_key=key,
        posts=len(lst),
        authors=len({a for _t, a in lst if a}),
        age_days=round(age, 2),
        recent48=recent,
        prior_rate=round(prior_rate, 2),
        accel=round(min(accel, 9.99), 2),
        remaining=round(1.0 - cum_ratio(age), 3),
        xianyu=int(xianyu or 0),
        data_ok=data_ok,
        conf=conf,
    )
    h.demand_n = (round(float(demand_n), 3) if demand_n is not None
                  else round(_demand_norm(h.xianyu), 3))
    h.stage = stage_of(age, h.accel, h.posts, h.remaining)
    # ★ 生命周期已经走完(剩余窗口 ≤5%)的资源, 不管"加速比"算出来多高都是尾声 ——
    #   一个月前的老资源偶尔被谁翻出来发一篇, 份额加速比会虚高, 那不是起势。
    #   这条判断已在 stage_of 里落到"remaining<=0.05 → 尾声", 不再在这里二次覆盖。
    h.score = score_of(h)
    if data_ok:
        gap = ""
    elif conf > 0:
        gap = (f" · ⚠采集塌方(近48h全库仅 {corpus_recent} 篇, 常规 "
               f"{corpus_rate * 2:.0f} 篇) → 降级参考, 只看相对排序")
    else:
        gap = f" · ⚠采集不足(近48h全库仅 {corpus_recent} 篇) → 本项不参与决策"
    demand_note = " · 需求信号已关闭(按中性 0.5 计)" if demand_n is not None else ""
    if kind == "topic":
        who = f"题材「{key}」已被 {h.posts} 篇 / {h.authors} 个号在追"
    else:
        who = f"已被 {h.posts} 篇/{h.authors} 个号发过"
    h.note = (f"{h.stage} · 首发后 {h.age_days:.1f} 天 · {who} · "
              f"近48h 新增 {h.recent48} 篇(加速比 {h.accel:g}) · "
              f"剩余窗口 {h.remaining:.0%} · 闲鱼 {h.xianyu} 条{gap}{demand_note}")
    return h


def measure_topic(title: str, *, xianyu: int = 0, now: datetime | None = None,
                  demand_n: float | None = None) -> Heat:
    """按「题材」而不是盘链算热度 —— 追上同一个热点但各自换盘链的情况。

    返回空 Heat 表示这个标题归不到题材（或该题材库里没数据）。
    """
    key = topic_of(title)
    if not key:
        return Heat()
    idx, _resolve = _topic_index()
    lst = idx.get(key) or []
    if not lst:
        return Heat()
    return _measure_list(lst, key=key, xianyu=xianyu, now=now,
                         demand_n=demand_n, kind="topic")


def topic_over(text: str, h: Heat | None = None) -> str:
    """题材过气拦截 —— 返回拦截原因, 不该拦返回空串。纯函数, 便于单测。

    ★ 判据必须同时满足三条，缺一条就会误伤：
      ① 已经在追的号 ≥ TOPIC_OVER_AUTHORS（默认 8）—— 少数几个号试水不算过气；
      ② 累计篇数 ≥ TOPIC_OVER_POSTS（默认 20）—— 样本太少，加速比没有意义；
      ③ 近 48h 加速比 < TOPIC_OVER_ACCEL（默认 0.7）—— 扩散已经停下来了。
      只卡"尾声"是不够的：麦穗首发 9 天、剩余窗口 23%，stage 是"衰退期"，
      按 remaining 判根本拦不住，但 15 个号追了 6 天、加速比 0.58 是明确的过气信号。
    ★ 采集塌方(conf=0)时不给结论：这时"近 48h 新增少"可能是没采到，不是没人发。
    """
    if h is None:
        h = measure_topic(text)
    if not h or h.conf <= 0:
        return ""
    if h.authors < TOPIC_OVER_AUTHORS or h.posts < TOPIC_OVER_POSTS:
        return ""
    if h.accel >= TOPIC_OVER_ACCEL:
        return ""
    return (f"题材「{h.res_key}」已被 {h.authors} 个号追了 {h.posts} 篇, "
            f"近48h 加速比 {h.accel:g}(< {TOPIC_OVER_ACCEL:g}) → 扩散已停, "
            f"热度过了, 现在发是吃尾气")


def topic_factor(title: str) -> float | None:
    """题材级热度分 —— 只在"res_key 层面作者数已失真"时用于替换 heat 因子。

    返回 None 表示照常按盘链算。盘链层 authors ≥ TOPIC_FACTOR_MIN_AUTHORS
    时拥挤度惩罚本来就生效了，不需要题材层再兜一次。
    """
    h = measure_topic(title)
    if not h or h.authors < TOPIC_FACTOR_MIN_AUTHORS:
        return None
    return h.score


def rank(res_keys, xianyu_map: dict[str, int] | None = None,
         now: datetime | None = None) -> list[Heat]:
    """批量算并按窗口分降序。`xianyu_map` 由调用方补齐(避免这里去查需求索引)。"""
    xm = xianyu_map or {}
    out = []
    for k in res_keys:
        h = measure(k, xianyu=xm.get(k, 0), now=now)
        if h:
            out.append(h)
    out.sort(key=lambda h: -h.score)
    return out
