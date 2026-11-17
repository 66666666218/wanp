"""趋势观测 —— 验证「分数能不能预测后续热度」。

## 为什么不观测阅读数（先看这里，别重复踩）

想验证"预测流量"，直觉是记录某篇文章，过几天再看它的阅读数涨了多少。
实测走不通，三条路都断了（2026-10-22）：

1. **匿名抓 mp 文章页**：页面里 `appmsgBarData.read_num` 是**空串**，
   阅读数由 `/mp/getappmsgext` 二次请求给，需要微信客户端的 `key` + `appmsg_token`。
2. **带我们公众号后台 cookie 抓**：仍然是空串（后台登录态不等于客户端登录态）。
3. **后台 `appmsgpublish`**（拉任意号已发表列表，列表里带 read_num，这是唯一免费来源）：
   号A、号B 都返回 `ret=200013 freq control`，等 45 秒重试、换号都是同样结果 ——
   属于账号权限/额度层面的限制，不是写法问题。

另外 redian 那边的 `wechat_traffic_samples` 表**全项目没有任何写入点**，
`read_num` 只在入库时写一次（`_enrich.py` 注释已注明），所以拿不到时间序列。
`wechat_articles` 里 433 篇"带我方链且有读数"的文章，`read_num == first_read_num`、
`sample_count == 1` —— 确认只有单次快照。

## 那观测什么

热度在公众号生态里**首先表现为扩散**：同一个资源被越来越多号、用越来越多篇文章反复发。
redian 每轮都在采新文章，所以隔一段时间回来看同一个资源：

    posts     引用该资源的文章总数
    authors   发过该资源的**不同号**数
    xianyu    闲鱼在卖条数（需求侧温度计）

这三个量的**增量**就是真实的时间序列，零成本、无风控、可无限次采样。
它预测的不是"这一篇会不会爆"，而是"**这个资源还在不在热头上**" ——
对铺量模式来说这才是决定发不发的量。

## 一个必须说清的业务事实

带我方盘链的文章，阅读数中位只有 **8**（p75=32，p90=87，p95=179，>1000 只有 1/433 篇）。
所以在这个赛道里"精准预测爆款"是伪命题，可行目标是**识别能稳定跑进 p90 的题材特征**。
`report()` 给出的就是"哪类信号能把稿子推到 p90"。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from config.settings import settings
from core import db
from core.log import log as _log

#: 预测档的切分线（与 decide_pass 对齐：C 档就是"刚过线"）
#: ★ 2026-11-17: decide_pass 62→55。A/B 两档保持 80/70 不动 —— 它们是
#:   "非常看好 / 看好"的绝对判断, 不是相对 pass 线的偏移; 只有 C 档的下界
#:   跟着 pass 线走。
BAND_A = 80.0
BAND_B = 70.0


def band_of(score: float) -> str:
    """分数 → 预测档。A 最看好，C 刚过线。"""
    try:
        s = float(score or 0)
    except (TypeError, ValueError):
        return "C"
    if s >= BAND_A:
        return "A"
    if s >= BAND_B:
        return "B"
    return "C"


# ---------------------------------------------------------------- redian 侧快照

@dataclass
class Snap:
    """某个资源在 redian 里的当前扩散状态。"""
    res_key: str = ""
    posts: int = 0          # 引用该资源的文章数
    authors: int = 0        # 发过它的不同号数
    read_max: int = 0
    read_med: int = 0

    def __bool__(self) -> bool:
        return bool(self.res_key)


def _redian_rows() -> list[tuple]:
    """一次取出全部 (article_id, pan_url, author, read_num)。

    为什么不分资源逐条查：2618 篇文章、1000+ 条盘链，一次拉完在 Python 里算
    resource_key 只要几十毫秒；逐条 LIKE 查反而更慢且无法用索引。
    """
    from sources.redian_source import connect_redian

    sql = ("SELECT p.article_id, p.pan_url, COALESCE(a.author,''), "
           "COALESCE(a.read_num,0) FROM wechat_pan_links p "
           "LEFT JOIN wechat_articles a ON a.id = p.article_id")
    try:
        with connect_redian() as c:
            return list(c.execute(sql))
    except Exception as e:  # noqa: BLE001
        _log(f"趋势采样: 读 redian 失败 {e}")
        return []


def snapshots() -> dict[str, Snap]:
    """res_key → 当前扩散快照。一次扫描算全量。"""
    from sources.redian_source import resource_key

    acc: dict[str, Snap] = {}
    authors: dict[str, set] = {}
    reads: dict[str, list[int]] = {}
    for _aid, pan_url, author, read in _redian_rows():
        k = resource_key(pan_url or "")
        if not k:
            continue
        s = acc.get(k) or Snap(res_key=k)
        s.posts += 1
        acc[k] = s
        if author:
            authors.setdefault(k, set()).add(author)
        try:
            r = int(read or 0)
        except (TypeError, ValueError):
            r = 0
        if r > 0:
            reads.setdefault(k, []).append(r)
    for k, s in acc.items():
        s.authors = len(authors.get(k) or ())
        rs = reads.get(k) or []
        if rs:
            s.read_max = max(rs)
            rs.sort()
            s.read_med = rs[len(rs) // 2]
    return acc


def _xianyu_n(title: str) -> int:
    """闲鱼在卖条数。取不到就 0（不编数）。"""
    try:
        from sources import demand

        return int(demand.demand_score(title or "", days=14).paid_n or 0)
    except Exception:  # noqa: BLE001
        return 0


# ---------------------------------------------------------------- 登记

def register(limit: int = 20, min_score: float = 0.0,
             account_id: int = 0) -> list[int]:
    """把最近的决策结果登记进观测台账。

    只登记 `decisions` 里最新的判断（同一文章取最新一条），按分数降序取前 limit 条。
    重复登记是安全的：按 article_id 唯一，刷新基线而不是新增行。
    """
    snaps = snapshots()
    picked: list[int] = []
    with db.connect() as c:
        rows = list(c.execute(
            """SELECT d.article_id, d.title, d.res_key, d.score, d.account_id
               FROM decisions d
               JOIN (SELECT article_id, MAX(id) mid FROM decisions
                     GROUP BY article_id) t ON t.mid = d.id
               WHERE d.score >= ? AND (? = 0 OR d.account_id = ?)
               ORDER BY d.score DESC LIMIT ?""",
            (float(min_score), int(account_id), int(account_id), int(limit))))
        for r in rows:
            aid = int(r["article_id"])
            rk = r["res_key"] or ""
            sn = snaps.get(rk) or Snap(res_key=rk)
            now = time.time()
            c.execute(
                """INSERT INTO trend_watch
                     (article_id, res_key, title, author, score, band,
                      base_posts, base_authors, base_xianyu, base_read,
                      samples, registered_at, last_sampled_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,0,?,0)
                   ON CONFLICT(article_id) DO UPDATE SET
                     score=excluded.score, band=excluded.band""",
                (aid, rk, r["title"] or "", "", float(r["score"] or 0),
                 band_of(r["score"]), sn.posts, sn.authors,
                 _xianyu_n(r["title"] or ""), sn.read_max, now))
            picked.append(aid)
        c.commit()
    _log(f"趋势: 登记 {len(picked)} 条预测")
    return picked


# ---------------------------------------------------------------- 采样

def sample(only_ids: list[int] | None = None) -> int:
    """对台账里每一条采一次，写一行 trend_samples。返回写了几条。"""
    snaps = snapshots()
    with db.connect() as c:
        if only_ids:
            q = ",".join("?" * len(only_ids))
            rows = list(c.execute(
                f"SELECT * FROM trend_watch WHERE article_id IN ({q})",
                [int(x) for x in only_ids]))
        else:
            rows = list(c.execute("SELECT * FROM trend_watch"))
        n = 0
        for w in rows:
            sn = snaps.get(w["res_key"] or "") or Snap(res_key=w["res_key"] or "")
            prev = c.execute(
                "SELECT * FROM trend_samples WHERE watch_id=? "
                "ORDER BY sampled_at DESC LIMIT 1", (w["id"],)).fetchone()
            now = time.time()
            if prev:
                last_at = float(prev["sampled_at"] or now)
                base = (int(prev["posts"] or 0), int(prev["authors"] or 0),
                        int(prev["xianyu"] or 0))
            else:
                last_at = float(w["registered_at"] or now)
                base = (int(w["base_posts"] or 0), int(w["base_authors"] or 0),
                        int(w["base_xianyu"] or 0))
            hours = max((now - last_at) / 3600.0, 0.0)
            new_posts = sn.posts - base[0]
            new_authors = sn.authors - base[1]
            xy = _xianyu_n(w["title"] or "")
            d_xy = xy - base[2]
            # ★ 不足 1 小时不给速率: 分母趋零会把噪声放大成天文数字(踩过同类坑)
            rate = (new_posts / (hours / 24.0)) if hours >= 1.0 else 0.0
            c.execute(
                """INSERT INTO trend_samples
                     (watch_id, posts, authors, xianyu, read_med, new_posts,
                      new_authors, d_xianyu, hours, rate, sampled_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (w["id"], sn.posts, sn.authors, xy, sn.read_med, new_posts,
                 new_authors, d_xy, round(hours, 2), round(rate, 2), now))
            c.execute(
                """UPDATE trend_watch SET samples=samples+1,
                     last_sampled_at=?, base_posts=?, base_authors=?, base_xianyu=?
                   WHERE id=?""",
                (now, sn.posts, sn.authors, xy, w["id"]))
            n += 1
        c.commit()
    _log(f"趋势: 采样 {n} 条")
    return n


