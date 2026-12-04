# -*- coding: utf-8 -*-
"""★★ 决策 Agent —— 自己决定"发什么、哪个号、发到哪、几点发"。

## 分工(6.12.1)
- **统计模型**做打分与选择:稳定、可解释、零成本、可回放
- **LLM** 只做每日定性归因:解释"为什么",产出**不自动执行**

## 为什么用 Thompson Sampling 而不是 ε-greedy
ε-greedy 的探索是**盲目的**(随机挑一个),TS 的探索是**按不确定性加权的** ——
数据少的臂采样方差大,自然被优先探索。在"新目标位要不要试"这件事上
TS 收敛快得多,而实现只要三行:采样 → 取最大 → 更新。

## ★ 安全约束压倒决策
TS 选出的结果**必须过 Publisher 的发帖门禁**。Agent 决定"想发什么",
门禁决定"能不能发"。第 7 节的风控参数在任何自主度级别下都**不允许 Agent 修改**。
"""
from __future__ import annotations

import json
import random
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

#: ★ `PublishTask` 是第六轮冒烟补进来的:digest() 里查"近 7 天失败原因"用了它
#:   却没导入 —— 每日归因作业(每天 9:00)从写好那天起**每次必崩**,
#:   而它只在 9:00 跑、崩了又只留一条 APScheduler 日志,所以一直没人发现。
#:   (正是新接的 job_fail 告警把它炸出来的 —— 告警不是装饰。)
from app.db.models import (Account, ArmStat, Decision, Material, PanLink,
                           PostMetric, PublishedPost, PublishTask, SourcePost,
                           Target)
from app.infra.domains import infer_domain, school_conflict, target_ok
from app.services.pan_status import USABLE_STATUSES
from app.services.similarity import semantic_collision, topic_collision
from config.settings import Settings, get_settings
from vendor._compat import get_logger

logger = get_logger(__name__)


def has_publish_right(acc) -> bool:
    """★ 发布权限档为 `none` 的号**不进计划**(2026-11-19)。

    未实名的号在平台上本来就发不出去。放它进计划只会:占掉一个排期名额 →
    Publisher 门禁拦下 → 任务反复失败 → 人以为系统坏了。
    拦在计划层,名额才能让给真能发的号 —— 拦得越早,浪费越少。
    """
    from app.services import transport as tp

    return tp.publish_right_of(acc) != tp.NONE


def usable_accounts(db: Session, st: Settings | None = None) -> list:
    """当前**真能接活**的号。看板与排期共用这一个判据(2026-11-19)。

    ★ 为什么必须抽成一个函数:看板要显示"每个平台有几个能用的号",
      好让人一眼看出**单点**。如果看板自己再写一遍
      `enabled and can_post and warm_level>=gate`,迟早和 `plan()` 分叉 ——
      那时就会出现"看板显示 2 个可用、实际一条也排不出"的情况,
      而这种不一致最难查,因为两边看起来都对。
    """
    st = st or get_settings()
    # ★ 新号防封闸也纳入"能不能接活"的口径(2026-11-19):在静默期/首帖观察期
    #   的号**排不出任务**,如果看板仍算它"可用",就会显示"可发 1 个"却一条
    #   也排不出来 —— 那正是上一轮刚治好的"两套判据"。延迟 import 断开环形。
    from app.services.publisher import new_account_gate

    rows = db.scalars(select(Account).where(Account.enabled.is_(True))).all()
    out = []
    for a in rows:
        if not (a.can_post and a.warm_level >= st.warm_post_gate
                and has_publish_right(a)):
            continue
        if not new_account_gate(db, a, st)[0]:
            continue
        out.append(a)
    return out


# ============================ 自主度分级(6.12.1) ============================

#: ★ `agent_autonomy` 定义了却从未被读取过 —— 这是"设计图上有、代码里没有"的典型。
#   分级的意义不是"给 Agent 放权",而是**划清哪一步必须留给人**。
AUTONOMY: dict[str, dict] = {
    # level: 能否自己选料/位/时, 能否自己定账号,    说明
    "L0": {"auto_pick": False, "auto_account": False, "name": "手动",
           "desc": "Agent 只出建议(入库 Decision.suggestion),不排任务"},
    "L1": {"auto_pick": True, "auto_account": False, "name": "半自动",
           "desc": "自动选料/位/时,**账号需人确认**(默认)"},
    "L2": {"auto_pick": True, "auto_account": True, "name": "自动",
           "desc": "全自动 —— 但照样过 Publisher 门禁"},
    "L3": {"auto_pick": True, "auto_account": True, "name": "激进",
           "desc": "全自动 + 提高密度(仅动非风控项,风控参数仍不可碰)"},
}
#: 默认档。起步用 L1:让系统把料选好,人只点"用哪个号"
DEFAULT_AUTONOMY = "L1"


def autonomy_level(v: str | None) -> str:
    """把配置值归一成合法档位。非法值 → 回落默认档**并告警**。"""
    v = (v or "").strip().upper()
    if v in AUTONOMY:
        return v
    if v:
        logger.warning("agent_autonomy=%r 不是合法档位(%s),已回落 %s",
                       v, "/".join(AUTONOMY), DEFAULT_AUTONOMY)
    return DEFAULT_AUTONOMY


# ============================ 评分 ============================

@dataclass
class Score:
    material: float = 0.0
    target: float = 0.0
    match: float = 0.0
    slot: float = 0.0

    @property
    def total(self) -> float:
        """加权总分 0-100。素材与匹配是主项,时段是微调。"""
        return round(self.material * 0.40 + self.match * 0.30
                     + self.target * 0.22 + self.slot * 0.08, 2)


def score_material(db: Session, m: Material) -> float:
    """素材分 0-100。见 6.12.3 的权重表。"""
    heat = _source_heat(db, m)
    fit = 100.0 if (m.domain or "") else 40.0        # 有领域标签才算契合
    fresh = _freshness(m)
    hist = _domain_survival(db, m.domain)
    dup = max(0.0, 100.0 - 10.0 * int(m.used_count or 0))
    return round(heat * 0.25 + fit * 0.30 + fresh * 0.15 + hist * 0.20 + dup * 0.10, 2)


