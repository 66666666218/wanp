# -*- coding: utf-8 -*-
"""帖子存活分析(L3)—— 发完不等于成功。

★ 死亡原因要能**分类**,不同原因处置不同:
- 吧务删除 → 窗口内累计够数才关停该目标位的火力(**本土作战自动判定**),
  恢复需人工确认。★ 单条删帖只告警不关停(2026-11-14)
- 系统屏蔽 → 转 AI 深度改写策略
- 用户举报 → 换素材
- 聚集死亡 → 立即告警,说明这个方向被盯上了
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.adapters.base import get_adapter
from app.db.models import (Account, AccountEvent, PostMetric, PublishedPost,
                           Target)
from config.settings import Settings, get_settings
from vendor._compat import get_logger

logger = get_logger(__name__)

#: 探测"这次没有结论"的 reason 集合。三个都必须按未知处理：
#: 不判死、不判活、不进结果回流（把未知当活是假绿，当死是误杀）。
UNKNOWN_REASONS = frozenset({"probe_failed", "unhuman", "unhuman_backoff"})

#: 退避窗口内**带 cookie 复核**的最短间隔（2026-11-24）。
#: 窗口本身是"少打这个号"的节流，不是"停用到期"。原来窗口内一律改匿名探，
#: 而匿名现在读不到任何东西（平台要求登录）⇒ 探测必然失败 ⇒ `clear_unhuman`
#: 永远不触发 ⇒ 只能干等窗口走满（指数退避最长 48h）。实测 11-23 开的 48h 窗口，
#: 11-24 早上账号其实已恢复，系统却还在按"坏着"处理。
#: 2h 是取舍：比巡检周期（20 分钟）稀得多，不会替账号续期；又比窗口（≥6h）密，
#: 恢复能在半天内被发现。
_RECHECK_AFTER = timedelta(hours=2)

#: ★ 已知 `imfrozen` 时的复核间隔（2026-11-25）。
#: `imfrozen` 是账号级"异常流量"限制，自动申诉接口回 `287 小程序暂不支持解封`，
#: 只能人工（App 摇一摇 / 短信 / 私信小管家）。对这种号按 2h 复核毫无意义：
#: 48h 窗口内会白打 24 次带 cookie 的读请求，每次都只是给限制续一次期。
#: 放宽到 12h —— 48h 窗口里 4 次，既不会漏掉"自己解冻了"，也不会把号按在墙上。
_RECHECK_AFTER_FROZEN = timedelta(hours=12)


def _due_recheck(db: Session, account_id: int, *, frozen: bool = False
                 ) -> bool:
    """退避窗口内，是否到了"带 cookie 复核一次"的时间。

    判据用**最近一次 unhuman 的时刻**，不是窗口到期时间 —— 到期时间是退避的
    结果，用它当输入会让"窗口越长、复核越晚"，正好把最该复核的号排到最后。

    `frozen=True` 表示已知是 `imfrozen`（只能人工解），复核间隔放宽到 12h。
    """
    last = db.scalar(select(func.max(AccountEvent.ts)).where(
        AccountEvent.account_id == int(account_id),
        AccountEvent.kind == "unhuman"))
    if last is None:
        return False
    gap = _RECHECK_AFTER_FROZEN if frozen else _RECHECK_AFTER
    return datetime.now() - last >= gap



class _OpenProbe:
    """把开放通道的 `check_alive(acc, post_id)` 包成 `probe(url, cookie, account)`。

    ★ 只做**签名适配**,不做语义改写。`metrics` 恒为 `None`:开放接口的
      `statuses/show` 不返回阅读/互动数,要拿得再发一次请求 —— 而巡检是高频动作,
      为指标翻倍请求量不划算,更不许拿旧值冒充。宁可"没数据"。
    """

    def __init__(self, channel, post_id: str) -> None:
        self._ch = channel
        self._id = str(post_id or "")

    def probe(self, url: str, cookie: str = "", account=None
              ) -> tuple[bool, str, dict | None]:
        if not self._id:
            # 没有 mid 就没法探。返回未知,绝不判死(判死会触发补发)
            return True, "probe_failed", None
        alive, reason = self._ch.check_alive(account, self._id)
        return alive, reason, None


def check_post(db: Session, post: PublishedPost,
               agg: dict[int, dict] | None = None) -> tuple[bool, str]:
    """巡检一条帖子。返回 `(alive, death_reason)`。

    ★ 顺带落一条 `PostMetric` 效果快照(M1 数据回流,2026-10-17 白天工单):
      探活那一次请求已经带回指标(贴吧 `Posts.thread`),不采白不采。

    ★ `agg`（2026-11-24,§5.2）:账号级 unhuman 决策的**累加器**。`sweep`
      传它时,mark/clear 不在此处立即执行,只累加到 `agg[account_id]`;
      轮末由 `apply_account_decisions()` 每账号判一次。不传（单帖直调/
      测试）保持原来的即时行为。**原因**:同一轮里 #5 的 20 条帖结论
      有相反（809 unhuman → 810 clear → 811 unhuman,两秒内状态来回
      覆盖），最后一条 unhuman 的窗口挡住当晚 20:40 的排程。
    """
    acc = db.get(Account, post.account_id)
    # ★ 2026-11-19:开放接口下的巡检走 `channels`,不走协议适配器。
    #   两个原因:①开放接口没有 cookie,拿 cookie 去探是白打;②通道换了还按
    #   老路探,探出来的结论属于另一条链路(第 6 条:拿异常号验通道,得到的
    #   永远是账号的结论)。通道缺失时**不回落** —— 回落到协议路等于混合模式。
    from app.services import transport as tp

    ch = tp.open_channel(post.platform) if tp.is_open() else None
    adapter = _OpenProbe(ch, post.tid or "") if ch is not None \
        else get_adapter(post.platform)
    cookie = ""
    if acc:
        from app.infra.credentials import credential_of

        cookie = credential_of(acc, "cookie") or credential_of(acc, "sub") or ""

    hub = None
    anon_only = False
    if acc:
        from app.services.account_hub import AccountHub

        hub = AccountHub(db)
        # ★ 2026-11-18:退避的是**这个号的身份**,不是"探活"本身。
        #   账号被固定在 unhuman 通道后,任何带它 cookie 的请求都是负面互动
        #   (20 帖×2 请求/20 分钟 ≈ 2880 次/天,等于替它续期)。
        #   ★ 2026-11-24 更正:11-18 那句"匿名读得到公开数据"已作废 ——
        #   匿名 + 签名回 403 `need_login`,匿名无签名回 403 `10003`,
        #   一律读不到。所以窗口内匿名探的结论必然是"未知",它只起
        #   "少打这个号"的节流作用;真正判恢复靠下面每 2h 一次的带 cookie 复核。
        #   ★ 2026-11-24：窗口内**不再一律匿名**。匿名现在读不到任何东西
        #     （`need_login` / 缺签名 `10003`），一律匿名的结果是"探测永远失败
        #     → clear 永远不触发 → 干等窗口走满"。改成每 `_RECHECK_AFTER`
        #     放一次带 cookie 的复核：成功即 clear、窗口立刻撤销；失败则
        #     mark_unhuman 照常按 strikes 递增 —— 指数退避不变，只是多一条
        #     "恢复能被发现"的路。
        until = hub.unhuman_until(acc.id)
        # ★ 已知 imfrozen 就放宽复核（见 `_RECHECK_AFTER_FROZEN`）。
        #   读不到类型时按普通 unhuman 处理（2h），行为不变。
        frozen = False
        if until is not None:
            try:
                frozen = hub.read_block_kind(acc.id) == "imfrozen"
            except Exception:  # noqa: BLE001 - 读不到就按普通处理
                frozen = False
        recheck = until is not None and _due_recheck(db, acc.id, frozen=frozen)
        anon_only = until is not None and not recheck
        if recheck:
            logger.info("账号#%s 在退避窗口内(至 %s)，本次做带 cookie 复核",
                        acc.id, until.strftime("%m-%d %H:%M"))

    if anon_only:
        # ★ 2026-11-25 **窗口内不再打匿名探针**。匿名读现在是确定性 403
        #   （带签名 `need_login`、不带 `10003`），打一次得到的必然是
        #   "未知"，唯一的实际效果是每小时多烧几十个请求、在平台上多留
        #   一串读特征。以前保留它是指望"少打这个号"的节流，但节流不该
        #   靠"打一个注定失败的请求"实现 —— 不发请求才是最彻底的节流。
        #   恢复靠 `_RECHECK_AFTER` 那次带 cookie 复核（anon_only=False
        #   时才走到这里）。
        post.checked_at = datetime.now()
        post.probe_state = "unhuman"
        db.add(post)
        db.commit()
        return True, "probe_failed"

    try:
        # ★ 传 account:存活探测也要走该号的指纹与出口(P0-4)。
        #   走到这里 `anon_only` 必为 False（窗口内的匿名路径上面已提前返回），
        #   所以两者都带真实凭据；保留三元式是为了这个不变量万一被改动时
        #   行为仍然显式，而不是静默变成"带 cookie 的号伪装成游客"。
        alive, reason, metrics = adapter.probe(
            post.url,
            cookie="" if anon_only else cookie,
            account=None if anon_only else acc)
    except Exception as exc:  # noqa: BLE001
        # ★ 探测失败 = 未知,不是"活着"。与下面 probe_failed 分支同一套处置:
        #   checked_at 照常更新(配合 sweep 的"未检优先 + 检过久的先轮"排序,
        #   探测失败的帖子不会饿死其他帖子)、death_reason 留痕;异常本身也必须
        #   落 warning —— 吞掉不留痕 = 当它没发生过,下轮排障时无线索。
        logger.warning("存活探测自身抛异常,按探测失败处理:帖子#%s %s: %s",
                       post.id, exc.__class__.__name__, exc)
        post.checked_at = datetime.now()
        # ★ 未知结论记 `probe_state`,**不写 death_reason**(2026-11-20):
        #   帖子还活着,给它记一个"死因"会让所有按 death_reason 统计的
        #   报表把它算成死的(实测 #16/#19/#20/#23 全中)。
        post.probe_state = "probe_failed"
        db.add(post)
        db.commit()
        return True, "probe_failed"   # ★ 不判死(避免误杀),但**也不许当活**

    post.checked_at = datetime.now()
    if reason == "unhuman":
        # ★ 2026-11-18:账号维度的人机验证闸。**不是"探测失败"**——
        #   失败是"这次不知道",unhuman 是"平台明确要求这个号先过人机验证"。
        #   处置:记事件 + 告警 + 开 6h 退避窗口(此后改匿名探),帖子保持原
        #   alive 不动 —— unhuman 说的是账号,不是这条帖死了。
        if hub is not None and acc is not None and not anon_only:
            if agg is not None:
                slot = agg.setdefault(acc.id, {"unhuman": 0, "ok": 0})
                slot["unhuman"] += 1
            else:
                hub.mark_unhuman(acc, note=f"存活探测 帖子#{post.id}")
        elif anon_only:
            # ★ 匿名上的 unhuman **不算到账号头上**（2026-11-20 恢复 11-18 的纪律）。
            #   匿名身份有自己的频率闸：同一个会话连打两个读接口，第二个必
            #   unhuman（实测 1.2~2.8s 间隔就够）。一次抖动不代表这个号更糟，
            #   算进去的后果是"匿名抖一下 → 账号窗口 6→12→24h"无上限拉长，
            #   而账号其实一直老老实实在退避。
            #   11-19 曾在这里也记一次，动机是"窗口到期后又带 cookie 探、又
            #   判 unhuman、又开 6h"—— 但那个现象的真因是 `clear_unhuman` 被
            #   探针噪音提前清账、strikes 永远归零（已修，见 has_open_unhuman）。
            #   现在账号窗口由**带号探测**驱动，能正常指数递增。
            logger.info("匿名探测也被拦(帖子#%s)：不计入账号退避", post.id)
        # ★ 2026-11-24 删掉"立刻匿名补探"(§5.1)：11-18 时以为匿名能读公开
        #   数据，带号撞 unhuman 后用匿名补一次既保住指标又不多打号。但今天
        #   实测匿名一律 403（need_login / 10003），那次补探**必然失败**，
        #   而且是在账号刚被判 unhuman 的**同一秒**再打一个读接口 —— 正踩
        #   "同会话连打两个读接口，第二个必 unhuman"的频率闸，越试越糟。
        #   现在无论带号还是匿名撞 unhuman，一律按"未知"收手：不判死、
        #   不补探、不进回流；恢复由窗口内每 2h 的带 cookie 复核去发现。
        post.probe_state = "unhuman"
        db.add(post)
        db.commit()
        return True, "unhuman"

    if reason == "probe_failed":
        # ★ 探测失败 = 未知,不是"活着"。保持 alive 原值、记原因,下轮再探。
        #   checked_at 照常更新(在分支之前统一置),配合 sweep 的
        #   "未检优先 + 检过久的先轮"排序,探测失败的帖子不会饿死其他帖子。
        post.probe_state = "probe_failed"
        db.add(post)
        db.commit()
        return True, "probe_failed"

    post.alive = alive
    post.death_reason = reason
    #: 拿到确定结论(活了/死了)→ 上次的"未知"标记作废
    post.probe_state = ""
    db.add(post)
    db.commit()
    if not reason and hub is not None and acc is not None and not anon_only:
        # 探测恢复正常 = unhuman 已解除 → 撤告警(记号要摘得掉)
        # ★ `not anon_only` 是必须的（2026-11-20）：退避窗口内我们故意用**匿名**
        #   身份探，匿名成功只证明"游客能读"，**完全不能证明这个号的降权解除了**
        #   —— 两条通道互相独立（实测同一时刻匿名 200、带 #5 cookie 403）。
        #   以前这里无条件 clear，于是每轮巡检都把账清掉、窗口作废，下一轮又
        #   带 cookie 撞、又开 6h —— #5 被"准点"打了 24 小时的真因之一。
        #   这也是第 6 条纪律：拿 A 通道的结论去改 B 通道的状态，永远是错的。
        try:
            if agg is not None:
                slot = agg.setdefault(acc.id, {"unhuman": 0, "ok": 0})
                slot["ok"] += 1
            else:
                hub.clear_unhuman(acc)
        except Exception as exc:  # noqa: BLE001 - 撤告警失败不该带崩巡检
            logger.warning("撤 unhuman 告警失败(不影响巡检):%s", exc)
    if alive and metrics:
        _save_metric(db, post, metrics)
    return alive, reason


def apply_account_decisions(db: Session, agg: dict[int, dict]) -> dict:
    """★ 轮末按**账号**聚合一次 unhuman 决策(§5.2,2026-11-24)。

    判据:**有任一成功就 clear,全部失败才 mark**。与逐帖判相反 ——
    逐帖判会让同一轮里"帖子 A 恢复 → clear、帖子 B 撞墙 → mark",
    状态在两秒内被写三遍(实测 809/810/811),最后一条碰巧是 unhuman
    就把窗口推到 22:20,挡住当晚的排程。账号的状态只能由**这一轮整体**
    的观测决定,不能被帖子的遍历顺序决定。

    返回 `{"cleared": [...], "marked": [...]}`(账号 id 列表),给日志/测试看。
    """
    from app.services.account_hub import AccountHub

    hub = AccountHub(db)
    out: dict[str, list[int]] = {"cleared": [], "marked": []}
    for acc_id, slot in agg.items():
        acc = db.get(Account, acc_id)
        if acc is None:
            continue
        try:
            if slot.get("ok", 0) > 0:
                hub.clear_unhuman(acc)
                out["cleared"].append(acc_id)
            elif slot.get("unhuman", 0) > 0:
                # 通知里带聚合口径,不再写"帖子#N"——那是逐帖时代的遗留
                hub.mark_unhuman(acc, note=f"存活巡检本轮 "
                                           f"{slot['unhuman']} 条全 unhuman")
                out["marked"].append(acc_id)
        except Exception as exc:  # noqa: BLE001 - 单号决策失败不带崩整轮
            logger.warning("账号#%s 轮末 unhuman 决策失败:%s", acc_id, exc)
    if out["cleared"] or out["marked"]:
        logger.info("unhuman 轮末聚合:clear=%s mark=%s",
                    out["cleared"], out["marked"])
    return out


def _save_metric(db: Session, post: PublishedPost, metrics: dict) -> None:
    """落一条效果快照(M1 PostMetric,2026-10-17 白天工单)。

    ★ 只在**探活成功**时落:死帖的 thread 信息是空的,"0 互动"不是没互动的
      真信号。快照按时间点追加不去重(回流取最新一条);存储会随时间涨,
      保留期清理见 `prune_metrics`(每帖最新一条永留)。
    ★ 指标 dict **缺的键按 0 落库**(schema 是 NOT NULL):知乎不公开浏览量,
      它的 metrics 不放 views 键 —— 那一列的 0 是"平台不给",不是"没人看"
      (feedback 判据只认 replies+likes,不受影响;贴吧三项全采)。
    ★ 落库失败只 warning:**指标是巡检的副产物,绝不能把存活判定带崩**。
    """
    try:
        db.add(PostMetric(post_id=post.id,
                          views=int(metrics.get("views") or 0),
                          replies=int(metrics.get("replies") or 0),
                          likes=int(metrics.get("likes") or 0),
                          alive=bool(post.alive)))
        db.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("PostMetric 落库失败(不影响巡检主流程):帖子#%s %s",
                       post.id, exc)
        db.rollback()


#: ★ 回流的时机判据。太早回流会把"还在审核"读成"死了",太晚会饿着老虎机
FEEDBACK_ALIVE_AFTER_H = 24      # 活满 24h 才算成功(6.7.1 的加分口径)
FEEDBACK_DEAD_AFTER_H = 1        # 死了满 1h 才判死,躲开"审核中"的瞬时误判


def maybe_feedback(db: Session, post: PublishedPost) -> bool:
    """★ 结果回流到老虎机。**一条帖子只回流一次**。"""
    if post.feedback_at is not None:
        return False
    age_h = (datetime.now() - post.published_at).total_seconds() / 3600
    if post.alive and age_h < FEEDBACK_ALIVE_AFTER_H:
        return False
    if not post.alive and age_h < FEEDBACK_DEAD_AFTER_H:
        return False
    from app.services.strategist import Strategist

    Strategist(db).feedback(post)
    post.feedback_at = datetime.now()
    db.add(post)
    db.commit()
    logger.info("结果已回流:帖子#%s alive=%s 龄=%.1fh", post.id, post.alive, age_h)
    return True


def prune_metrics(db: Session, st: Settings | None = None) -> int:
    """★ PostMetric 保留期清理(2026-10-26 夜审第 1 轮,旧待办落地)。

    快照按时间点追加不去重(回流只读每帖最新一条),贴吧/知乎/微博三平台
    probe 全接后行数按天涨 —— 不清,`post_metrics` 就是第二张无限长的表
    (alerts 表在 audit 作业里治过同一个病,这里是同一味药)。

    ★★ 读判据保护:`_has_engagement` 只认**每帖最新一条**快照
       (`order_by(ts.desc(), id.desc()).first()`)。所以清理必须**给每帖
       留住最新一条**,哪怕它已经超龄 —— 否则一条"死了但还没回流"的帖会被
       剃成"没有快照",回流判据从"有快照且零互动"(判失败)翻成"没快照"
       (不判失败):**删数据把失败洗成了成功**,比不清更糟。留住最新一条
       也顺带给表一个下界(≤帖子数),不会无限缩。
       (id 自增 ⇒ max(id) 即最新插入的一条,与读取口径等价:ts 走 default,
        没有显式回填旧时间的路径。)
    ★ `post_metric_retain_days <= 0` = 关掉清理(显式语义,不是默认不清)。
    ★ 失败只 warning 不外抛:清理是 audit 作业的顺带动作,不该把审计带崩
      (与 `_save_metric` 同一条纪律)。
    """
    st = st or get_settings()
    days = int(st.post_metric_retain_days or 0)
    if days <= 0:
        return 0
    cutoff = datetime.now() - timedelta(days=days)
    keep = (select(func.max(PostMetric.id))
            .group_by(PostMetric.post_id).scalar_subquery())
    try:
        n = int(db.execute(delete(PostMetric).where(
            PostMetric.ts < cutoff, PostMetric.id.not_in(keep))).rowcount or 0)
        db.commit()
    except Exception as exc:  # noqa: BLE001 - 清理不许把 audit 作业带崩
        logger.warning("PostMetric 保留期清理失败(不影响巡检主流程):%s", exc)
        db.rollback()
        return 0
    if n:
        logger.info("PostMetric 保留期清理:删除 %d 条超 %d 天的旧快照"
                    "(每帖最新一条已留)", n, days)
    return n


def deleted_count_on_target(db: Session, target_id: int,
                            days: int = 30) -> int:
    """该目标位在窗口内被删了几条帖(只数平台**明确**说删了的)。

    ★ 单次删帖 ≠ 目标位有毒(2026-11-14)。#12 一条删帖就把「内蒙古师范
      大学吧」判了死刑 —— 而那条可能只是我们自己的素材/标题触线。
      关停要的是**重复证据**,不是一次事故。
    """
    since = datetime.now() - timedelta(days=max(int(days or 30), 1))
    return int(db.scalar(select(func.count()).select_from(PublishedPost).where(
        PublishedPost.target_id == target_id,
        PublishedPost.alive.is_(False),
        PublishedPost.death_reason == "deleted",
        PublishedPost.published_at >= since)) or 0)


def sweep(db: Session, limit: int = 50, st: Settings | None = None) -> dict:
    """批量巡检 + 归因处置。返回统计。

    ★ 2026-10-23 夜审第 6 轮:末尾多一道"死帖补回流"。原来本函数只选
      `alive=True` 的帖,而 `maybe_feedback` 的死帖分支要"死满 1h"——
      **首发 1 小时内就死掉的帖**此后再不会进任何一轮 sweep,老虎机
      永远收不到这条失败信号。"死得最快"的负样本系统性丢失,
      正是"判词接不到信号比不接更糟"(第 ⑤ 条)的又一形态。
      补的这道只走 `maybe_feedback`(**不重探**:死亡早已探明,重探是
      白打一次网盘接口),条件与死帖分支同一把尺。
    """
    st = st or get_settings()
    rows = list(db.scalars(select(PublishedPost).where(
        PublishedPost.alive.is_(True)).order_by(
        PublishedPost.checked_at.is_(None).desc(),
        PublishedPost.checked_at).limit(limit)).all())
    stat = {"checked": len(rows), "died": 0, "banned_targets": 0, "feedback": 0}
    # ★ 账号级 unhuman 决策本轮聚合(§5.2):逐帖 mark/clear 会按遍历顺序
    #   来回覆盖。先累加,主循环结束后每账号只判一次。
    agg: dict[int, dict] = {}
    # ★ 2026-11-25 **撞墙即停**：某账号在某一轮里撞到 unhuman，就跳过它
    #   本轮剩下的帖。理由是当天实测（见 `app/infra/zhihu_rate`）：
    #   unhuman 是频率惩罚窗口，撞上之后继续打**每一个请求都在续期**。
    #   旧实现撞了还接着遍历，20 条帖照样一条条打过去，等于自己把窗口焊死。
    #   跳过的帖 `checked_at` 不更新，下一轮按"未检优先"排序自然会先轮到它们
    #   —— 不会饿死。
    blocked: set[int] = set()

    for post in rows:
        if post.account_id in blocked:
            continue
        alive, reason = check_post(db, post, agg=agg)
        if reason == "unhuman" and post.account_id:
            blocked.add(post.account_id)
            logger.info("账号#%s 本轮撞 unhuman，跳过其剩余帖（避免续期）",
                        post.account_id)
        if reason in UNKNOWN_REASONS:
            # 未知 ≠ 活、≠ 死,不进回流。unhuman/退避同属"这次没有结论",
            # 但它们**不等于** probe_failed 的处置(见 check_post 与
            # AccountHub.mark_unhuman):前者是账号要被人工放行。
            continue
        if maybe_feedback(db, post):
            stat["feedback"] += 1
        if alive:
            continue
        stat["died"] += 1
        # 吧务删除 → 累计够数才关停目标位
        # ★ 2026-11-14:原来是"一条删帖就 banned"。单次删帖可能只是我们这条
        #   内容触线,不代表整个吧不能发;拿单次事故判目标位死刑 = 自己砍
        #   火力位。改成窗口内累计 N 条才关停,不足则只告警留痕。
        if reason == "deleted" and post.target_id:
            t = db.get(Target, post.target_id)
            need = max(int(getattr(st, "target_ban_deleted_n", 2) or 2), 1)
            win = int(getattr(st, "target_ban_window_days", 30) or 30)
            hits = deleted_count_on_target(db, post.target_id, win)
            if t and not t.banned:
                if hits >= need:
                    t.banned = True
                    db.add(t)
                    stat["banned_targets"] += 1
                    logger.warning(
                        "目标位 %s 近 %d 天累计 %d 条帖被删(门槛 %d),"
                        "已自动关停火力(恢复需人工确认)",
                        t.key, win, hits, need)
                else:
                    logger.warning(
                        "目标位 %s 删帖 %d/%d(帖子#%s),暂不关停 —— "
                        "需累计 %d 条才判目标位有毒",
                        t.key, hits, need, post.id, need)
        db.commit()

    # ★ 轮末统一落账号级决策(§5.2):必须在主循环之后 —— 让"任一成功"
    #   和"全失败"都攒齐了再判,不被帖子顺序左右。
    stat["account_decisions"] = apply_account_decisions(db, agg)

    # ★ 死帖补回流(2026-10-23 第 6 轮,见函数 docstring):主循环只选 alive
    #   的帖,1h 内死掉的帖永远等不到"死满 1h"那一刻。这里直接补——
    #   不重探、不走适配器,纯记账。`maybe_feedback` 自己会再查一次
    #   feedback_at 与时长(双保险),所以这里是"候选"不是"强灌"。
    for post in db.scalars(select(PublishedPost).where(
            PublishedPost.alive.is_(False),
            PublishedPost.feedback_at.is_(None),
            PublishedPost.published_at <= datetime.now() - timedelta(
                hours=FEEDBACK_DEAD_AFTER_H)).limit(limit)).all():
        if maybe_feedback(db, post):
            stat["feedback"] += 1

    stat.update(cluster_alert(db))
    stat["targets_refreshed"] = _refresh_target_stats(
        db, {p.target_id for p in rows if p.target_id})
    return stat


def _refresh_target_stats(db: Session, target_ids: set[int]) -> int:
    """★ 巡检后重算目标位存活率。

    `score_target` 一直在读 `Target.survival_rate`(40% 权重),但以前
    **没有任何地方写它** —— 字段存在模型里却永远是默认 -1,这一项
    实际是恒定中性值,目标位评分少了一半信息。存活率是唯一能从真实
    巡检数据算出来的,先落地;`engagement` / `competition` 需要额外
    采集信号,暂留人工维护(见开发文档待办)。
    """
    n = 0
    for tid in target_ids:
        t = db.get(Target, tid)
        if t is None:
            continue
        # ★ 存活聚合走 services/overview 的唯一实现(以前这里手抄了一份
        #   case 表达式,和 strategist 那份一模一样却各改各的)
        from app.services.overview import alive_pair

        total, alive = alive_pair(db, PublishedPost.target_id == tid)
        total = int(total or 0)
        if total:
            t.survival_rate = round(int(alive or 0) / total, 3)
            db.add(t)
            n += 1
    db.commit()
    return n


def cluster_alert(db: Session, days: int = 3, threshold: int = 2) -> dict:
    """★ 聚集告警:同一目标位 3 天内死 ≥2 条,说明这个方向被盯上了。

    ★ 告警接线:以前这里只有一行 `logger.warning` —— 守护进程跑一天,
    这行字滚过去就等于没发生。现在同时落 `alerts` 表(看板可见 + 去重),
    情况缓和了还会自动消警(恢复确认)。
    """
    since = datetime.now() - timedelta(days=days)
    q = (select(PublishedPost.target_id, func.count())
         .where(PublishedPost.alive.is_(False),
                PublishedPost.published_at >= since,
                PublishedPost.target_id.is_not(None))
         .group_by(PublishedPost.target_id))
    hits = {tid: n for tid, n in db.execute(q).all() if n >= threshold}
    from app.services.alerting import active_alerts, raise_alert, resolve_alert

    for tid, n in hits.items():
        t = db.get(Target, tid)
        raise_alert(db, "death_cluster", str(tid),
                    f"目标位 {t.key if t else tid} {days} 天内死亡 {n} 条,"
                    f"该方向可能被盯上", level="critical")
    # 恢复确认:不在本次 hits 里的旧告警 = 情况缓和了
    live = {str(t) for t in hits}
    for a in active_alerts(db):
        if a.kind == "death_cluster" and a.key not in live:
            resolve_alert(db, "death_cluster", a.key)
    if hits:
        logger.warning("死亡聚集告警:%s", hits)
    return {"clusters": hits, "alert": bool(hits)}


def survival_rate(db: Session, target_id: int | None = None,
                  account_id: int | None = None, days: int = 30) -> float:
    since = datetime.now() - timedelta(days=days)
    q = select(PublishedPost).where(PublishedPost.published_at >= since)
    if target_id:
        q = q.where(PublishedPost.target_id == target_id)
    if account_id:
        q = q.where(PublishedPost.account_id == account_id)
    rows = list(db.scalars(q).all())
    if not rows:
        return -1.0
    return sum(1 for r in rows if r.alive) / len(rows)