# ---------------------------------------------------------------- 报告

@dataclass
class BandStat:
    band: str = ""
    n: int = 0
    posts_gain: float = 0.0      # 平均新增文章数
    authors_gain: float = 0.0    # 平均新增号数
    rate_per_day: float = 0.0
    xianyu_gain: float = 0.0
    span_hours: float = 0.0

    @property
    def text(self) -> str:
        return (f"{self.band} 档 {self.n:3d} 条 | 新增文章 {self.posts_gain:5.1f} "
                f"| 新增号 {self.authors_gain:4.1f} | 增速 {self.rate_per_day:5.1f}/天 "
                f"| 闲鱼 {self.xianyu_gain:+4.0f}")


def _rank(xs: list[float]) -> list[float]:
    """平均秩（并列取平均），Spearman 要用。"""
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    ranks = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def spearman(xs: list[float], ys: list[float]) -> float:
    """手算 Spearman —— 不引 scipy（多一个重依赖不值当）。"""
    n = len(xs)
    if n < 3:
        return 0.0
    rx, ry = _rank(xs), _rank(ys)
    mx, my = sum(rx) / n, sum(ry) / n
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    dx = sum((a - mx) ** 2 for a in rx) ** 0.5
    dy = sum((b - my) ** 2 for b in ry) ** 0.5
    if not dx or not dy:
        return 0.0
    # ★ 夹到 [-1, 1]: 浮点误差会算出 1.0000000000000002,
    #   下游若按 "ρ<=1" 做断言/展示就直接崩(测试里当场抓到过)。
    return max(-1.0, min(1.0, num / (dx * dy)))