def score_target(db: Session, t: Target) -> float:
    """目标位分 0-100。★ `banned` 直接 0 —— 本土作战自动判定。

    ⚠️ `engagement` / `competition` 的写入点 **2026-10-18 已接**(采集轮末
    `harvester._refresh_target_stats` 从 SourcePost 聚合,口径见其 docstring),
    默认值 `-1` 表示"从未采集"只对**老库未刷新过的目标位**成立,仍落**中性 50**。
    以前用 `or 0` 把"无数据"读成两个相反的极端:互动 0 = 最差(0 分)、
    竞争 0 = 最好(100 分),每个目标位白送 `0.25×0 + 0.20×100 = 20` 分,
    而且真值 0 与"没采集"混成一类。
    与 `survival_rate < 0 → 0.5` 同纪律:**没数据给中性分,别让冷启动判死
    或白送**;真值 0 仍按 0 算(0 是测出来的最差,不是没测)。
    """
    if t.banned:
        return 0.0
    surv = (t.survival_rate if t.survival_rate >= 0 else 0.5) * 100
    engage = (50.0 if (t.engagement is None or t.engagement < 0)
              else min(float(t.engagement) * 10, 100))
    comp = (50.0 if (t.competition is None or t.competition < 0)
            else max(0.0, 100.0 - float(t.competition) * 10))
    cluster = 30.0 if _death_cluster(db, t) else 100.0
    return round((surv * 0.40 + engage * 0.25 + comp * 0.20) * (cluster / 100.0), 2)


def score_match(db: Session, acc: Account, m: Material,
                st: Settings | None = None) -> float:
    """账号-素材匹配分 0-100。"""
    st = st or get_settings()
    p = acc.profile
    consistency = float(p.consistency_score) if p else 0.0
    same_domain = 1.0 if (p and p.domain == m.domain) else 0.0
    warm = min(float(acc.warm_level), 100.0)
    recent = _recent_survival(db, acc)
    base = consistency * 100 * 0.5 + warm * 0.3 + recent * 100 * 0.2
    return round(base * (1.0 if same_domain else 0.3), 2)


def score_slot(db: Session, slot: int) -> float:
    """时段分 0-100:该时段历史存活率。数据不够给中性分(别让冷启动直接判死)。"""
    total, alive = _alive_ratio(
        db, func.strftime("%H", PublishedPost.published_at) == f"{slot:02d}")
    if total < 3:
        return 50.0
    return round(alive / total * 100, 2)


def arm_key(domain: str, target_id: int | None, slot: int) -> str:
    return f"{domain}|{target_id}|{slot}"


def targets_by_platform(tgts) -> dict[str, list[Target]]:
    """目标位按平台分组。**这是"目标位不许跨平台派活"的唯一判据**。

    ★ 2026-10-18 真号多平台才发现:`Target` 有 `platform` 字段,但 `plan()`
    以前是"全表目标位 × 全表账号"直接配对 —— 贴吧采到的"考研吧"会被派给
    **知乎账号**。单平台跑时完全看不出来(库里只有一种平台的目标位),
    矩阵里出现第二种平台就立刻错配。

    ★ 提出来当独立函数(而不是在 plan() 里内联 dict)是因为:判据必须能被
    **单独测到** —— 内联的话测试只能自己再抄一遍同样的 dict,那是在测测试
    自己(第 15 条教训)。
    """
    out: dict[str, list[Target]] = {}
    for t in tgts or []:
        out.setdefault(getattr(t, "platform", "") or "", []).append(t)
    return out


def _persona_now() -> str:
    """当前时段应使用的人格(全量池,`persona_for` 按昼夜选档)。"""
    from app.services.rewriter import persona_for

    return persona_for("随性,正常路人,萌新,热心网友,技术老炮,资源帝")


def resolve_min_stock(st: Settings | None, min_stock: int | None) -> int:
    """补料水位线:显式值优先,否则与告警线 `supply_warn_days` 同源。

    抽成纯函数便于单测钉住"三处同一把尺子"——这是最容易在改动中被写死
    回 3 条、又不会报错的地方。
    """
    if min_stock is not None:
        return int(min_stock)
    st = st or get_settings()
    return max(1, int(getattr(st, "supply_warn_days", 5) or 5))


