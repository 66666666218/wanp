"""云端热度窗口 —— 从 redian 快照算资源生命周期位置、48h 加速比。

公式与 `pipeline/heat.py` 一致；服务端只读，缓存 5 分钟，按库文件 mtime 失效。

## 题材级聚合（与本地同源，2026-11-24）

一个热点被 15 个号追发时，**每个号都用自己的盘链**。按 res_key 统计时每条链
authors=1，拥挤度惩罚 `1/(1+0.30*max(0,authors-2))` 永远是满值 → 全库都在追的
过气题材在盘链层被判"加速期"。实测麦穗与羊：15 个号 101 篇，盘链层每条链
authors=1，题材层 15 号/101 篇/加速比 0.59 → 衰退期。

★ 服务端不能 import `pipeline.entity`（部署到 license_server 时没有这个包），
  所以这里自带一份标题 → 题材键的抽取，实测与 `entity_key` 在同批标题上
  归并结果一致（麦穗 101 篇全部并回「麦穗与羊」）。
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

from .db import redian_conn, redian_path

LIFECYCLE = (
    (0.0, 0.10), (1.0, 0.25), (2.0, 0.36), (3.0, 0.45), (4.0, 0.50),
    (5.0, 0.50), (7.0, 0.60), (10.0, 0.86), (14.0, 1.00),
)
MIN_CORPUS_48H = 20
MIN_DEGRADE_48H = 8
DEGRADE_CONF = 0.35
_SHARE_RE = re.compile(r"/s/([A-Za-z0-9_\-]+)")
_LOCK = threading.Lock()
_CACHE: dict[str, tuple] = {}
_TTL = 300


def resource_key(url: str) -> str:
    u = (url or "").strip().lower()
    m = _SHARE_RE.search(u)
    return m.group(1) if m else u


def cum_ratio(age_days: float) -> float:
    a = max(float(age_days or 0), 0.0)
    if a >= LIFECYCLE[-1][0]:
        return 1.0
    for (x0, y0), (x1, y1) in zip(LIFECYCLE, LIFECYCLE[1:]):
        if a <= x1:
            return y1 if x1 == x0 else y0 + (y1 - y0) * (a - x0) / (x1 - x0)
    return 1.0


@dataclass
class Heat:
    res_key: str = ""
    posts: int = 0
    authors: int = 0
    age_days: float = 0.0
    recent48: int = 0
    prior_rate: float = 0.0
    accel: float = 1.0
    remaining: float = 0.0
    demand_n: float = 0.0
    xianyu: int = 0
    score: float = 0.0
    stage: str = "未知"
    data_ok: bool = True
    conf: float = 1.0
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
    try:
        n = max(int(n or 0), 0)
    except (TypeError, ValueError):
        return 0.0
    if n <= 0:
        return 0.0
    return min(1.0, math.log10(1 + n) / math.log10(1 + 300))


def stage_of(age_days: float, accel: float, posts: int,
             remaining: float | None = None) -> str:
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
    u = max(0.0, min(1.0, h.remaining))
    f = _accel_factor(h.accel)
    crowd = 1.0 / (1.0 + 0.30 * max(0, h.authors - 2))
    d = 0.6 + 0.4 * max(0.0, min(1.0, h.demand_n))
    return round(100.0 * u * f * crowd * d, 1)


# ---------------------------------------------------------------- 题材级聚合
#
# 与 `pipeline/heat.py` 同名常量保持同值，可用同一组环境变量覆盖。
#: 题材键最短长度。低于它的（"资料"/"收藏"）是通用词，会把不相干资源并成一族。
MIN_TOPIC_KEY = 4
#: 前缀回卷的两个门槛：父键自身至少这么多篇，且至少含 2 个汉字。
#: （"2026"这种纯年份键能匹配到全库几千篇，不加中文门槛会把一切吞进一个题材）
MIN_PARENT_POSTS = 5
MIN_PARENT_CJK = 2


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return float(default)


#: 题材过气判据：号数、篇数、加速比三条同时满足才算过气（与本地一致）。
TOPIC_OVER_AUTHORS = int(_env_float("TOPIC_GUARD_AUTHORS", 8))
TOPIC_OVER_POSTS = int(_env_float("TOPIC_GUARD_POSTS", 20))
TOPIC_OVER_ACCEL = _env_float("TOPIC_GUARD_ACCEL", 0.7)
#: 多少个号在发同一题材时，就把热度因子切成题材级（res_key 的 authors 已失真）
TOPIC_FACTOR_MIN_AUTHORS = int(_env_float("TOPIC_FACTOR_MIN_AUTHORS", 3))

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
#: 通用/营销词与文件形态词：剥掉它们以后剩下的才是"资源本体"。
#: ★ 与本地 `entity._GENERIC` 相比多了原稿/pdf/电子版/可下载 这一组 ——
#:   服务端没有 titlecraft.resource_name 兜底，必须自己把「麦穗与羊 原稿【可下载】」
#:   和「麦穗与羊｜原稿未删版…」归到同一个「麦穗与羊」。
_GENERIC_TOPIC = re.compile(
    r"(入口直达|直达链接|附链接|一键安装|测试可用|绿色版|无水印|附教程|附获取教程|"
    r"入口|直达|链接|直链|连接|获取|自取|教程|安装|下载|领取|地址|"
    r"最新|免费|限时|速存|亲测|完整版|复活版|更新|口令|一键|高清|超清|"
    r"破解|无广|最近|近期|今日|今天|全网|爆火|爆款|超火|火爆|宝藏|小众|"
    r"原稿|未删版|未删减版|未删减|pdf|epub|电子版|可下载|可获取|可保存)")
#: 标题前缀里的情绪/热度背书，不是资源名的一部分
_TOPIC_PREFIX = re.compile(
    r"^(最近很火的|最近超火的|最近爆火的|最近爆火|全网都在找的|大家都在找的|"
    r"爆火全网的|火爆全网的|超火的|很火的|爆火的|最近|近期|全网疯传的|疯传的)")
_BRACKET = re.compile(r"[【（(\[]([^】）)\]]*)[】）)\]]")
_GENERIC_BRACKET = re.compile(
    r"(附|下载|链接|获取|教程|入口|直达|自取|最新|免费|完整版|复制|提取码|"
    r"全文|官网|安装|更新|备注|点击|可)")
_TOPIC_NOISE = re.compile(r"[\s\W_]+", re.UNICODE)
_SEG_SPLIT = re.compile(r"[|｜，,！!？?：:；;]")
_BOOK = re.compile(r"《([^》]{1,24})》")
#: 键尾的语气词 / 日期版本号，不能算进题材（2026-11-25 加）。
#: ★ 不加这条，同一个题材会被切碎成 1 篇 1 条：「情侣默契问卷入口来啦」→
#:   「情侣默契问卷来啦」、「星火外卖骑手端…9.13」→「星火外卖骑手端913」。
#:   碎片永远够不到 `posts>=TOPIC_OVER_POSTS`，拦截静默失效。
#:   本地走实体台账（`entity_key` 会剥这些），云端必须自己补。
#: ★ 日期必须**在归一之前**剥 —— `_TOPIC_NOISE` 会先把 `9.13` 的点去掉变成
#:   `913`，粘在键尾再也分不出来。
_DATE_TAIL = re.compile(r"[\s._\-/]?\d{1,2}[._\-/]\d{1,2}\D{0,2}$")
_TAIL_NOISE = re.compile(r"(来啦|来了|来袭|上线啦|上线了|更新啦|出炉|自取版)$")


def topic_key(title: str) -> str:
    """标题 → 题材键（未归并）。太短/太泛返回空串。

    顺序：书名号 → 剥通用括号 → 剥热度前缀 → 剥营销词 → 取第一个语义段。
    ★ 先剥括号再切段，否则「（附下载链接）」会把资源名切碎。
    ★ 书名号内容**全是通用词时不采用**，退回剥全书名号后的整标题（2026-11-25 修）。
      原实现在这种情况下直接返回空串，于是「花少2人格测试《直达免费链接入口》」
      归不到任何题材 —— 而这篇正是我们阅读 1457 的爆款，云端因此漏拦。
    """
    t = (title or "").strip()
    if not t:
        return ""
    m = _BOOK.search(t)
    if m:
        core = _TOPIC_NOISE.sub("", _GENERIC_TOPIC.sub(" ", m.group(1).lower()))[:18]
        if len(core) >= MIN_TOPIC_KEY:
            return core
        # 书名号里是「直达免费链接入口」这类通用词 —— 资源名在书名号外面
        t = _BOOK.sub(lambda mm: mm.group(1), t)
    t = _BRACKET.sub(
        lambda mm: "" if _GENERIC_BRACKET.search(mm.group(1) or "") else mm.group(1),
        t)
    t = _TOPIC_PREFIX.sub("", t)
    # ★ 日期版本号必须在归一（去标点）之前剥，否则 `9.13` 会变成 `913` 粘在键尾
    t = _DATE_TAIL.sub("", t)
    core = _TOPIC_NOISE.sub("", _GENERIC_TOPIC.sub(" ", t.lower()))
    segs = [s for s in _SEG_SPLIT.split(core) if s]
    core = (segs[0] if segs else core)[:18]
    # 语气词在去标点之后剥（它们本身就是汉字，不会被 _TOPIC_NOISE 吃掉）
    core = _TAIL_NOISE.sub("", core) or core
    return core if len(core) >= MIN_TOPIC_KEY else ""


def _rollup(raw: dict[str, list]) -> dict[str, str]:
    """把「麦穗与羊原稿pdf哪里找」这类碎片键并回更短的父键。

    与本地同一套规则：父键自身要 ≥MIN_PARENT_POSTS 篇且含 ≥2 个汉字。
    """
    memo: dict[str, str] = {}
    support = {k: len(v) for k, v in raw.items()}

    def _up(k: str) -> str:
        if k in memo:
            return memo[k]
        best = k
        for n in range(len(k) - 1, MIN_TOPIC_KEY - 1, -1):
            p = k[:n]
            if (support.get(p, 0) >= MIN_PARENT_POSTS
                    and len(_CJK_RE.findall(p)) >= MIN_PARENT_CJK):
                best = p
                break
        memo[k] = k if best == k else _up(best)
        return memo[k]

    for k in raw:
        _up(k)
    return memo


def _topic_index(db_path=None) -> tuple[dict[str, list], dict[str, str]]:
    """题材键 → [(发布时间, 作者)]，以及碎片键到题材键的归并表。"""
    path = str(db_path or redian_path())
    key = ("topic", path)
    hit = _CACHE.get("topic")
    if hit and hit[0] == key and time.time() - hit[1] < _TTL:
        return hit[2], hit[3]
    with _LOCK:
        hit = _CACHE.get("topic")
        if hit and hit[0] == key and time.time() - hit[1] < _TTL:
            return hit[2], hit[3]
        sql = ("SELECT a.title, a.publish_at, COALESCE(a.author,''), a.created_at "
               "FROM wechat_pan_links p JOIN wechat_articles a ON a.id=p.article_id")
        try:
            with redian_conn(path) as c:
                rows = list(c.execute(sql))
        except Exception:  # noqa: BLE001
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
        _CACHE["topic"] = (key, time.time(), data, resolve)
        return data, resolve


def topic_of(title: str) -> str:
    """标题 → 归并后的题材键（碎片键并回父键）。空串表示无法归类。"""
    k = topic_key(title)
    if not k:
        return ""
    _idx, resolve = _topic_index()
    return resolve.get(k, k)


def _parse(s: str) -> datetime | None:
    try:
        return datetime.strptime((s or "")[:19], "%Y-%m-%d %H:%M:%S")
    except Exception:  # noqa: BLE001
        return None


def _path_sig() -> tuple:
    p = redian_path()
    try:
        st = p.stat()
        return (str(p), st.st_mtime_ns, st.st_size)
    except OSError:
        return (str(p), 0, 0)


def _post_index(db_path=None) -> tuple[dict[str, list], list[datetime]]:
    """返回 (res_key → [(publish_time, author)], 全库时间表)。"""
    path = str(db_path or redian_path())
    key = (path,)
    hit = _CACHE.get("idx")
    if (hit and hit[0] == key and time.time() - hit[1] < _TTL):
        return hit[2], hit[3]
    with _LOCK:
        hit = _CACHE.get("idx")
        if hit and hit[0] == key and time.time() - hit[1] < _TTL:
            return hit[2], hit[3]
        out: dict[str, list] = defaultdict(list)
        all_times: list[datetime] = []
        sql = ("SELECT p.pan_url, a.publish_at, COALESCE(a.author,''), a.created_at "
               "FROM wechat_pan_links p JOIN wechat_articles a ON a.id=p.article_id")
        try:
            with redian_conn(path) as c:
                rows = list(c.execute(sql))
        except Exception:  # noqa: BLE001
            rows = []
        for pan, pub, au, made in rows:
            t = _parse(pub) or _parse(made)
            k = resource_key(pan or "")
            if t and k:
                out[k].append((t, au))
                all_times.append(t)
        data = dict(out)
        _CACHE["idx"] = (key, time.time(), data, all_times)
        return data, all_times


def clear_cache() -> None:
    _CACHE.clear()


def _corpus(times: list[datetime], now: datetime) -> tuple[int, float]:
    if not times:
        return 0, 0.0
    # ★ 只数 `now` 之前的（2026-11-25 与本地同步）：_post_index 给的是全库时间表，
    #   不过滤的话回放到历史时点会拿未来数据判过去的采集充足度。
    recent = sum(1 for t in times
                 if 0 <= (now - t).total_seconds() <= 48 * 3600)
    base = [t for t in times
            if 2 * 86400 <= (now - t).total_seconds() < 14 * 86400]
    daily = len(base) / 12.0 if base else 0.0
    return recent, daily


def corpus_of(now: datetime | None = None,
              db_path=None) -> tuple[int, float]:
    """全库 (近48h篇数, 近期日均) —— 批量打分时先取一次再传进 `measure`。"""
    _idx, all_times = _post_index(db_path)
    return _corpus(all_times, now or datetime.now())


def measure(res_key: str, xianyu: int = 0, now: datetime | None = None,
            demand_n: float | None = None, db_path=None,
            corpus: tuple[int, float] | None = None) -> Heat:
    """算一个资源现在的热度窗口；无数据返回空 Heat（不编数）。

    corpus: 预先算好的 `(近48h篇数, 近期日均)`。批量打分时传一次即可 ——
    否则每条候选都会重扫一遍全库时间表（万级），300 条候选就慢好几秒。
    """
    if not res_key:
        return Heat()
    idx, all_times = _post_index(db_path)
    lst = idx.get(res_key) or []
    if not lst:
        return Heat()
    return _measure_list(lst, all_times, key=res_key, xianyu=xianyu, now=now,
                         demand_n=demand_n, corpus=corpus)


def _measure_list(lst: list, all_times: list, *, key: str, xianyu: int = 0,
                  now: datetime | None = None,
                  demand_n: float | None = None,
                  kind: str = "",
                  corpus: tuple[int, float] | None = None) -> Heat:
    """`[(发布时间, 作者)]` → Heat。res_key 与题材两个入口共用同一套公式。

    kind 只影响 note 的措辞（"个号发过"在题材维度是"个号在追"）。
    corpus 见 `measure()`；不传时自己扫一遍全库时间表。
    """
    now = now or datetime.now()
    # ★ 与本地同步（2026-11-25）：砍掉 `now` 之后发布的文章。否则回放到历史时点时，
    #   未来的篇会被算进 posts/authors，且 `(now-t)<0` 也满足 `<=48h` → 被当成
    #   "近 48h 新增"，加速比虚高。实时调用时本来就没有未来时间，行为不变。
    lst = sorted(t for t in lst if t[0] <= now)
    if not lst:
        return Heat()
    t0 = lst[0][0]
    age = max((now - t0).total_seconds() / 86400.0, 0.0)
    recent = sum(1 for t, _a in lst
                 if 0 <= (now - t).total_seconds() <= 48 * 3600)
    older = len(lst) - recent

    corpus_recent, corpus_rate = corpus if corpus is not None else _corpus(all_times, now)
    expect48 = max(corpus_rate * 2.0, 1.0)
    data_ok = corpus_recent >= max(MIN_CORPUS_48H, 0.4 * expect48)
    if data_ok:
        conf = 1.0
    elif corpus_recent >= MIN_DEGRADE_48H:
        conf = DEGRADE_CONF
    else:
        conf = 0.0

    prior_span = max(age - 2.0, 0.5)
    prior_rate = older / prior_span
    if len(lst) < 2:
        accel = 1.0
    else:
        recent_per_day = recent / 2.0
        if corpus_rate > 0 and corpus_recent > 0:
            completeness = min(1.0, max(corpus_recent / 2.0, 0.1) / corpus_rate)
            recent_per_day = recent_per_day / completeness
        accel = min(recent_per_day / max(prior_rate, 0.15), 3.0)

    h = Heat(
        res_key=key, posts=len(lst),
        authors=len({a for _t, a in lst if a}),
        age_days=round(age, 2), recent48=recent,
        prior_rate=round(prior_rate, 2),
        accel=round(min(accel, 9.99), 2),
        remaining=round(1.0 - cum_ratio(age), 3),
        xianyu=int(xianyu or 0), data_ok=data_ok, conf=conf,
    )
    h.demand_n = (round(float(demand_n), 3) if demand_n is not None
                  else round(_demand_norm(h.xianyu), 3))
    h.stage = stage_of(age, h.accel, h.posts, h.remaining)
    h.score = score_of(h)
    if data_ok:
        gap = ""
    elif conf > 0:
        gap = (f" · ⚠采集塌方(近48h全库仅 {corpus_recent} 篇, 常规 "
               f"{corpus_rate * 2:.0f} 篇) → 降级参考")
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
                  demand_n: float | None = None, db_path=None,
                  corpus: tuple[int, float] | None = None) -> Heat:
    """按「题材」而不是盘链算热度 —— 追上同一个热点但各自换盘链的情况。"""
    key = topic_of(title)
    if not key:
        return Heat()
    idx, _resolve = _topic_index(db_path)
    lst = idx.get(key) or []
    if not lst:
        return Heat()
    _p, all_times = _post_index(db_path)
    return _measure_list(lst, all_times, key=key, xianyu=xianyu, now=now,
                         demand_n=demand_n, kind="topic", corpus=corpus)


def topic_over(text: str, h: Heat | None = None) -> str:
    """题材过气拦截 —— 返回拦截原因, 不该拦返回空串。纯函数, 便于单测。

    三条件同时满足才拦（与本地一致）：
      ① 已在追的号 ≥ TOPIC_OVER_AUTHORS；
      ② 累计篇数 ≥ TOPIC_OVER_POSTS；
      ③ 近 48h 加速比 < TOPIC_OVER_ACCEL。
    采集塌方(conf=0)时不给结论：这时"近 48h 新增少"可能是没采到。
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


def topic_factor(title: str, db_path=None) -> float | None:
    """题材级热度分 —— 只在盘链层作者数已失真时用于替换 heat 因子。

    返回 None 表示照常按盘链算（题材扩散没到多号规模时，盘链口径更准）。
    """
    h = measure_topic(title, db_path=db_path)
    if not h or h.authors < TOPIC_FACTOR_MIN_AUTHORS:
        return None
    return h.score