@dataclass
class Report:
    total: int = 0
    sampled: int = 0             # 至少采过 1 次的
    ready: int = 0               # 采过 ≥2 次、间隔 ≥6h（能算增速的）
    bands: list[BandStat] = field(default_factory=list)
    rho: float = 0.0             # 分数 vs 增速 的秩相关
    top_signal: str = ""         # 高增长样本的共同特征
    note: str = ""

    def text(self) -> str:
        out = ["== 趋势观测台账 ==",
               f"登记 {self.total} 条 · 采过 {self.sampled} 条 · 可评估 {self.ready} 条"]
        if self.bands:
            out.append("")
            for b in self.bands:
                out.append("  " + b.text)
        if self.ready >= 3:
            out.append("")
            out.append(f"  分数 vs 增速 秩相关 ρ = {self.rho:+.2f} "
                       f"（>0.3 说明分数方向对，<0 说明打反了）")
        if self.top_signal:
            out.append(f"  高增长样本特征: {self.top_signal}")
        if self.note:
            out.append("")
            out.append("  " + self.note)
        return "\n".join(out)


def report(min_hours: float = 6.0) -> Report:
    """把台账算成结论。样本不够时如实说"还不够"，不硬给相关系数。"""
    rp = Report()
    with db.connect() as c:
        watchers = list(c.execute("SELECT * FROM trend_watch"))
        rp.total = len(watchers)
        rows_all: list[dict] = []
        for w in watchers:
            ss = list(c.execute(
                "SELECT * FROM trend_samples WHERE watch_id=? ORDER BY sampled_at",
                (w["id"],)))
            if not ss:
                continue
            rp.sampled += 1
            first, last = ss[0], ss[-1]
            # 用"首采 → 末采"的总增量，不用平均值累加（平均值会把多次采样重复计入）
            span = (float(last["sampled_at"]) - float(first["sampled_at"])) / 3600.0
            rows_all.append({
                "band": w["band"] or band_of(w["score"]),
                "score": float(w["score"] or 0),
                "posts": int(last["posts"] or 0) - int(first["posts"] or 0),
                "authors": int(last["authors"] or 0) - int(first["authors"] or 0),
                "xianyu": int(last["xianyu"] or 0) - int(first["xianyu"] or 0),
                "rate": float(last["rate"] or 0),
                "span": span,
                "title": w["title"] or "",
            })
            if len(ss) >= 2 and span >= min_hours:
                rp.ready += 1

    for b in ("A", "B", "C"):
        sub = [r for r in rows_all if r["band"] == b]
        if not sub:
            continue
        st = BandStat(band=b, n=len(sub))
        st.posts_gain = sum(r["posts"] for r in sub) / len(sub)
        st.authors_gain = sum(r["authors"] for r in sub) / len(sub)
        st.rate_per_day = sum(r["rate"] for r in sub) / len(sub)
        st.xianyu_gain = sum(r["xianyu"] for r in sub) / len(sub)
        st.span_hours = max((r["span"] for r in sub), default=0.0)
        rp.bands.append(st)

    scored = [r for r in rows_all if r["span"] >= min_hours]
    if len(scored) >= 3:
        rp.rho = spearman([r["score"] for r in scored], [r["rate"] for r in scored])
        hot = sorted(scored, key=lambda r: -r["rate"])[:max(1, len(scored) // 3)]
        rp.top_signal = ("、".join(f"#{i}" for i in range(1, len(hot) + 1))
                         + f" 里 {len(hot)}/{len(scored)} 条增速进前 1/3；"
                         "（样本还少，先当方向看，别当结论）")
    if rp.ready < 3:
        rp.note = (f"⚠ 可评估样本只有 {rp.ready} 条（要求 ≥2 次采样且间隔 ≥{min_hours:g} 小时）。\n"
                   "   现在下结论为时过早 —— 建议每 6 小时跑一次 `python main.py trend sample`，\n"
                   "   攒够 1 天再看 report。")
    elif rp.ready < 10:
        rp.note = (f"⚠ 样本 {rp.ready} 条，方向可看但不稳；建议攒到 20 条以上再据此调权重。")
    return rp


def ingest_own_read(article_id: int, read_num: int) -> bool:
    """把**我们自己**发出去那篇的阅读数回填进来（真正闭环的那一格）。

    目前没有自动来源：我们只建草稿不群发，没有发布就没有阅读数。
    等用户手工发布后，可以从 mp 后台「内容分析」读到，届时用这个函数回填。
    """
    with db.connect() as c:
        cur = c.execute("UPDATE trend_watch SET ours_read=? WHERE article_id=?",
                        (int(read_num), int(article_id)))
        c.commit()
        return cur.rowcount > 0


def listing(limit: int = 20) -> list[dict]:
    with db.connect() as c:
        rows = c.execute(
            """SELECT w.*, (SELECT COUNT(*) FROM trend_samples s
                            WHERE s.watch_id=w.id) sn
               FROM trend_watch w ORDER BY w.score DESC LIMIT ?""",
            (int(limit),)).fetchall()
        return [dict(r) for r in rows]