def ensure_persona_materials(db: Session, st: Settings | None = None,
                             per_need: int = 1,
                             min_stock: int | None = None) -> int:
    """画像对齐补料(2026-11-04 全链路实测发现的**死锁**,治本在此)。

    ★ 2026-11-27 水位线对齐：`min_stock` 默认不再硬编码 3,而是读
      `settings.supply_warn_days`(默认 5)。原先补料线 3 条 ≈ 2 天,而告警线
      是 5 天 —— "看板说偏紧、补料器还在睡"和"刚触发补料就见底"两头打架。
      supply.py(告警)与本函数(补料)必须用同一把尺子,水位线才不会自己骗自己。
      显式传 `min_stock` 仍可覆盖(测试/特殊场景)。


    ## 断层在哪
    采集端按热度抓,素材 domain 由源帖内容推断(近期全是影视/设计);
    账号画像却是固定的(考研资料)。`plan()` 的画像闸把"素材域 ≠ 画像域"
    的配对**全灭** → 实测:4 条 pending 全是死料、计划恒空、"执行发帖"
    每 10 分钟空转 —— 采集越多,死料堆得越多。链路在"素材生产"和
    "账号画像"之间断了,而这个断层每轮都在自我加深。

    ## 怎么补
    计划前盘点"可发账号的画像域"还有没有 pending 素材可用;缺哪个域,
    就从**带链源帖**里挑推断域命中的,按画像域**定向生成**。原料池实测
    充足(带链源帖里考研域 399 条)。决策本身仍由 plan() 的打分 + TS
    完成 —— 这里只负责让"账号想发的领域"在素材池里有货,不替它挑发什么。

    返回本次补生成的素材数(0 = 库存充足 / 没有可发账号 / 没有原料)。
    """
    from app.services.rewriter import make_material

    st = st or get_settings()
    min_stock = resolve_min_stock(st, min_stock)
    accts = [a for a in db.scalars(
        select(Account).where(Account.enabled.is_(True))).all()
        if a.can_post and a.warm_level >= st.warm_post_gate
        and has_publish_right(a)]
    if not accts:
        return 0
    # 需要补的域 = 可发账号画像域 - 已有 pending 素材覆盖的域
    # ★ 覆盖只数**发得出去**的素材(2026-11-05):链卡死的素材(像 #11,
    #   源链 pending、盘满转不动)不在"库存"之列 —— 否则明明可发库存为 0,
    #   这里却以为"域已覆盖",补料器一根指头都不动,发布侧持续空转。
    from app.services.pan_status import is_usable

    need: dict[tuple[str, str], Account] = {}   # (domain, platform) → 样例账号
    for a in accts:
        d = a.profile.domain if a.profile else None
        if d:
            need.setdefault((d, a.platform), a)
    if not need:
        return 0

    # ★ 2026-11-18：判据从「这个域**有没有**货」改成「这个域**够不够发**」。
    #   上一版只判有没有：域里剩 1 条 pending 就算"已覆盖"，一根指头都不补。
    #   而计划层每轮会把这 1 条排进任务，库存随即见底 —— 实测 11-18 晚
    #   pending 共 4 条（tieba 2 / zhihu 2 / weibo 0），其中 1 条盘链 failed、
    #   1 条域不匹配、剩下 2 条已排进明天任务 ⇒ **真正可发库存 0**，
    #   补料器却认为"域已覆盖"、什么都不做。断粮不是"一条都没有"那天才开始，
    #   是库存掉到日耗以下就开始了。所以按水位线 `min_stock` 补。
    #   库存口径与计划层逐字对齐：**可用链（或纯文案）** + 平台归属不冲突。
    stock: dict[tuple[str, str], int] = {}
    for m in db.scalars(
            select(Material).where(Material.state == "pending")).all():
        if not (m.pan_link_id is None or is_usable(
                db.get(PanLink, m.pan_link_id))):
            continue
        hint = (m.platform_hint or "").strip()
        for plat in ("tieba", "zhihu", "weibo"):
            if not hint or hint == plat:
                stock[(m.domain, plat)] = stock.get((m.domain, plat), 0) + 1
    deficit = {k: min_stock - stock.get(k, 0)
               for k in need if stock.get(k, 0) < min_stock}
    if not deficit:
        return 0

    #: ★ 已被素材用过的源帖（pending/used 都算）—— 同源只派生一条，
    #:   理由见下面 `cand` 处的注释（同源多条 = 换衣服，查重先命中）。
    used_src = {int(x) for (x,) in db.execute(
        select(Material.source_post_id).where(
            Material.source_post_id.is_not(None),
            Material.state.in_(["pending", "used"]))).all()}
    # 原料:带链源帖,推断域命中缺口才用(不许硬造)
    # ★ 只认**可用链**(2026-11-05):done/reused 才有我们自己的地址(our_url),
    #   pending/failed 的链转存还没成 —— 拿它们造料,发布门禁必然拦下
    #   ("盘链未转存成功"),素材白造、任务白排、熔断连坐(素材#11 实证)。
    #   满盘时尤其致命:百度 2.5GiB 的存量永远转不动新链,补料器却一直
    #   挑百度源帖造料 ⇒ 发布侧永远空转。从 usable 池里挑,链路立刻通。
    from app.services.pan_status import is_usable

    from app.infra.domains import infer_domain

    rows = db.execute(
        select(SourcePost, PanLink)
        .join(PanLink, PanLink.source_post_id == SourcePost.id)
        # ★ 2026-11-18 关键修正：**先按链状态过滤，再 limit**。
        #   原来只 `limit(600)` 再在 Python 里 `is_usable` 过滤 —— 而“最新
        #   600 条带链源帖”绝大多数是刚采来、还没转存的（链 pending），
        #   实测可用链只有 24 条、考研域只剩 3 条且都已用过 ⇒ 补料器报
        #   "没有原料" 而库里明明有 406 条可用链。**在错的池子里捞，
        #   捞不到不等于没有。** 过滤放 SQL 里，600 才是"可用原料"的上限。
        .where(PanLink.status.in_(tuple(USABLE_STATUSES)),
               PanLink.our_url.is_not(None), PanLink.our_url != "")
        .order_by(SourcePost.collected_at.desc())
        .limit(600)).all()
    made = 0
    for dom, platform in sorted(deficit):
        cand = [(sp, pl) for sp, pl in rows
                if is_usable(pl)
                and infer_domain(f"{sp.title or ''} {sp.snippet or ''}") == dom]
        # ★ 2026-11-18 同源去重：一条源帖只许派生**一条**在用素材。
        #   实测缺口补料时 `cand` 顺序固定（按采集时间倒序），每次都挑到
        #   同一条源帖 —— 几轮下来 #32/#34/#37/#38/#39/#40 全是源帖#4768
        #   的改写，同号/跨号发出去就是"同一篇换了几件衣服"，查重最先命中
        #   这种。库存判断看的是**素材条数**，但平台看的是**内容相似度**，
        #   两者必须一起管。
        cand = [(sp, pl) for sp, pl in cand if sp.id not in used_src]
        if not cand:
            logger.warning("补料:画像域 %r(%s)在带链源帖里没有原料,跳过",
                           dom, platform)
            continue
        #: 平台归属：微博没有可用盘链（实测带链源帖 weibo=0），只能用百家号
        #: 那类**别的平台**的源帖改写 —— 反正微博素材本来就是纯文案（无链），
        #: 内容不依赖源帖所在平台。其余平台优先拿本平台的源帖。
        cand.sort(key=lambda pair: 0 if pair[0].platform == platform else 1)
        for sp, pl in cand[:max(per_need, deficit[(dom, platform)])]:
            mats = make_material(db, source_post=sp, pan_link=pl,
                                 domain=dom,
                                 #: ★ 人格按时段轮换(2026-11-05 接线):
                                 #   `persona_for` 写好了却**零调用点**,
                                 #   这里一直硬编码"热心网友" —— 同号长期
                                 #   同一风格是行为指纹(TiebaMecha 教训:
                                 #   "避免同一账号长期使用同一 AI 风格")。
                                 #   传全量人格池,由它按昼夜选档。
                                 persona=_persona_now(),
                                 platform=platform, n_variants=1, st=st)
            made += len(mats)
            if mats:
                # ★ 立刻记进 used_src：这一轮里后面还有别的平台要补，
                #   不就地占用的话同一条源帖会被三个平台各改写一遍
                #   （实测 tieba/weibo/zhihu 全落在同一篇上）。
                used_src.add(sp.id)
                logger.info("补料:画像域 %r × %s ← 源帖#%s 生成素材#%s",
                            dom, platform, sp.id, mats[0].id)
    return made


# ============================ Thompson Sampling ============================

class Bandit:
    """多臂老虎机。臂 = 领域 × 目标位 × 时段,每臂一个 Beta(α, β)。"""

    def __init__(self, db: Session, st: Settings | None = None) -> None:
        self.db = db
        self.st = st or get_settings()
        #: ★ 一次 `plan()` 里的臂缓存。plan 是 `素材 × 账号 × 目标位` 的三重循环,
        #   同一个 `arm_key` 会被反复 sample,不缓存就是 N×M×T 次同样的 SELECT。
        #   数据量上来以后这会是最狠的一处慢。(`update` 会失效对应 key。)
        self._cache: dict[str, ArmStat] = {}

    def _get(self, key: str) -> ArmStat:
        hit = self._cache.get(key)
        if hit is not None:
            return hit
        row = self.db.scalars(select(ArmStat).where(ArmStat.arm_key == key)).first()
        if row is None:
            row = ArmStat(arm_key=key,
                          alpha=self.st.bandit_prior_alpha,
                          beta=self.st.bandit_prior_beta)
            self.db.add(row)
            self.db.flush()
        self._cache[key] = row
        return row

    def sample(self, key: str) -> float:
        """采样 `θ ~ Beta(α, β)`。**这就是全部的选择逻辑**。"""
        a = self._get(key)
        return random.betavariate(max(a.alpha, 1e-6), max(a.beta, 1e-6))

    def update(self, key: str, success: bool) -> None:
        """结果回流。★ 成功 α+1,失败 β+1 —— 就这么简单。"""
        a = self._get(key)
        if success:
            a.alpha = float(a.alpha) + 1.0
        else:
            a.beta = float(a.beta) + 1.0
        self._cache.pop(key, None)      # ★ 缓存必须失效,否则读到的还是旧值
        self.db.commit()

    def stats(self) -> list[dict]:
        out = []
        for a in self.db.scalars(select(ArmStat)).all():
            n = a.alpha + a.beta
            out.append({"arm": a.arm_key, "alpha": round(a.alpha, 2),
                        "beta": round(a.beta, 2),
                        "mean": round(a.alpha / n, 3) if n else 0.0, "n": round(n, 1)})
        out.sort(key=lambda x: -x["mean"])
        return out


# ============================ 规划 ============================

@dataclass
class Plan:
    material_id: int
    account_id: int
    target_id: int | None
    slot: int
    score: float
    theta: float
    heuristic: bool = False
    note: str = ""
    #: ★ 需要人确认(L1 及以下)。调度器看到 True 就**不排任务**
    needs_confirm: bool = False


class Strategist:
    """决策 Agent 的门面:Scorer → Bandit → Planner。"""

    def __init__(self, db: Session, st: Settings | None = None) -> None:
        self.db = db
        self.st = st or get_settings()
        self.bandit = Bandit(db, st)

    @property
    def autonomy(self) -> str:
        return autonomy_level(self.st.agent_autonomy)

    def cold_start(self) -> bool:
        """前 `bandit_coldstart_days` 天走启发式,不靠 TS。"""
        first = self.db.scalars(
            select(PublishedPost.published_at).order_by(PublishedPost.published_at)
        ).first()
        if first is None:
            return True
        return datetime.now() - first < timedelta(days=self.st.bandit_coldstart_days)

    def plan(self, n: int = 1, now: datetime | None = None,
             autonomy: str | None = None) -> list[Plan]:
        """★ 输出今日发帖计划。返回的 Plan **还没过门禁** —— 门禁在 Publisher。

        ## 自主度(`agent_autonomy`,6.12.1)
        - **L0**:只把 top-n 作为**建议**写进 `Decision.suggestion`,返回空列表。
          连"选料"都不自己做,纯粹给人参考。
        - **L1**(默认):照常选料/位/时,但每个 Plan 打 `needs_confirm=True`。
          调度器看到这个标记**不排任务**,等人确认账号。
        - **L2 / L3**:全自动,`needs_confirm=False`。

        ★ 无论哪一档,**第 7 节风控参数都不可突破** —— 自主度只决定"谁按按钮",
          不决定"按钮的力度"。这是 `FROZEN_RISK_FIELDS` 的用途。
        """
        now = now or datetime.now()
        slot = now.hour
        level = autonomy_level(autonomy or self.st.agent_autonomy)
        cfg = AUTONOMY[level]
        if not cfg["auto_pick"]:
            self._suggest_only(n, slot)
            return []

        mats_all = self.db.scalars(
            select(Material).where(Material.state == "pending")).all()
        # ★ 链不可用的素材别进计划(2026-11-05):发布门禁 100% 会拦
        #   ("盘链未转存成功"),排了也是白排,还会烧重试直到熔断 cancel
        #   (素材#11 连拦 5 次实证)。盘型没有链引用的素材(纯文案)合法放行。
        #   提前过滤,把名额让给**立刻能发**的素材 —— 全链路才算通。
        from app.services.pan_status import is_usable
        # ★ 悬空 CTA 闸(2026-12-01):正文写了"需要的自取"却没链可给的稿子,
        #   发布门禁会拦 —— 那就别排进计划白占名额、烧一轮重试。
        #   纯信息帖(正文无承诺话术)照常放行,与 publisher 同一把尺子。
        from app.services.link_fallback import promised_link_missing
        mats = [m for m in mats_all
                if (m.pan_link_id is None
                    or is_usable(self.db.get(PanLink, m.pan_link_id)))
                and not promised_link_missing(self.db, m, self.st)[0]]
        # ★ 主题级去重(2026-11-27):近 N 小时发过的题,本轮不再排。
        #   放在计划层而不是只靠发布门禁 —— 门禁拦下后任务会挂起重试 6h、
        #   白占名额还烧探针;这里直接把名额让给没撞题的素材。
        #   跨平台比对:同一个题在微博和知乎各发一遍,读者群不同但矩阵
        #   画像上仍是"只会炒一个冷饭",轮换周期该以天计。
        topic_since = now - timedelta(hours=self.st.topic_window_hours)
        recent_titles = [r[0] for r in self.db.execute(
            select(Material.title)
            .join(PublishTask, PublishTask.material_id == Material.id)
            .join(PublishedPost, PublishedPost.task_id == PublishTask.id)
            .where(PublishedPost.published_at >= topic_since).limit(100)).all()
            if r[0]]
        if recent_titles:
            from app.services.embedding import backend_name

            use_semantic = backend_name() != "local:tfidf"
            before = len(mats)
            mats = [m for m in mats
                    if not topic_collision(m.title or "", recent_titles)
                    and not (use_semantic and semantic_collision(
                        m.title or "", recent_titles))]
            if before != len(mats):
                logger.info("主题去重(%s):本轮跳过 %s 条撞题素材",
                            "主题+语义" if use_semantic else "主题",
                            before - len(mats))
        accts = usable_accounts(self.db, self.st)
        tgts = self.db.scalars(
            select(Target).where(Target.banned.is_(False))).all()

        if not mats or not accts:
            return []

        # ★ 目标位**必须按平台过滤**(2026-10-18 真号多平台才发现):
        #   `Target` 带 `platform`,而这里以前是"全表目标位 × 全表账号"直接配对
        #   —— 贴吧采到的"考研吧"会被派给**知乎账号**去发。单平台跑时看不出来
        #   (库里只有一种平台的目标位),一旦矩阵里有第二种平台就立刻错配。
        #   ★ 知乎采不出 forum 型目标位(回答/文章都不挂吧),所以 `None`
        #   (发到哪里由发布通道自己定,如知乎发专栏)是**合法**取值,不是兜底。
        by_platform = targets_by_platform(tgts)

        # ★ 目标位「已用尽」排除(2026-11-18 实测工单)。
        #   知乎同一个问题,一条号只能答一次 —— 再答平台直接回
        #   103003「已回答过该问题」。以前计划层完全不看这块,而目标位分
        #   是按**存活率**算的:发过的位子有真数据 → 分最高 → 天天被重新
        #   选中。于是 11-14/11-16/11-17/11-18 连续四天,每天排一条任务打
        #   在 802/836/862 这三个已回答过的问题上,知乎号四天零产出,还把
        #   当天的额度(平台日限 1)烧在注定失败的任务上。
        #   判据与平台规则逐字对齐:**只看知乎**。贴吧目标位是"吧"、重复发
        #   是本分;微博无目标位。死帖也算用过 —— 删掉的回答同样占着位子。
        from app.services.publisher import platform_daily_cap

        used_pair: set[tuple[int, int]] = set()
        for aid, tid in self.db.execute(
                select(PublishedPost.account_id, PublishedPost.target_id)
                .where(PublishedPost.platform == "zhihu",
                       PublishedPost.target_id.is_not(None))).all():
            used_pair.add((aid, tid))
        # 在途任务占的位子也算 —— 不然两轮计划会各排一条打同一个问题
        inflight_by_acc: dict[int, int] = {}
        for aid, tid in self.db.execute(
                select(PublishTask.account_id, PublishTask.target_id)
                .where(PublishTask.status.in_(["pending", "running"]))).all():
            if tid is not None:
                used_pair.add((aid, tid))
            inflight_by_acc[aid] = inflight_by_acc.get(aid, 0) + 1

        # ★ 干货配比硬闸(2026-11-06 同行配方一):干货占比低于目标的
        #   平台,其账号本轮只许消费纯干货素材(无链无源)。100% 带链
        #   合集帖 = 三平台判"营销号"的共同证据,配比是风控约束,
        #   所以和 FROZEN 风控参数同级 —— 不受自主度影响
        from app.services.drygoods import is_drygoods, under_ratio_platforms
        dry_platforms = under_ratio_platforms(self.db, self.st)

        cold = self.cold_start()
        scored: list[tuple[float, Plan]] = []
        #: 素材 id → 校名冲突说明。用来在计划跑完后提示"这条素材没有对应
        #: 目标位" —— 否则它只是**永远不出现在计划里**,人只会看到"素材堆着
        #: 不发",查半天才知道是被校名闸挡了(第 5 条:无声的拦截最贵)。
        school_blocked: dict[int, str] = {}
        # ★ 三重循环里消除重复计分:时段分对整个 plan 是常量;素材分 / 匹配分 /
        #   目标位分原本每个组合都被重算(score_material 每个素材被算
        #   accts×tgts 遍)。各算一次,缓存复用。
        slot_score = score_slot(self.db, slot)
        mat_score: dict[int, float] = {}
        match_score: dict[tuple[int, int], float] = {}
        tgt_score: dict[int | None, float] = {
            (t.id if t else None): (score_target(self.db, t) if t else 50.0)
            for t in (tgts or [None])}
        tgt_score.setdefault(None, 50.0)
        for m in mats:
            ms = mat_score.get(m.id)
            if ms is None:
                ms = score_material(self.db, m)
                mat_score[m.id] = ms
            for a in accts:
                p = a.profile
                # ★ 在途名额闸(2026-11-18):日上限是"能发几条"的硬顶,
                #   已排进队里但还没跑的任务同样占名额。知乎平台日限 1,
                #   计划层每轮排一条、跨天叠起来就是 2 条 —— 第二条到门口
                #   被门禁判「近24h已达上限」→ cancelled,纯白占。
                if inflight_by_acc.get(a.id, 0) >= platform_daily_cap(a, self.st):
                    continue
                # ★ 平台归属闸(2026-11-06 策略层补洞):素材正文是按平台
                #   文体/CTA 生成的,知乎 800-1500 字回答体发微博 = 秒暴露。
                #   有归属标记的素材只发给对应平台;空串 = 通用(老数据)。
                if m.platform_hint and m.platform_hint != a.platform:
                    continue
                # ★ 赛道化画像闸(2026-11-06 收紧):固定赛道的号只发本赛道
                #   素材。旧行为是"素材域为空就放行" —— 赛道化的全部意义
                #   就是行为画像垂直,无主素材混进来等于白固定。
                #   素材域为空时先按标题/正文现推断:推出来就地**修补**
                #   素材的 domain 标签(死料复活,不用等重新采集);
                #   推不出来才跳过。推出来但与赛道不符 → 照旧跳过。
                if p and p.domain:
                    mdom = m.domain or infer_domain(
                        f"{m.title or ''} {m.body or ''}")
                    if not mdom:
                        continue                  # 无主素材不进固定赛道号
                    if not m.domain:
                        m.domain = mdom           # 就地修补,死料复活
                        self.db.add(m)
                    if mdom != p.domain:
                        continue                  # 画像不匹配,直接跳过
                # ★ 干货配比硬闸:该平台配比未达标时,非干货素材不进候选
                if a.platform in dry_platforms and not is_drygoods(m):
                    continue
                mk = (m.id, a.id)
                mch = match_score.get(mk)
                if mch is None:
                    mch = score_match(self.db, a, m, self.st)
                    match_score[mk] = mch
                # 该平台没采到目标位 → 只有 None(发布通道自己决定发到哪)
                # ★ 回答路径开关(2026-11-08):验证墙只挂问题页时,#38 探针
                #   实证文章路径干净 —— 开关打开就把知乎问题位从候选里摘掉,
                #   计划只走专栏文章路径(None 目标位)。防止 21:03 出计划
                #   生成注定撞墙的回答任务、又把状态机拖回 need_verify。
                chan = list(by_platform.get(a.platform) or [None])
                if a.platform == "zhihu" and self.st.zhihu_answer_path_off:
                    chan = [t for t in chan if t is None or t.kind != "question"]
                for t in (chan or [None]):
                    # ★ 这个位子对这条号已经用尽(知乎同日问题只能答一次)
                    if t is not None and (a.id, t.id) in used_pair:
                        continue
                    # ★ 领域闸(2026-11-04 #14 考研资料→异环内鬼吧被封的
                    #   治本修复):素材领域与目标位领域过 `DOMAIN_COMPAT`,
                    #   不兼容的目标位直接不进候选。以前只按平台过滤,领域
                    #   错配全靠运气;目标位无领域标 = 通配(历史行为保留)。
                    dom = (t.domain or "") if t is not None else ""
                    if not target_ok(m.domain, dom):
                        continue
                    # ★ 校名闸(2026-11-20 实测工单):领域对了不代表"哪个学校
                    #   都行"。素材 #32「南航考研专业课真题」被派进长安大学吧
                    #   (task#68) —— 领域闸判它兼容(考研资料 → 大学吧),但
                    #   读者看到的是在 A 校吧里卖 B 校真题,比领域错配更像广告。
                    #   只对**学校类吧名**生效;通用吧(考研/资源/影视)照旧放行。
                    if t is not None and (t.platform or "") == "tieba":
                        clash = school_conflict(
                            m.body or "", t.key or "", m.title or "")
                        if clash:
                            school_blocked.setdefault(m.id, clash)
                            continue
                    ts = tgt_score[t.id if t else None]
                    # 明确同领域标的目标位加分:标签一致比通配可信
                    if m.domain and dom == m.domain:
                        ts = min(ts + 10.0, 100.0)
                    s = Score(material=ms, match=mch,
                              target=ts,
                              slot=slot_score)
                    key = arm_key(m.domain, t.id if t else None, slot)
                    theta = self.bandit.sample(key)
                    # ★ TS 的采样值**乘进**总分:不确定性高的臂有机会被选中
                    final = s.total * (0.7 + 0.3 * theta) if not cold else s.total
                    scored.append((final, Plan(
                        material_id=m.id, account_id=a.id,
                        target_id=t.id if t else None, slot=slot,
                        score=round(s.total, 2), theta=round(theta, 3),
                        heuristic=cold)))

        scored.sort(key=lambda x: -x[0])
        # ★ 2026-11-18 顺序修正：**先剔在途，再去重**。
        #   `_dedupe` 是"一个号一天只用一次"——它每个号只留**最高分**那条。
        #   原来先 dedupe 后剔在途：某号最高分素材恰好已经排进任务，剔掉后
        #   这个号当天就一条计划都没有（名额已被那条被剔的占掉）。
        #   实测：tieba #4 有 4 条可用素材、235 个可用目标位、日限 5，
        #   却一条计划都出不来，就是因为在途的 #29 抢走了它唯一的名额。
        inflight = {(m, a) for m, a in self.db.execute(
            select(PublishTask.material_id, PublishTask.account_id).where(
                PublishTask.status.in_(["pending", "running"]))).all()}
        fresh = [p for _, p in scored
                 if (p.material_id, p.account_id) not in inflight]
        picked = self._dedupe(fresh, n)
        # ★ 被校名闸挡掉、且最终一条计划都没有的素材要吭声(2026-11-20):
        #   否则它们只是"永远不出现",人看到的是"素材堆着不发",查不出原因。
        #   只在"确实有素材被挡"时打一行,不刷屏。
        picked_ids = {p.material_id for p in picked}
        orphans = {mid: why for mid, why in school_blocked.items()
                   if mid not in picked_ids}
        if orphans:
            sample = list(orphans.items())[:3]
            logger.info("校名闸挡下 %d 条素材(无对应学校目标位):%s",
                        len(orphans),
                        "; ".join(f"#{mid} {why}" for mid, why in sample))
        # ★ L1 及以下:账号选择留给人。调度器见到 True 就不排任务
        for pl in picked:
            pl.needs_confirm = not cfg["auto_account"]
        for pl in picked:
            self.db.add(Decision(material_id=pl.material_id, account_id=pl.account_id,
                                 target_id=pl.target_id, slot=pl.slot,
                                 score=pl.score, theta=pl.theta, heuristic=pl.heuristic))
        self.db.commit()
        return picked

    def _suggest_only(self, n: int, slot: int) -> list[Decision]:
        """L0 专用:只把最好的几个组合作为**建议**入库,不排任何任务。"""
        mats = self.db.scalars(
            select(Material).where(Material.state == "pending")).all()
        accts = self.db.scalars(select(Account).where(
            Account.enabled.is_(True))).all()
        if not mats or not accts:
            return []
        scored: list[tuple[float, tuple]] = []
        for m in mats:
            for a in accts:
                scored.append((score_material(self.db, m)
                               + score_match(self.db, a, m, self.st),
                               (m.id, a.id)))
        scored.sort(key=lambda x: -x[0])
        out: list[Decision] = []
        for sc, (mid, aid) in scored[:max(1, n)]:
            payload = {"slot": slot, "score": round(sc, 2),
                       "material_id": mid, "account_id": aid,
                       "reason": "L0 手动档:Agent 只提建议,不排任务"}
            d = Decision(material_id=mid, account_id=aid, slot=slot,
                         score=round(sc, 2), heuristic=True,
                         suggestion=json.dumps(payload, ensure_ascii=False))
            self.db.add(d)
            out.append(d)
        self.db.commit()
        return out

    def adopt_suggestion(self, direction: str, confidence: float = 0.0
                         ) -> tuple[bool, str]:
        """★ LLM 建议能不能转成规则(`suggestion_adopt_times` /
        `suggestion_adopt_confidence`)。

        同一条方向**反复出现** + 置信度够高,才允许采纳 —— 单次 LLM 输出
        只是"一个看法",拿它直接改规则等于把系统交给一次幻觉。
        ★ 这里返回的是"可不可以动",**不是"已经动了"**。真要动,
          仍然要走门禁与 FROZEN_RISK_FIELDS。
        """
        rows = self.db.scalars(select(Decision).where(
            Decision.suggestion != "")).all()
        hits = [d for d in rows if direction and direction in (d.suggestion or "")]
        times = len(hits)
        ok_times = times >= self.st.suggestion_adopt_times
        ok_conf = confidence >= self.st.suggestion_adopt_confidence
        if ok_times and ok_conf:
            return True, f"可采纳(同方向 {times} 次 ≥ {self.st.suggestion_adopt_times}," \
                         f"置信度 {confidence:.2f} ≥ {self.st.suggestion_adopt_confidence})"
        miss = []
        if not ok_times:
            miss.append(f"次数 {times} < {self.st.suggestion_adopt_times}")
        if not ok_conf:
            miss.append(f"置信度 {confidence:.2f} < {self.st.suggestion_adopt_confidence}")
        return False, "暂不采纳:" + ";".join(miss)

    def _dedupe(self, plans: list[Plan], n: int) -> list[Plan]:
        """★ 一个号一天只用一次,同一素材不重复进同一批。"""
        used_acc: set[int] = set()
        used_mat: set[int] = set()
        out: list[Plan] = []
        for p in plans:
            if p.account_id in used_acc or p.material_id in used_mat:
                continue
            used_acc.add(p.account_id)
            used_mat.add(p.material_id)
            out.append(p)
            if len(out) >= n:
                break
        return out

    def feedback(self, post: PublishedPost) -> None:
        """★ 结果回流。时机判据在 `survival.maybe_feedback`
        (活满 24h 记成功、死满 1h 记失败,一条帖子只回流一次)。

        ## 判据(2026-10-17 白天工单,M1 接线)
        `post.alive and (没有互动快照 or 最新快照 replies+likes > 0)`

        - **死帖**:一票否决,有互动也记失败( beta+1 );
        - **活帖 + 有互动**:成功( alpha+1 )—— 有人理的活帖才是好结果;
        - **活帖 + 快照在但零互动**:失败 —— 没人理的活帖占着目标位,
          本身就是"这个组合不灵"的信号;
        - **活帖 + 没有快照**:只按 alive 判(成功)—— 指标采集按平台逐步接
          (贴吧已接;知乎 M6、微博 M7 待接),没接的平台如果因"无互动数据"
          判失败,老虎机收不到正样本 —— **判词接一个取不到的信号,比不接
          更糟**(第 5 轮夜审同一教训:feedback 注释曾声称查互动实则没有)。

        ⚠️ 以前这里给 `Material.used_count` +1,但 `publish()` 发成功时
        已经加过一次 —— 一个素材每投一次被双扣,`score_material` 的
        dup 惩罚(100 - 10×used_count)也跟着双倍,好素材被冤枉成滥发。
        计数只保留 publish() 那一处。
        """
        task = None
        if post.task_id:
            # ★ `PublishTask` 用顶层导入(2026-10-24 夜审第 2 轮删局部副本):
            #   函数内 import 顶层已有的同名,该名字就在整个函数里变成局部,
            #   前面裸用直接 UnboundLocalError(smoke main() 炸过两次同款)。
            task = self.db.get(PublishTask, post.task_id)
        mat_id = task.material_id if task else None
        success = bool(post.alive) and _has_engagement(self.db, post.id)
        self.bandit.update(arm_key(_domain_of(self.db, mat_id),
                                   post.target_id, post.published_at.hour), success)
        self.db.commit()

    def llm_suggestion(self, payload: dict) -> str:
        """★ LLM 归因产出**只入库,不执行**。返回存进去的 JSON 串。"""
        s = json.dumps(payload, ensure_ascii=False)
        d = Decision(suggestion=s)
        self.db.add(d)
        self.db.commit()
        return s

    # ============================ 每日归因 ============================

    def digest(self) -> dict:
        """★ 每日归因原料:把系统现状压缩成一份数据包。

        只摆事实不下结论 —— 结论由 LLM 给,而且**只是一个看法**。
        没有这份 digest,LLM 归因就只能看图说话,那是幻觉的标准入口。
        """
        arms = self.bandit.stats()
        enough = [a for a in arms if a["n"] >= 4]
        states: dict[str, int] = {}
        for a in self.db.scalars(
                select(Account).where(Account.enabled.is_(True))).all():
            states[a.state] = states.get(a.state, 0) + 1
        since = datetime.now() - timedelta(days=7)
        posts = list(self.db.scalars(select(PublishedPost).where(
            PublishedPost.published_at >= since)).all())
        by_platform: dict[str, dict] = {}
        for p in posts:
            d = by_platform.setdefault(p.platform, {"total": 0, "alive": 0})
            d["total"] += 1
            d["alive"] += 1 if p.alive else 0
        fails = [t.fail_reason for t in self.db.scalars(
            select(PublishTask).where(PublishTask.status == "failed",
                                      PublishTask.created_at >= since)).all()
            if t.fail_reason]
        tgts = [{"key": t.key, "survival_rate": t.survival_rate}
                for t in self.db.scalars(select(Target).where(
                    Target.banned.is_(False), Target.survival_rate >= 0)).all()]
        tgts.sort(key=lambda x: x["survival_rate"])
        return {"arms_top": arms[:5], "arms_bottom": enough[-5:],
                "account_states": states, "posts_7d": by_platform,
                "fail_reasons": fails[:10], "worst_targets": tgts[:5],
                "cold_start": self.cold_start()}

    def llm_attribution(self, d: dict | None = None) -> dict:
        """★ 每日定性归因:让 LLM 解释"为什么",产出**不自动执行**的建议。

        分工纪律(6.12.1):统计模型做选择,LLM 只做解释。它的每条建议都要过
        `adopt_suggestion` 双门槛(同方向累计次数 + 置信度)才"可采纳",
        而可采纳 ≠ 已执行 —— 真要动规则,仍然在人手里。
        """
        st = self.st
        from app.infra.license import llm_credentials
        cred = llm_credentials(st)
        base_url, api_key = cred if cred else (st.llm_base_url, st.llm_api_key)
        if not (base_url and api_key):
            return {"suggestions": [], "note": "未配置 LLM,只落数据摘要"}
        d = d or self.digest()
        from vendor.llm_client import _chat

        sys_p = ("你是网盘资源矩阵运营系统的分析师。根据下面的运营数据摘要,"
                 "找出最值得注意的 1-3 个问题方向。每条给三个字段:"
                 "direction(一句话方向,要能当关键词检索)、"
                 "confidence(0-1,你对这条判断的把握)、"
                 "reason(数据依据)。只基于给定数据,不臆测;"
                 "数据不足以判断就给低 confidence。"
                 '严格只输出 JSON:{"suggestions":[{"direction":"..",'
                 '"confidence":0.0,"reason":".."}]}')
        try:
            text = _chat(base_url, api_key, st.llm_model,
                         sys_p, json.dumps(d, ensure_ascii=False)[:6000],
                         temperature=0.3, timeout=st.llm_timeout)
        except Exception as exc:  # noqa: BLE001
            logger.warning("LLM 归因失败:%s", exc)
            return {"suggestions": [], "note": f"llm_error:{exc}"}

        parsed = _parse_json_loose(text)
        out = []
        for s in (parsed.get("suggestions") or []):
            try:
                conf = float(s.get("confidence", 0))
            except (TypeError, ValueError):
                conf = 0.0
            direction = str(s.get("direction") or "").strip()
            if not direction:
                continue
            payload = {"direction": direction, "confidence": round(conf, 2),
                       "reason": str(s.get("reason") or "")[:300],
                       "digest_ts": datetime.now().isoformat(timespec="seconds")}
            # ★ 建议入库只此一份实现(`llm_suggestion`)。以前这里内联了一份
            #   `Decision(suggestion=...)`、专用方法反而零调用 —— 同一逻辑
            #   两处,改一处必漏一处(第 9 轮 .err 同款教训)。
            self.llm_suggestion(payload)
            out.append(payload)
        logger.info("LLM 归因完成:%d 条建议入库(需过 adopt 双门槛)", len(out))
        return {"suggestions": out}


# ============================ 内部 ============================

def _source_heat(db: Session, m: Material) -> float:
    """源帖热度 → 0-100。评论/点赞取对数压制长尾。"""
    import math

    from app.db.models import SourcePost
    if not m.source_post_id:
        return 50.0
    sp = db.get(SourcePost, m.source_post_id)
    if not sp:
        return 50.0
    try:
        met = json.loads(sp.metrics or "{}")
    except (ValueError, TypeError):
        met = {}
    v = int(met.get("comment_count", 0)) + int(met.get("liked_count", 0)) * 2
    return round(min(math.log1p(v) / math.log1p(200) * 100, 100), 2)


def _freshness(m: Material) -> float:
    """新鲜度:越新越好,30 天线性衰减到 20。"""
    age = (datetime.now() - m.created_at).days
    return max(20.0, 100.0 - age * (80.0 / 30.0))


def _alive_ratio(db: Session, *conds) -> tuple[int, int]:
    """`(总数, 存活数)` 聚合。★ 所有存活率统计都走这里 ——
    以前是 `select(PublishedPost)` 全表拉进 Python 再过滤,
    而 `score_material` 在 mats×accts×tgts 的三重循环里被调用,
    全表扫要再乘一个账号数,数据量上来后 plan() 会跑到分钟级。

    2026-10-22:实现下沉到 `services/overview.alive_pair`(survival 那边
    原本手抄了一份同样的 case 表达式),这里保留名字做转发。
    """
    from app.services.overview import alive_pair

    return alive_pair(db, *conds)


def _domain_survival(db: Session, domain: str) -> float:
    """该领域历史存活率(0-100)。没数据返回 50(中性,别一上来就判死)。"""
    if not domain:
        return 50.0
    total, alive = _alive_ratio(
        db, PublishedPost.target_id.is_not(None),
        Target.id == PublishedPost.target_id, Target.domain == domain)
    if total < 3:
        return 50.0
    return alive / total * 100


def _death_cluster(db: Session, t: Target) -> bool:
    """近期该目标位是否出现死亡聚集(3 天内死 ≥2 条)。"""
    since = datetime.now() - timedelta(days=3)
    total, alive = _alive_ratio(
        db, PublishedPost.target_id == t.id,
        PublishedPost.published_at >= since)
    return (total - alive) >= 2


def _recent_survival(db: Session, acc: Account) -> float:
    """该号近 7 天帖子存活率。没数据返回 0.5(中性,不要一上来就判死)。"""
    since = datetime.now() - timedelta(days=7)
    total, alive = _alive_ratio(
        db, PublishedPost.account_id == acc.id,
        PublishedPost.published_at >= since)
    if not total:
        return 0.5
    return alive / total


def _has_engagement(db: Session, post_id: int) -> bool:
    """★ 回流判据的互动项(M1 PostMetric,2026-10-17 白天工单接上)。

    - **没有快照** → `True`(没数据不判失败,见 `Strategist.feedback`:
      判词接一个取不到的信号,比不接更糟);
    - **有快照** → 只有**扣掉自评后**的 `replies + likes > 0` 才算互动。

    ★ 2026-11-23 扣自评:平台的 `comments_count` 含我们自己的顶帖。
      实测微博 11 条帖的 `comments_count` **恒等于 `bump_count`(5)**,正文
      拉出来全是同一个号发的"帮顶/干货贴,顶上去" —— 也就是说这个判据当时
      **每条都返回 True**,老虎机收到的全是假成功,回流学习一直在吃空气。
      用 `own_comments`(只记真发出去的自评)而不是 `bump_count`
      (失败分支会置 5 而实际一条没发)来扣。

    views 不算互动:浏览量是曝光,不是"有人理"—— 被顶到首页没人回的帖子
    views 照样涨,拿它当成功信号等于鼓励标题党。
    """
    row = db.scalars(
        select(PostMetric).where(PostMetric.post_id == post_id)
        .order_by(PostMetric.ts.desc(), PostMetric.id.desc())).first()
    if row is None:
        return True
    post = db.get(PublishedPost, post_id)
    own = int(getattr(post, "own_comments", 0) or 0) if post is not None else 0
    real_replies = max(0, int(row.replies or 0) - own)
    return (real_replies + int(row.likes or 0)) > 0


def _domain_of(db: Session, material_id: int | None) -> str:
    if not material_id:
        return ""
    m = db.get(Material, material_id)
    return m.domain if m else ""


def _parse_json_loose(text: str) -> dict:
    """从 LLM 输出里抠 JSON。★ LLM 爱包 ```json 代码块、爱加前后缀 ——
    抠不出来就返回空 dict,让调用方走"没建议"分支,**绝不让它崩**。"""
    import re

    s = (text or "").strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.S).strip()
    try:
        return json.loads(s)
    except ValueError:
        pass
    m = re.search(r"\{.*\}", s, flags=re.S)
    if not m:
        return {}
    try:
        return json.loads(m.group(0))
    except ValueError:
        return {}
