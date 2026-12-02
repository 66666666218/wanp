# -*- coding: utf-8 -*-
"""APScheduler 作业注册。

★ 两条纪律(抄 redian):
1. 每个作业自动落 `job_heartbeats`。**"该来没来"本身就是信号** ——
   比报错更值得警惕(报错至少有日志,停摆是静默的)。
2. 失败告警必须带**恢复确认**(✅),不能只报坏不报好。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from apscheduler.schedulers.base import BaseScheduler

from app.db.database import get_session_factory

# ★ 作业间隔表与停滞判据的**单一来源**在 `job_status`(2026-10-24 夜审第
#   4 轮抽出):看板 / 巡检 / 网盘自检三个消费方共用一份,且不让
#   pan_health → scheduler → pan_health 成环。这里再导出,历史引用点
#   (`_sch._JOB_INTERVALS` / `_sch.stalled_jobs`)不用动。
from app.services.job_status import (_BOOT_JOB_ID, _JOB_INTERVALS,
                                     stalled_jobs)

#: 发帖任务的**瞬时失败**错误前缀(值得退避重排,不判死):
#:   gate:* = 门禁拦截(冷却中/间隔未到/并发满/静默时段/相似度/画像……)
#:   rate:* = 速率墙让位
#:   risk:* = 平台风控弹墙(2026-11-04 加:贴吧滑块墙实证是**间歇性**的
#:           —— 同一出口一会儿放一会儿拦,隧道出口轮换后再试就可能过;
#:           判成 failed 等于把"这次撞上脏出口"变成"这条任务永远不发")
#: 这三类的共同点是"现在不合适",过一会儿自然解除。判成 failed 永不重试,
#: 等于把一次"账号冷却中"变成"这条任务永远发不出去"。
#: 其余错误(适配器报错/盘链失效/风控)是硬失败,直接 failed 不重试。
TRANSIENT_PREFIXES = ("gate:", "rate:", "risk:")

#: 「等环境变化」类失败（2026-11-12）：出口 IP 被要求人机验证（贴吧
#: `errno=224011`）这类，账号和内容都没问题，**问题在出口** —— 分钟级退避
#: 没有意义（出口不会 5 分钟轮换一次），但也不能判死（判死等于这条素材
#: 从此不用了）。用小时级重排，且不消耗瞬时失败的次数语义。
LATER_PREFIXES = ("retry-later:",)
_LATER_BASE_S = 4 * 3600

#: ★ 出口级失败的**独立**重试预算(2026-11-20)。
#: 以前它和瞬时失败共用 `publish_max_retries`(5 次),于是出口被墙 / 代理
#: 到期就能把任务在一天内判死 —— 而账号和内容一点毛病没有,任务一 cancel,
#: 素材和目标位的配对也一起丢了。
#: 次数按**真实落点**算,不是按 4h×n:退避基数 4h 会被黄金窗口二次吸附
#: (贴吧窗口 10:00-14:40,13:10 撞墙 +4h = 17:10 已出窗 ⇒ 落到次日),
#: 所以实测是**一天一次**。4 次 ≈ 四天,足够等到出口轮换;再久就该人上了。
_LATER_MAX_TRIES = 4

#: ★ 发帖"意图"标记（2026-11-24 架构审查 P1）。置 running 时写进
#: `fail_reason` 前缀；成功/各类失败分支都会重写该字段，所以只有**进程死在
#: `_pub()` 中途**才会残留 —— 这时远端可能已发成功、本地没来得及落
#: `PublishedPost`，恢复时绝不能无条件重发（会双帖）。窄前缀不会被
#: 错误信息误匹配（业务文案里不会出现这种成对的方括号标记）。
_ATTEMPT_PREFIX = "⟦attempt:"

#: 瞬时失败退避:指数 × 抖动。基数 5 分钟,封顶 2 小时。
_RETRY_BASE_S = 300
_RETRY_MAX_S = 7200

#: 业务库取料的库存上限。pending 超过这个数就不再生成 —— 见 `_run_redu`。
#: 30 的依据:三个账号按日限跑,一天最多消耗 5-6 条,30 条够五天;
#: 再多的部分大概率会因为"当季资料"过时而被淘汰,白烧 LLM。
_REDU_STOCK_MAX = 30

#: 作业矩阵(频率取自开发文档 6.10 / TiebaMecha)
JOBS: tuple[tuple[str, dict, str], ...] = (
    ("collect", {"trigger": "cron", "hour": "*/2"}, "采集"),
    ("bridge", {"trigger": "cron", "minute": "*/30"}, "转存换链"),
    ("plan", {"trigger": "cron", "hour": "8,12,18,21"}, "Agent 出计划"),
    ("publish", {"trigger": "cron", "minute": "*/10"}, "执行发帖"),
    # ★ 这里的 trigger 只是**占位默认值**,注册时会被 `warm_interval_hours`
    #   覆盖(见下面的 `if job_id == "warm"`)。写成 `*/1` 是为了不再留下
    #   "表里写 4、实际跑 1"这种自相矛盾的元数据(2026-11-10)。
    ("warm", {"trigger": "cron", "hour": "*/1"}, "养号"),
    ("survival", {"trigger": "cron", "minute": "*/20"}, "存活巡检"),
    ("bump", {"trigger": "cron", "minute": "*/20"}, "Auto-Bump"),
    ("audit", {"trigger": "cron", "hour": "*/12"}, "行为审计"),
    ("monitor", {"trigger": "cron", "minute": "*/10"}, "心跳巡检"),
    ("attribution", {"trigger": "cron", "hour": 9}, "每日归因"),
    # ★ 网盘链路自检(2026-10-20):每天 09:20 翻一遍"看着在跑其实空转"。
    #   排在归因(09:00)之后 20 分钟 —— 同小时两个作业会撞在一起,
    #   错开仍是好习惯(也给整点特征再打散一点)。
    ("panhealth", {"trigger": "cron", "hour": 9, "minute": 20}, "网盘自检"),
    # ★ 账号体检(2026-11-09):每天 09:40 翻各号主页,看平台是否已「停用」。
    #   放在网盘自检后 20 分钟,避开整点采集与 10 分钟发帖栅。
    ("acctcheck", {"trigger": "cron", "hour": 9, "minute": 40}, "账号体检"),
    # ★ 本地数据备份(2026-11-02):matrix.db 此前零备份,盘坏/误删=全重来。
    #   凌晨 04:40 业务最闲(采集成整点、转存半点、发帖 10 分钟栅,
    #   04:40 与它们都错开),sqlite backup API 不锁业务,撞上也不疼。
    ("backup", {"trigger": "cron", "hour": 4, "minute": 40}, "本地备份"),
    # ★ 业务库取材(2026-11-23):每天两班,赶在 plan 之前。
    #   plan 是 8/12/18/21 点,取材放 7:20 与 13:20 —— 早班给上午的计划
    #   备料,午班补下午的缺口。**不放在整点**:采集(整点)、转存(半点)、
    #   发帖(10 分钟栅)已经占满整点附近,再加上去就是"机器同时在干三件事"。
    ("redu", {"trigger": "cron", "hour": "7,13", "minute": 20}, "业务库取材"),
    # ★ 资源供给巡检(2026-11-23):发出去的链会自己死 —— 实测抽样死率
    #   83%~100%(死因 41031 分享者被封),而死掉的链还挂在导航页上当 CTA。
    # ★ 2026-12-02:09:50 一天一班 → 每 6 小时一班(3/9/15/21 点 50)。
    #   原设计只探 20 条/天,配 12h 判活 TTL,链每天有半天处于"判决过期";
    #   而彩排红灯顺延 6h 又正好落回晚上 21 点档 —— 任务在这条缝里反复被判
    #   过期(#87 从 11-25 卡到 12-02)。改 4 班后探活量提到 ~80 条/天,
    #   且判活结论全天都在刷新,晚上发帖时段不再拿早上的旧判决。
    #   仍放在整点后 50 分:紧跟网盘自检(09:20)与账号体检(09:40),
    #   先看"账号能不能转",再花几分钟串行探一批链(每条间隔 1.2s)。
    ("pansupply", {"trigger": "cron", "hour": "3,9,15,21", "minute": 50},
     "资源供给巡检"),
)


def _beat(job_id: str) -> None:
    """落心跳。**绝不抛出** —— 记账失手不许把作业本身带崩。

    ★ 2026-10-19 实测:00:31 转存作业跑完,`finally: _beat()` 在多个调度
      进程抢同一个 SQLite 时撞上 `database is locked`,异常从 `finally`
      一路冒到 APScheduler,作业被记成"raised an exception" —— 而业务代码
      其实已经跑完了。记账失败被读成作业失败,是假信号。
      处理:`database is locked` 重试(浏览器动作会短暂占住写锁,
      等一下就过去了),重试仍失败只 warning。**心跳漏一拍**由
      `_run_monitor` 的"该来没来"兜底,不需要在这里自伤。

    ★★ 2026-10-20 修一个**真 bug**(`db.get` 用错了键):
      这里是 `db.get(JobHeartbeat, job_id)` —— 而 `JobHeartbeat` 的主键是
      **`id`(int)**,`job_id` 只是唯一索引。传字符串进去**永远查不到行**
      (实测:库里明明有 `job_id='bridge'` 的行,`db.get(...,'bridge')` 返回 None),
      于是每次都当"新作业"去 INSERT,第二次起撞
      `UNIQUE constraint failed: job_heartbeats.job_id`(matrix.log 里 6 条,
      全被上面那个 except 吞掉)。
      ⇒ 后果不是"心跳没写",而是 **`last_run_at` 冻结在每个作业的首次运行**:
        `stalled_jobs()` 拿它和"期望间隔"比 ⇒ 时间一长**所有作业都被判停滞**,
        monitor 给每个作业发一条 critical —— 一屏假红,而真实停滞反而被埋掉。
        (教训㉘:假红和假绿同罪,都让人把力气花在错的地方。)
      ⇒ 必须按 `job_id` 查。顺带把 `print` 换成 logger:守护进程的 stdout
        不一定进 matrix.log,而"心跳写不进去"本身是该被看见的信号。
    """
    import time

    from sqlalchemy import select

    from app.db.models import JobHeartbeat
    from vendor._compat import get_logger

    _log = get_logger("scheduler")
    for i in range(3):
        try:
            with get_session_factory()() as db:
                row = db.scalars(select(JobHeartbeat).where(
                    JobHeartbeat.job_id == job_id)).first()
                if row:
                    row.last_run_at = datetime.now()
                else:
                    row = JobHeartbeat(job_id=job_id)
                db.add(row)
                db.commit()
            return
        except Exception as exc:  # noqa: BLE001 - 记账不许外抛
            if "locked" in str(exc).lower() and i < 2:
                time.sleep(0.8 * (i + 1))
                continue
            _log.warning("心跳写入失败(不影响作业本身):%s: %s", job_id, exc)
            return


def _job_fail(key: str, msg: str) -> None:
    """作业失败告警。★ `key` 带子任务粒度(如 `collect:tieba`)——
    贴吧采失败和知乎采失败是两条独立的命,混成一个 key 就会
    "知乎恢复了贴吧还在挂,告警却消失了"。

    告警服务按 (kind, key) 去重,同一处反复失败只累加 count,
    不会每 2 小时刷一遍屏。
    """
    from app.services.alerting import raise_alert

    try:
        with get_session_factory()() as db:
            raise_alert(db, "job_fail", key,
                        f"作业失败:{msg}"[:300], level="critical")
    except Exception as exc:  # noqa: BLE001 - 告警通道挂了不拖崩作业
        print(f"[monitor] 告警发送失败:{exc}")


def _job_ok(key: str) -> None:
    """★ 恢复确认:这一处跑成了就消警。不能只报坏不报好。"""
    from app.services.alerting import resolve_alert

    try:
        with get_session_factory()() as db:
            resolve_alert(db, "job_fail", key)
            # 跳过类告警也要能自己消 —— 否则"某天没号可用"会永远挂在看板上
            resolve_alert(db, "job_warn", key)
    except Exception:  # noqa: BLE001
        pass


def _report_resting(plat: str, when: str) -> None:
    """全部号在退避窗口：摘掉上一轮红牌，但**不再报 job_warn**。

    ★ 2026-11-24 §5.3：这是已排程的已知状态（窗口到期自动恢复），
    每两小时报一次"作业跳过"只是刷屏；但上一轮的 `job_fail`/`job_warn`
    标签写的是"采集失败"，必须摘掉，否则看板长期挂着一条假红牌。
    """
    print(f"[collect] {plat}: 可用号全部在 unhuman 退避期,本轮不采{when}")
    _job_ok(f"collect:{plat}")


def _job_warn(key: str, msg: str) -> None:
    """★ 作业**跳过**告警(2026-11-09)。

    与 `_job_fail` 的区别:跳过不是崩溃,是"这轮什么都没做,而且没人会知道"。
    以前 `_run_collect` 遇到没有 healthy 号只 `print`,日志翻过去的第二天
    素材库存见底才发现 —— 静默跳过比失败更危险,失败至少有堆栈。
    """
    from app.services.alerting import raise_alert

    try:
        with get_session_factory()() as db:
            raise_alert(db, "job_warn", key, f"作业跳过:{msg}"[:300],
                        level="warning")
    except Exception as exc:  # noqa: BLE001
        print(f"[monitor] 跳过告警发送失败:{exc}")


def _check_yield(key: str, plat: str, stat: dict | None) -> None:
    """★ 采集"跑成功但什么都没采到"也要报(2026-11-09)。

    `harvest` 不抛异常 ≠ 采到了东西:接口悄悄改字段、关键词被平台清空、
    出口被 302 到验证页 —— 都会返回 `rows: 0` 且一脸无辜。以前这种轮次
    只留一行 `logger.info`,素材库存见底时已经过了好几天。
    """
    if not isinstance(stat, dict):
        return
    rows = int(stat.get("rows") or 0)
    if rows == 0:
        _job_warn(key, f"{plat} 本轮采集 0 条(接口/关键词/出口可能有问题)")


def _clear_unhuman_if_open(hub, plat: str, acc) -> None:
    """采集成功 = 账号读侧**真的通了**，顺手撤掉 unhuman 告警并归零退避计数。

    ★ 为什么让采集来清（2026-11-20）：`clear_unhuman` 原来只在探针成功时调用，
      而探针本身要等退避窗口过期 —— 采集比探针更早、更频繁地摸到"通没通"。
      采集通了却不清账，会出现"人已经能正常读、看板上红色还挂着"的假告警。
    ★ 只在**有未清的账**时才写（`has_open_unhuman`）：否则一天 12 轮采集会写
      12 条 clear 事件，真正的转折点反而被稀释掉了。
    """
    if plat != "zhihu":
        return
    try:
        if hub.has_open_unhuman(acc.id):
            hub.clear_unhuman(acc)
            print(f"[collect] {plat}: 采集成功 → 撤 unhuman 告警,退避计数归零")
    except Exception as exc:  # noqa: BLE001 - 清账失败不许影响采集结果
        print(f"[collect] 清 unhuman 记录失败:{exc}")


def _run_collect() -> None:
    from app.services.account_hub import AccountHub
    from app.infra.credentials import credential_of
    from app.services.harvester import harvest
    from config.settings import get_settings

    st = get_settings()
    # ★ 采集词跟着赛道走(2026-11-06 赛道化):启用账号固定了什么赛道,
    #   就采什么赛道的关键词 —— 以前只用一份全局词,采回的素材域与账号
    #   画像域各玩各的,死料就是这么堆出来的。没启用账号/全未定赛道时
    #   内部自动退回全局兜底词,采集不会停。
    from app.services.tracks import collect_keywords

    with get_session_factory()() as db:
        kws = collect_keywords(db, st)
        # 贴吧:**匿名**就能采(M0 已验证 57% 带链率),不需要账号
        try:
            stat = harvest(db, "tieba", kws, "", st.tieba_detail_limit)
            _job_ok("collect:tieba")
            _check_yield("collect:tieba", "贴吧", stat)
        except Exception as exc:  # noqa: BLE001
            _job_fail("collect:tieba", str(exc)[:200])

        # 知乎 / 微博:**必须带登录态**。以前这里永远只采贴吧、
        # cookie 恒为空串 —— 两个平台的采集等于从来没被调度过。
        # 现在挑一个可用账号,用它的凭据 + 指纹 + 出口去采。
        hub = AccountHub(db)
        for plat, kind, lim in (("zhihu", "cookie", 20),
                                ("weibo", "sub", 20)):
            acc = None
            try:
                # ★ 只许 healthy 号采集(2026-11-09 修):以前 pick 会把
                #   need_verify 的号也算进来(rank 4,不在 HARMFUL_STATES)。
                #   实证后果:zh2 冷却期间,采集自动落到了「荷花世界」——
                #   一个**本身已被风控标记、等你手机验证**的号上,每次都
                #   403 报警,而且等于拿待验证号继续跑自动化,只会把标记
                #   加深。宁可这轮不采,也不能动用待验证号。
                cands = [a for a in hub.pick(platform=plat, n=5)
                         if a.state == "healthy"]
                if not cands:
                    print(f"[collect] {plat}: 没有 healthy 号,本轮跳过"
                          f"(不拿待验证/降级号采集)")
                    _job_warn(f"collect:{plat}",
                              f"{plat} 没有健康号,本轮不采集"
                              f"(待验证/已停用号不许采)")
                    continue
                # ★ 退避中的号不许碰(2026-11-20):被固定在 unhuman 通道的号,
                #   每采一次就是一次负面互动,**等于替它把限制续期**。以前这里
                #   直接取 cands[0] 硬撞,撞出 403 再报"登录态失效"——归因错,
                #   处置也就错(换 cookie 换出口都无效)。
                ready: list = []
                resting: list = []
                for a in cands:
                    until = hub.unhuman_until(a.id) if plat == "zhihu" else None
                    (resting if until else ready).append((a, until))
                if not ready:
                    earliest = min((u for _, u in resting if u), default=None)
                    when = f"，最早 {earliest:%m-%d %H:%M} 解退" if earliest else ""
                    # ★ 摘掉上一轮的 job_fail/job_warn,但不再报新的跳过告警:
                    #   退避是已知窗口,每轮重报只是在刷屏(§5.3)。
                    _report_resting(plat, when)
                    continue
                acc = ready[0][0]
                ck = credential_of(acc, kind)
                if not ck:
                    print(f"[collect] {plat}:「{acc.nickname or acc.label}」"
                          f"没有 {kind},跳过")
                    _job_warn(f"collect:{plat}",
                              f"{plat} 选中账号「{acc.nickname or acc.label}」"
                              f"缺 {kind} 凭据")
                    continue
                stat = harvest(db, plat, kws, ck, lim, account=acc)
                _job_ok(f"collect:{plat}")
                _check_yield(f"collect:{plat}", plat, stat)
                _clear_unhuman_if_open(hub, plat, acc)
            except Exception as exc:  # noqa: BLE001
                msg = str(exc)[:200]
                # ★ unhuman 单独处置(2026-11-20):这不是"登录态失效",换 cookie/
                #   换出口都无效。正确动作是**开退避窗口 + 停探测**,而且不再
                #   报一条 critical —— `account_unhuman` 已经为同一件事报过了,
                #   同一件事报两遍就是告警疲劳,人会开始忽略所有红色。
                if getattr(exc, "kind", "") == "unhuman":
                    try:
                        until = hub.mark_unhuman(
                            acc, note=f"采集 {plat} 撞 unhuman")
                        # 摘掉 `job_fail`：真实原因是"号被降权"，不是"作业崩了"。
                        # `account_unhuman` 那条 critical 已经由 mark_unhuman 报出，
                        # 两条红牌挂同一件事 = 告警疲劳。
                        _job_ok(f"collect:{plat}")
                        _job_warn(f"collect:{plat}",
                                  f"{plat} 采集撞 unhuman(读侧降权),已退避到 "
                                  f"{until:%m-%d %H:%M},期间不再请求;"
                                  f"需人工过 zhihu.com/account/unhuman")
                    except Exception as exc2:  # noqa: BLE001
                        _job_fail(f"collect:{plat}",
                                  f"unhuman 且退避记录失败:{exc2}")
                    continue
                # ★ 网络类瞬时失败重试一次（2026-11-20）：今天 10:04 那次
                #   `ConnectionResetError(10054)` 就是纯抖动 —— 采集一轮要打
                #   十几次请求，任何一次被中途掐断都算整轮失败，然后等 2 小时
                #   下一轮。重试一次就能消掉绝大多数这类噪音（unhuman/403 类
                #   **不重试**：那是确定性的，重试只是替它续期）。
                if getattr(exc, "kind", "") == "network":
                    try:
                        import time as _time

                        _time.sleep(2)
                        ck = credential_of(acc, kind)
                        stat = harvest(db, plat, kws, ck, lim, account=acc)
                        _job_ok(f"collect:{plat}")
                        _check_yield(f"collect:{plat}", plat, stat)
                        _clear_unhuman_if_open(hub, plat, acc)
                        print(f"[collect] {plat}: 网络抖动,重试一次成功")
                        continue
                    except Exception as exc4:  # noqa: BLE001
                        msg = f"{msg} | 重试仍失败:{str(exc4)[:150]}"
                # ★ cookie 漂移自愈(2026-11-09):微博"登录失效"35 轮的真因
                #   是库里那份 cookie 比浏览器里的旧(SUB 90 vs 94 字),
                #   平台只认浏览器那份。撞鉴权类失败 → 抄一次 + 重试一次,
                #   **只自愈一次**(第二发再失败就照实报警,不许无限重试)。
                healed = False
                try:
                    from app.services.cookie_sync import (
                        looks_like_auth_failure, sync_one)
                    if acc is not None and looks_like_auth_failure(exc):
                        info = sync_one(acc)
                        print(f"[collect] {plat}: 凭据自愈 → {info}")
                        healed = "已回写" in info
                except Exception as exc2:  # noqa: BLE001
                    print(f"[collect] 凭据自愈失败:{exc2}")
                if healed:
                    try:
                        ck = credential_of(acc, kind)
                        stat = harvest(db, plat, kws, ck, lim, account=acc)
                        _job_ok(f"collect:{plat}")
                        _check_yield(f"collect:{plat}", plat, stat)
                        _clear_unhuman_if_open(hub, plat, acc)
                        continue
                    except Exception as exc3:  # noqa: BLE001
                        msg = f"{msg} | 自愈后重试仍失败:{str(exc3)[:150]}"
                _job_fail(f"collect:{plat}", msg)
                # ⚠️ 这里**故意不回写账号状态**:微博撞的是"凭据漂移"不是"号死了",
                #   按错误串判 expired 会把能发帖的号白白停掉(同日试过又撤)。


def _run_bridge() -> None:
    from app.services.pan_bridge import bridge_pending, recover_missing_codes
    from app.services.pan_library import sync_stale_pans

    with get_session_factory()() as db:
        try:
            # ★ 补码自愈(2026-11-04):缺码链不会自愈("补码后才会重试"),
            #   只会越积越多。每轮先从源帖正文回挖提取码,挖到就复位重试。
            fixed = recover_missing_codes(db)
            if fixed:
                print(f"[bridge] 补码:从源帖正文挖回 {fixed} 条提取码,已复位重试")
        except Exception as exc:  # noqa: BLE001
            _job_fail("bridge:recover_codes", str(exc)[:200])
        try:
            # ★ 盘库先行(2026-11-05,用户要求"先检索网盘里有什么再转存"):
            #   判重第 2 层靠 pan_files 索引,索引不同步 = 对盘里已存的东西全瞎。
            #   sync_stale_pans 内部按 2h 节流,不是每轮都走全盘。
            syncs = sync_stale_pans(db)
            for r in syncs:
                if r.get("ok"):
                    # ★ 成功要摘掉这一盘的告警(2026-11-20):以前 key 是
                    #   `bridge:sync_baidu`,而成功时只有 `_job_ok("bridge")`
                    #   —— key 对不上,那条 critical 就永远摘不掉。偏偏它下面
                    #   已经有 `partial` 这条"其实拿到数据了"的路径。
                    _job_ok(f"bridge:sync_{r.get('kind')}")
                    print(f"[bridge] 盘库:{r['kind']} 索引 {r.get('indexed', 0)} 项"
                          f"(上次同步 {r.get('age_h_before', '?')}h 前)"
                          + (f" ⚠ {r.get('failed_dirs')} 个目录列不动,索引不完整"
                             if r.get("partial") else ""))
                elif r.get("ok") is False:
                    _job_fail(f"bridge:sync_{r.get('kind')}",
                              (r.get("reason") or "")[:200])
                else:
                    # ★ 2026-12-02 修:`ok=None` 是「索引还新,这轮跳过」
                    #   (sync_stale_pans 的 2h 节流),**不是失败**。
                    #   以前这条分支什么都不做 ⇒ 上一轮的红牌永远摘不掉:
                    #   号补上了、同步其实好着,自检的 last_round 却一直红,
                    #   人看到的就是「加了号还是报没号」(用户实拍那一幕)。
                    #   跳过 = 这一轮没有失败证据,旧告警该摘(第 9 条纪律:
                    #   条件消失就转绿,别等任务真跑成功)。
                    _job_ok(f"bridge:sync_{r.get('kind')}")
        except Exception as exc:  # noqa: BLE001
            _job_fail("bridge:sync_pan", str(exc)[:200])
        try:
            print("[bridge]", bridge_pending(db, n=10))
            # ★ 资料站导航页刷新(2026-11-06 去链化配套):知乎正文不再带链,
            #   网盘链的出口全在"主页简介的资料站"(导航页)。每轮重渲染,
            #   内容变了(md5 不同)才 scp 部署 —— 失败只告警,不拖垮 bridge。
            import hashlib

            from app.infra.tools_bridge import (OUT_FILE, deploy as _nav_deploy,
                                            generate as _nav_generate)
            _nav_generate()
            digest = hashlib.md5(OUT_FILE.read_bytes()).hexdigest()
            stamp = OUT_FILE.parent / ".deployed_md5"
            changed = (not stamp.exists()
                       or stamp.read_text(encoding="utf-8").strip() != digest)
            if changed:
                _nav_deploy()
                stamp.write_text(digest, encoding="utf-8")
                print("[bridge] 资料站导航页已重新部署")
        except Exception as exc:  # noqa: BLE001
            _job_fail("bridge", str(exc)[:200])
        try:
            # ★ 知乎问题位播种(2026-11-06 回答型内容配套):回答 URL 协议
            #   解析成问题位入 targets,plan() 自动把回答位排进候选。每轮
            #   限 12 条(礼貌纪律),解析进度写回 source_posts.forum_name。
            from app.services.question_targets import (pending_count,
                                                       resolve_pending)
            left = pending_count(db)
            if left:
                made = resolve_pending(db)
                if made > 0:
                    print(f"[bridge] 问题位播种:新建 {made},"
                          f"剩余 {pending_count(db)}")
                elif made < 0:
                    print("[bridge] 问题位播种:无知乎 cookie,本轮跳过")
        except Exception as exc:  # noqa: BLE001
            _job_fail("bridge:question_targets", str(exc)[:200])
        _job_ok("bridge")


def _run_plan() -> None:
    from app.services.publisher import schedule as _sched
    from app.services.strategist import (AUTONOMY, Strategist, autonomy_level,
                                         ensure_persona_materials)
    from config.settings import get_settings

    st = get_settings()
    level = autonomy_level(st.agent_autonomy)
    with get_session_factory()() as db:
        # ★ 画像对齐补料(2026-11-04):素材域与账号画像域错位会让 plan()
        #   恒空(实测 4 条 pending 全是影视/设计,4 个号画像全是考研)。
        #   补料失败不拦计划 —— 有库存照样能出计划。
        try:
            made = ensure_persona_materials(db)
            if made:
                print(f"[plan] 画像对齐补料:新生成 {made} 条素材")
        except Exception as exc:  # noqa: BLE001
            _job_fail("plan:refill", str(exc)[:200])
        # ★ 干货配比补料(2026-11-06 同行配方一):配比未达标且库存为 0
        #   时 LLM 现写纯干货入库,plan() 的硬闸才有货可挑
        try:
            from app.services.drygoods import ensure_drygoods
            made_dry = ensure_drygoods(db, st)
            if made_dry:
                print(f"[plan] 干货工坊:现写 {made_dry} 条纯干货(配比补齐)")
        except Exception as exc:  # noqa: BLE001
            _job_fail("plan:drygoods", str(exc)[:200])
        try:
            plans = Strategist(db).plan(n=5, autonomy=level)
        except Exception as exc:  # noqa: BLE001
            _job_fail("plan", str(exc)[:200])
            return
        _job_ok("plan")
        if not plans:
            print(f"[plan] 没有可排的计划(自主度 {level} "
                  f"{AUTONOMY[level]['name']}:{AUTONOMY[level]['desc']})")
            return
        if not AUTONOMY[level]["auto_account"]:
            # ★ L0/L1:账号这一票在人手里。**只把计划备好,不排任务** ——
            #   自动排了就等于把"用哪个号"也替人决定了。
            print(f"[plan] {len(plans)} 条计划待人工确认(自主度 {level}),"
                  f"未排任务。确认入口:POST /api/pipeline/confirm")
            return
        try:
            _sched(db, plans)
            print(f"[plan] 已排 {len(plans)} 条(自主度 {level})")
            _job_ok("plan:schedule")
        except Exception as exc:  # noqa: BLE001
            _job_fail("plan:schedule", f"排任务失败:{exc}"[:200])


def run_task(db, t, st=None) -> tuple[str, object]:
    """执行一条发帖任务(调度器与 API 手动触发**共用**这一份逻辑)。

    ★ 为什么抽出来:API 的 `POST /pipeline/publish/{id}` 以前自己写了一份
    "publish → 落终态",没有 running、没有退避重排、没有孤儿检查 ——
    第三轮在调度器里修的闭环,手动点的任务一条都没享受到。
    两份实现 = 两份都会过时的纪律,抽成一份才守得住。

    返回 `(终态, PublishResult|None)`。终态 `pending` = 瞬时失败已退避重排。
    """
    from app.db.models import Account, Material, Target
    from app.services.publisher import publish as _pub
    from config.settings import get_settings

    st = st or get_settings()
    acc = db.get(Account, t.account_id)
    mat = db.get(Material, t.material_id)
    tgt = db.get(Target, t.target_id) if t.target_id else None
    if not acc or not mat:
        # ★ 以前这里是 continue / API 里干脆没有 → 任务永远 pending,
        #   或把 None 传进 publish 让门禁 AttributeError 500
        t.status = "failed"
        t.fail_reason = (f"关联缺失(account={t.account_id},"
                         f"material={t.material_id})")[:200]
        t.retry_count = int(t.retry_count or 0) + 1
        db.add(t)
        db.commit()
        return t.status, None
    # ★ 先置 running 再发。并发上限 `can_start_post` 数的是 running,
    #   不置就等于 `matrix_post_concurrent` 永远形同虚设。
    # ★ 同时落"发帖意图"标记(P1):崩溃恢复靠它区分"还没开始发"与
    #   "发了但结果未知",后者绝不自动重发。所有终态分支都会覆盖 fail_reason,
    #   所以这个标记只在进程真死在 _pub() 中途时残留。
    t.status = "running"
    t.fail_reason = f"{_ATTEMPT_PREFIX}{uuid.uuid4().hex}⟧"
    db.add(t)
    db.commit()
    res = None
    try:
        # ★ 传 task:结果回流要能追到素材,不然老虎机收不到更新
        res = _pub(db, acc, mat, tgt, task=t)
    except Exception as exc:  # noqa: BLE001
        t.status = "failed"
        t.fail_reason = str(exc)[:200]
        t.retry_count = int(t.retry_count or 0) + 1
    else:
        err = (res.error or "") if res else "publish 返回空"
        if res and res.ok:
            t.status = "done"
            t.fail_reason = ""
        elif err.startswith(LATER_PREFIXES):
            # ★ 出口级拦截（验证码墙）：账号分文不动，任务小时级重排 ——
            #   出口轮换是小时级的事，拿分钟级退避去撞只会把同一堵墙撞穿，
            #   而且每次撞都是一次真实的写请求（更像脚本）。
            # ★ 独立预算(2026-11-20):这类失败不吃瞬时的 5 次额度,见 `_LATER_MAX_TRIES`。
            t.fail_reason = ("出口被要求人机验证,等冷却后重试:"
                             + err[:160])[:400]
            _reschedule(db, t, st, base_s=_LATER_BASE_S, cap=_LATER_MAX_TRIES)
        elif err.startswith(TRANSIENT_PREFIXES):
            # ★ 日额满是"今天不行",不是"现在不合适"(2026-11-09):
            #   退避链路是 5min→10min→…→2h,可额度要到次日才恢复 ——
            #   一路撞到 max_retries 被 cancel,任务本身却毫无问题。
            #   计划一次会给单号排多条(库存 4 条就排 4 条),不区分的话
            #   后几条全被自己的日额烧成 cancelled。
            if "已达上限" in err:
                _defer_next_day(db, t)
            else:
                # ★ 瞬时失败(gate:/rate:)判死 = 把"现在不合适"当成"永远不合适"
                _reschedule(db, t, st)
        else:
            t.status = "failed"
            t.fail_reason = err[:200]
            t.retry_count = int(t.retry_count or 0) + 1
    db.add(t)
    db.commit()
    return t.status, res


#: ★ 彩排红灯里"本来就这样"的那几类(2026-11-20)。它们不是故障:
#:   - 休息日/静默时段  = 拟人节律自己排的
#:   - 已达上限/冷却中  = 平台日限和熔断在设计内
#:   - 发育不足         = 新号还没养够,时间到了自然会好
#:   这些**只写日志不告警**。实证:11-16~11-19 同一个号因为"休息日"被
#:   拦了 4 次,留下 4 条 warning —— 运营看到只会去查一个不存在的问题,
#:   而真正的 `account_unhuman`(critical)就埋在这堆噪音里。
_PREFLIGHT_RHYTHM = ("休息日", "已达上限", "冷却中", "静默时段",
                     "发育不足", "warm_level",
                     # ★ 距上次发帖间隔(2026-12-01):纯节律,等 post_interval_min
                     #   就自愈。原代码把它当告警类,任务#99 被拦一次就报一条
                     #   warning,而真正的问题(出口墙/unhuman)被埋在噪音里。
                     "距上次发帖",
                     # ★ 出口验证码墙(2026-11-20):这是**环境**状态,自愈靠
                     #   出口轮换。它自己那条 warning 已经由 `note_egress_wall`
                     #   落过了,彩排再报一次就是同一件事的副本。
                     "出口冷却")


def _is_rhythm(why: str) -> bool:
    return any(k in (why or "") for k in _PREFLIGHT_RHYTHM)


def _preflight_gate(db, t) -> bool:
    """发前彩排:红灯则挂起任务 6h 并告警,返回 False(本轮不发)。

    ★ 只在**首次尝试**调用(`retry_count == 0`)。彩排的 L2 探针是一枚真实
      请求,重试轮反复打等于给账号叠非业务请求特征 —— 观测也是有成本的。
    ★ 彩排自己出错**放行但告警**(2026-11-24):它是旁路观测,不能变成发帖
      链路的新单点故障;但静默放行等于"观测坏了假装观测过"(审计 #5),
      所以必须落一条 `preflight_error` 让失败可追。告警自身异常才吞。
    """
    from app.db.models import Account, Material, Target
    from app.services.alerting import raise_alert
    from app.services.preflight import inspect

    try:
        acc = db.get(Account, t.account_id)
        mat = db.get(Material, t.material_id)
        if acc is None or mat is None:
            return True
        target = db.get(Target, t.target_id) if t.target_id else None
        res = inspect(db, acc, mat, target, t.id)
        if res["bad"] == 0:
            # ★ 2026-11-27 补:彩排转绿就摘告警,不等"发帖成功"。
            #   死锁复盘:`preflight_fail` 只在 status=="done" 时摘,而红灯时
            #   `_run_publish` 直接 continue、run_task 根本不执行 —— 只要
            #   红灯持续,告警就永远摘不掉。重探刷新判决/换链后彩排本轮已绿,
            #   这件事本身就该让告警恢复(告警是"当前状态",不是"历史记录")。
            _resolve_preflight(db, t)
            return True
        bads = [f"{r['layer']} {r['title']}:{r['detail']}"
                for r in res["rows"] if r["level"] == "BAD"]
        why = "; ".join(bads)[:300]
        name = acc.nickname or acc.label
        # ★ 休息日的红灯**日内不会自愈**:统一 +6h 只会 6 小时后再撞同一堵
        #   墙,一路挂到第二天。这类直接落到下一个非休息日的 09:00±抖动。
        from app.services.publisher import next_post_day
        if "休息日" in why:
            t.scheduled_at = next_post_day(acc, db)
            t.fail_reason = f"发前彩排红灯,顺延到下一个非休息日:{why}"[:400]
        elif "距上次发帖" in why:
            # ★ 间隔类红灯按**实际要等多久**顺延(2026-12-01)。
            #   旧逻辑一律 +6h:任务#99「距上次发帖仅 0s」被推到次日黄金
            #   窗口,而 post_interval_min=1800(30min) 其实半小时后就能发 ——
            #   微博每天 5 条额度,硬生生丢掉一整天。
            #   这里按配置算出还需等的秒数(不碰 FROZEN 的 post_interval_min
            #   本身,只是读它),上限 2h 防止异常值把任务推太远,落点仍过
            #   `next_prime_time` 的平台窗口。
            from app.services.publisher import next_prime_time
            from config.settings import get_settings

            _need_s = int(get_settings().post_interval_min)
            # 文案形如「距上次发帖仅 0s」—— 间隔没走完,等满配置值即可;
            # 解析失败也按满额等(保守),绝不短于门禁要求的间隔。
            _wait_s = max(60, min(_need_s, 2 * 3600))
            t.scheduled_at = next_prime_time(
                acc, datetime.now() + timedelta(seconds=_wait_s))
            t.fail_reason = (
                f"发前彩排红灯,按间隔顺延 {_wait_s}s:{why}")[:400]
        else:
            # ★ 落点仍要过平台窗口(2026-11-16):+6h 是"过一会儿",不是
            #   "随便挑个时刻"。以前这里直接写 now+6h,顺着一条非窗口的
            #   起点再推 6 小时,永远回不到黄金窗口。
            from app.services.publisher import next_prime_time
            t.scheduled_at = next_prime_time(
                acc, datetime.now() + timedelta(hours=6))
            t.fail_reason = f"发前彩排红灯,挂起 6h:{why}"[:400]
        db.add(t)
        db.commit()
        if _is_rhythm(why):
            # 节律类:只留日志,不占告警位(见 `_PREFLIGHT_RHYTHM`)
            print(f"[publish] 彩排节律红灯,任务#{t.id}({name})顺延:{why}")
            return False
        print(f"[publish] 彩排红灯,任务#{t.id}({name})挂起:{why}")
        try:
            # ★ key 按**账号**聚合(2026-11-20):以前是 `str(t.id)`,同一个号
            #   一天被拦 4 次就开 4 条告警,数字看着吓人但其实是同一件事。
            #   聚合后只累加 count,一眼看出"哪个号在反复被拦"。
            raise_alert(db, "preflight_fail", str(acc.id),
                        f"「{name}」发前彩排未过:{why}", level="warning")
        except Exception:  # noqa: BLE001
            pass
        return False
    except Exception as exc:  # noqa: BLE001
        # ★ 2026-11-24 修(审计 #5):原来这里只 print 一行就 `return True`,
        #   L2 登录态/L3 外链撞题任一抛错都当"彩排通过" —— 典型的
        #   "观测坏了假装观测过"。但也不能因旁路观测挂掉就停发帖(那才是
        #   新单点故障)。折中:**放行但必须落可见告警** —— 失败可追,
        #   不再静默。告警自身异常照样吞(不能让告警把发帖也带崩)。
        print(f"[publish] 彩排自身异常(放行但告警):{type(exc).__name__} {exc}")
        try:
            _aid = str(getattr(t, "account_id", "?") or "?")
            raise_alert(db, "preflight_error", _aid,
                        f"任务#{getattr(t, 'id', '?')} 发前彩排自身抛异常,"
                        f"已放行但要人工查:{type(exc).__name__}: {str(exc)[:160]}",
                        level="warning")
        except Exception:  # noqa: BLE001 - 告警失败绝不带崩发帖
            pass
        return True


def _resolve_preflight(db, t) -> None:
    """这个号彩排转绿 / 任务真发成功 → 摘掉挂着的彩排告警。

    ★ 2026-11-20 补:`preflight_fail` 以前**只报不摘** —— 告警表里 6 条
      一直挂着 unresolved,而其中几个任务早就发出去了。只报不恢复,
      运营就没法用"未解决告警"当待办清单。
    ★ 2026-11-27 补:调用点从"仅发帖成功"扩到"彩排转绿"。红灯时任务被
      挂起、run_task 不执行,若只在 done 时摘,告警原因消失(重探/换链)后
      仍永远挂着 —— 贴吧 #4 卡了 3 天就是这么来的。告警表达的是**当前
      状态**,原因没了就该恢复。
    """
    try:
        from app.services.alerting import resolve_alert

        resolve_alert(db, "preflight_fail", str(t.account_id))
    except Exception:  # noqa: BLE001 - 摘告警失败不许影响发帖结果
        pass


def _run_publish() -> None:
    from sqlalchemy import select

    from app.db.models import PublishTask
    from config.settings import get_settings

    st = get_settings()
    now = datetime.now()
    with get_session_factory()() as db:
        due = db.scalars(select(PublishTask).where(
            PublishTask.status == "pending",
            PublishTask.scheduled_at <= now).limit(3)).all()
        for t in due:
            # ★ 发前彩排(2026-11-09):发一次的成本远高于彩排 —— 封号不可逆。
            #   11-04 贴吧首帖即封、11-08 知乎编辑器找不到,都是"发之前零观测"。
            if int(t.retry_count or 0) == 0 and not _preflight_gate(db, t):
                continue
            status, _res = run_task(db, t, st)
            # ★ 发成功就摘掉这个号的彩排告警(2026-11-20,见 `_resolve_preflight`)
            if status == "done":
                _resolve_preflight(db, t)


def _next_active_time(dt: datetime, st) -> datetime:
    """把重试时刻挪出静默时段:落在静默段的推到静默结束 + 0~40min 抖动。

    ★ 2026-11-14。出口级拦截走 4h 基数退避(19:50 → 23:50 → 03:50…),
      后几次必然落进 01:00-07:00 静默段。那里 Gate 一律拦"静默时段",
      于是每次重试都**注定失败**,却照样消耗一次 `publish_max_retries` ——
      任务就是这样在凌晨 3 点被拖到 cancelled 的。
      与"休息日挂 6h"同一条纪律:注定失败的时间点,不配消耗重试次数。
    """
    import random

    from app.services.bionic import in_quiet_hours

    if not in_quiet_hours(dt, st):
        return dt
    hi = int(st.quiet_to_hour) % 24
    cand = dt.replace(hour=hi, minute=0, second=0, microsecond=0)
    if cand <= dt:
        cand += timedelta(days=1)
    return cand + timedelta(minutes=random.randint(0, 40))


def _reschedule(db, t, st, base_s: float | None = None,
                cap: int | None = None) -> None:
    """瞬时失败 → 指数退避重排,不判死。超过上限转终态。

    `base_s` 给"等环境变化"那类失败用（出口级验证码墙 = 4h 基数），
    其余仍走 5 分钟基数。
    `cap` 给这类失败自己的重试上限（默认 `publish_max_retries`）。
    ★ 出口级超限落 `failed` 而不是 `cancelled`(2026-11-20):`cancelled` 在
      这套系统里读作"计划层主动放弃/重复",而这里是"环境一直不恢复"——
      需要有个人去换出口,归类不同,处置也不同。
    ★ 算出的落点若在静默段,推到静默结束(见 `_next_active_time`)。
    """
    import random

    t.retry_count = int(t.retry_count or 0) + 1
    limit = int(cap or st.publish_max_retries)
    if t.retry_count > limit:
        t.status = "failed" if cap else "cancelled"
        t.fail_reason = (f"{'出口连续不恢复' if cap else '重试'} "
                         f"{t.retry_count - 1} 次仍未成功,停止重试"
                         + ("(需换出口)" if cap else ""))[:200]
        return
    base = float(base_s or _RETRY_BASE_S)
    delay = min(base * (2 ** (t.retry_count - 1)), max(base, _RETRY_MAX_S))
    delay *= random.uniform(0.8, 1.2)      # ★ 抖动:禁止固定间隔(机器特征)
    cand = _next_active_time(datetime.now() + timedelta(seconds=delay), st)
    # ★ 落点还要按平台黄金窗口校正(2026-11-16):退避只保证"不撞静默段",
    #   不保证"落在该平台活跃时段"。实测微博 21:00-22:40 的窗口被重排路径
    #   整体绕开,实际全落在上午 09:2x-09:40。
    from app.db.models import Account
    from app.services.publisher import next_prime_time

    acc = db.get(Account, t.account_id)
    if acc is not None:
        cand = next_prime_time(acc, cand)
    t.scheduled_at = cand
    t.status = "pending"
    t.fail_reason = (t.fail_reason or "")[:180]


def _defer_next_day(db, t) -> None:
    """日额满 → 顺延到**次日同时段**(带抖动),**不消耗重试次数**。

    ★ 与 `_reschedule` 的区别就是语义:退避是"过一会儿再试",顺延是
      "今天没名额了,明天同一时段再来"。额度按自然日恢复(知乎按滚动
      24h,顺延一天同样安全),拿分钟级退避去试探额度是纯浪费请求。
    ★ 抖动 ±:同号多条顺延后不能全落在同一分钟 —— 那是机器特征。
    ★ 2026-11-16:落点仍要过平台窗口 —— 原时段未必在窗口内(排程被顺延过
      一次就漂了),"次日同时段"会把错误时段原样复制到第二天。
    """
    import random

    from app.db.models import Account
    from app.services.publisher import next_prime_time

    base = t.scheduled_at or datetime.now()
    cand = base + timedelta(days=1, minutes=random.randint(-25, 45))
    acc = db.get(Account, t.account_id)
    if acc is not None:
        cand = next_prime_time(acc, cand)
    t.scheduled_at = cand
    t.status = "pending"
    t.fail_reason = "当日额度已满,顺延次日(不计重试)"


def _recover_stale_running() -> int:
    """★ 崩溃恢复:上次进程死在 publish 中途,任务会永远卡在 running ——
    既不会被捞起来重发,又会一直占着并发上限。启动时分类处理。

    ★ 2026-11-24 架构审查 P1:以前无条件 running→pending,若进程恰好死在
      "远端已发成功、本地未落 PublishedPost"的窗口,重启会**再发一遍**(双帖)。
      现在按三态分流:
      - 已落 `PublishedPost`(task_id 指回本任务) ⇒ 其实发成功了,标 done,不重发;
      - 无落库但带"发帖意图"标记 ⇒ 远端结果**未知**,保守标 cancelled 等人工核对,
        宁可少发一条也不冒双帖风险(风控语境下双帖 = 举手说自己是脚本);
      - 无标记(running 但还没进 `_pub`) ⇒ 真的没开始发,安全回 pending。
    """
    from sqlalchemy import select

    from app.db.models import PublishTask, PublishedPost

    with get_session_factory()() as db:
        rows = db.scalars(select(PublishTask).where(
            PublishTask.status == "running")).all()
        posted_task_ids = set(db.scalars(
            select(PublishedPost.task_id).where(
                PublishedPost.task_id.in_([t.id for t in rows] or [0]))).all())
        n_done = n_hold = n_retry = 0
        for t in rows:
            if t.id in posted_task_ids:
                # 远端已成功且本地已落库:只是没来得及标终态
                t.status = "done"
                t.fail_reason = ""
                n_done += 1
            elif (t.fail_reason or "").startswith(_ATTEMPT_PREFIX):
                # 发了但结果未知:绝不自动重发
                t.status = "cancelled"
                t.fail_reason = "进程中断于发帖中,结果未知(未落发布记录),需人工核对后手动重发"
                n_hold += 1
            else:
                t.status = "pending"
                t.fail_reason = "进程中断,已自动恢复待发"
                n_retry += 1
            db.add(t)
        db.commit()
        if n_done or n_hold:
            print(f"[scheduler] 崩溃恢复:done={n_done} 待人工核对={n_hold} "
                  f"重排={n_retry}")
        return len(rows)


def _run_warm() -> None:
    from app.services.warmer import warm_round

    with get_session_factory()() as db:
        print("[warm]", warm_round(db))


def _run_survival() -> None:
    from app.services.survival import sweep

    with get_session_factory()() as db:
        print("[survival]", sweep(db, limit=50))


def _run_bump() -> None:
    from sqlalchemy import select

    from app.db.models import Account, PublishedPost
    from app.services.publisher import auto_bump

    with get_session_factory()() as db:
        # ★ 2026-11-10 两处修正:
        #   ① **按发布时间倒序**。原来是无序 limit(5),旧帖(甚至已停用号的帖)
        #      会永久占住前 5 个名额,新帖永远排不到 —— 今天 14:21 之前
        #      微博那条帖就是这么被"饿"着的(前面压着「愚夫愚妇雨」的帖,
        #      而那个号 state=banned,每轮都静默 return None)。
        #   ② **在 SQL 里就滤掉不可用账号**。顶帖也是写操作,拿 banned /
        #      need_verify 的号去试,除了给平台送一条"这个 IP 还在动这个号"
        #      的信号,没有任何收益。
        #   名额仍取 10 条:间隔闸(24h)会把大部分挡掉,留点余量给多号并行。
        # ★ 上限 5 → 2(2026-11-23):各平台真实上限是 1~2
        #   (`publisher._BUMP_MAX`),SQL 只是粗筛,取其中最大值即可 ——
        #   微博的帖子会多进一次循环,由 `auto_bump` 内部按平台挡回,无害。
        rows = db.scalars(select(PublishedPost)
                          .join(Account, Account.id == PublishedPost.account_id)
                          .where(PublishedPost.alive.is_(True),
                                 PublishedPost.bump_count < 2,
                                 Account.enabled.is_(True),
                                 Account.state == "healthy")
                          .order_by(PublishedPost.published_at.desc())
                          .limit(10)).all()
        for p in rows:
            try:
                auto_bump(db, p)
            except Exception as exc:  # noqa: BLE001
                print(f"[bump] 失败:{exc}")


#: ★ 需要**人**才能解救的状态(系统自己救不回来):等冷却或重新登录
#: 卡死状态(要人救)。★ 不含 banned:停用有自己的 critical 告警
#: (`account_banned`),两边都报只会让同一条事实占两条告警位。
_STUCK_STATES = ("restricted", "rate_limited", "need_verify", "expired",
                 "captcha")


def _run_audit() -> None:
    """行为审计:风控号自动下调发帖权重,**健康号逐步恢复**。

    ★ 只减不增是个陷阱:号被 rate_limited 一次权重砍半,人重新登录恢复
    healthy 之后权重永远残废,选号时永久劣势 —— 一次惩罚变成无期徒刑。
    恢复刻意放慢(每轮 +0.1,12h 一轮 ≈ 5 轮才回到 1.0),让"刚放出来"的号
    仍然低调一段时间。

    ★ 顺带做两件事(以前没人做):
      1. 卡死的号要**报警**。号进 expired/rate_limited 之后矩阵规模是悄悄缩水的 ——
         dashboard 上有数字,但没人每天去数。而这类状态**只有人能救**(重新登录),
         不报出来就等于这批号被静默除名。
      2. 已恢复的旧告警要清。alerts 表只增不减,跑一年就变垃圾场。
      3. ★ PostMetric 快照保留期清理(2026-10-26 夜审第 1 轮):三平台 probe
         全接后快照按天涨,同一个病第二度发作,同一味药。
    """
    from sqlalchemy import select

    from app.db.models import Alert
    from app.services.account_hub import AccountHub
    from app.services.alerting import active_alerts, raise_alert, resolve_alert
    from app.services.survival import prune_metrics
    from config.settings import get_settings

    with get_session_factory()() as db:
        hub = AccountHub(db)
        stuck: dict[str, tuple[str, str]] = {}
        for a in hub.all():
            w = float(a.post_weight or 1.0)
            if a.state in ("restricted", "rate_limited"):
                a.post_weight = round(max(0.1, w * 0.5), 3)
            elif a.state == "healthy" and w < 1.0:
                a.post_weight = round(min(1.0, w + 0.1), 3)
            if a.state in _STUCK_STATES:
                # ★ 存 (状态, 昵称):告警文案要用昵称指代账号(2026-11-09
                #   用户约定)—— "账号#2" 对不上 App 里那个人,看到也不知道是谁
                stuck[str(a.id)] = (a.state, a.nickname or a.label or f"#{a.id}")
            db.add(a)
        db.commit()

        for aid, (state, name) in stuck.items():
            from app.services.account_hub import VERIFY_PROBE_HINT
            hint = (f";{VERIFY_PROBE_HINT}" if state == "need_verify" else "")
            raise_alert(db, "account_stuck", aid,
                        f"「{name}」(# {aid})状态={state},系统救不回来 —— "
                        f"需等冷却或人重新登录(入口:POST /api/accounts/{aid}/relogin)"
                        f"{hint}",
                        level="warning")
        # ★ 恢复确认:号回到可用态就消警(不能只报坏不报好)
        for a in active_alerts(db):
            if a.kind == "account_stuck" and a.key not in stuck:
                resolve_alert(db, "account_stuck", a.key)

        # 已恢复满 30 天的旧告警清掉,别让表无限长
        cutoff = datetime.now() - timedelta(days=30)
        olds = db.scalars(select(Alert).where(
            Alert.resolved_at.is_not(None), Alert.resolved_at < cutoff)).all()
        for a in olds:
            db.delete(a)
        if olds:
            db.commit()
            print(f"[audit] 清理已恢复满 30 天的告警 {len(olds)} 条")

        # ★ PostMetric 快照保留期清理(每帖最新一条永留,见 prune_metrics)
        st = get_settings()
        n = prune_metrics(db, st)
        if n:
            print(f"[audit] 清理超 {st.post_metric_retain_days} 天的帖子快照 "
                  f"{n} 条")


def _run_monitor() -> None:
    """★ 心跳巡检:`JobHeartbeat` 只写不读 = 白写。

    "该来没来"本身就是信号(调度器纪律第一条)—— 作业不来的常见原因
    (进程被杀 / 调度器没起来 / 作业抛异常没落心跳)比作业报错更危险,
    因为它是**静默**的:采集停了三天,日志里一片安宁。
    """
    from app.services.alerting import active_alerts, raise_alert, resolve_alert

    now = datetime.now()
    with get_session_factory()() as db:
        stalled = stalled_jobs(db, now)
        for job_id, gap, interval in stalled:
            raise_alert(db, "job_stalled", job_id,
                        f"作业 {job_id} 已 {gap:.0f} 分钟没心跳"
                        f"(期望 ≤{interval} 分钟)—— 调度可能停了",
                        level="critical")
        # ★ 恢复确认:心跳回来了就消警。只报坏不报好 = 运营学会无视告警
        live = {j for j, _, _ in stalled}
        for a in active_alerts(db):
            if a.kind == "job_stalled" and a.key not in live:
                resolve_alert(db, "job_stalled", a.key)

        # ★ 素材供给水位(2026-11-19):跟在心跳巡检里而不是新开作业 ——
        #   它每 10 分钟一轮,正好是"该报的报、该撤的撤"需要的频率,而
        #   新开一个 cron 只会让作业表更长(多一个需要被监视的心跳)。
        #   ⚠️ 必须 try 包住:水位算错**不许**把心跳巡检带崩 ——
        #     那会让 `job_stalled` 一起失效,一个小功能拖垮主告警。
        try:
            from app.services import supply

            d = supply.check(db)
            if d["overall"] in ("tight", "starved"):
                print("[monitor] 素材水位 " + d["overall_cn"] + ":"
                      + ";".join(f"{i['domain']}/{i['platform']} "
                                 + ("无消耗" if i["days_left"] is None
                                    else f"剩 {i['days_left']} 天")
                                 for i in d["items"] if i["level"] != "ok"))
        except Exception as exc:  # noqa: BLE001
            print(f"[monitor] 供给水位巡检失败(不影响心跳):{exc}")


def _run_attribution() -> None:
    """每日定性归因(9:00)。★ LLM 不在场时**不造假建议** ——
    只把数据摘要落日志,建议栏留空。单次 LLM 输出只是"一个看法",
    拿它直接改规则等于把系统交给一次幻觉(adopt 双门槛就是防这个)。
    """
    from app.services.strategist import Strategist
    from config.settings import get_settings
    from app.infra.license import llm_credentials

    st = get_settings()
    with get_session_factory()() as db:
        s = Strategist(db)
        d = s.digest()
        if not (st.llm_base_url and st.llm_api_key) and llm_credentials() is None:
            print(f"[attribution] 未配置 LLM,只落数据摘要:{list(d)}")
            return
        try:
            r = s.llm_attribution(d)
            print(f"[attribution] 归因完成:{len(r.get('suggestions', []))} 条建议"
                  f"入库(需过 adopt 双门槛才可采纳)")
            _job_ok("attribution")
        except Exception as exc:  # noqa: BLE001
            _job_fail("attribution", str(exc)[:200])


def _run_panhealth() -> None:
    """★ 网盘链路自检(2026-10-20):只读,每天翻一遍"看着在跑其实空转"。

    与 `pan_bridge` 的分工:那条链负责**做**,这一条负责**确认做的是真的**。
    判据表见 `pan_health.run_checks` 的 docstring。
    """
    from app.services.pan_health import tick

    print("[panhealth]", tick())


def _run_pansupply() -> None:
    """★ 资源供给巡检(2026-11-23):抽一批已发链探活,再打一行供给结论。

    与 `panhealth` 的分工:`panhealth` 判"账号能不能转"(纯库,零网络);
    这一条真的去打开链接,回答"**已经发出去的东西还能不能看**"。
    实测抽样死率 83%~100% —— 而导航页把这些链全列着,知乎帖 CTA 全指那里。
    """
    from app.services import pan_supply

    with get_session_factory()() as db:
        res = pan_supply.refresh(db, limit=20)
        # ★ 2026-11-27:借链原链的 TTL 判决也要刷新。此前只有"判过期"没有
        #   "重探执行者",整库借链三天后集体过期、发帖卡死(贴吧 #4 实证,
        #   而原链实测还活着)。和自有链探活错开批次,避免夸克频率闸。
        src = pan_supply.refresh_src_ttl(db, limit=20)
        sup = pan_supply.summary(db)
    print(f"[pansupply] 自有链探 {res['checked']} 条 → 活 {res['alive']} / 死 {res['dead']}"
          f" / 未知 {res['unknown']} | 借链原链判决刷新 {src['checked']} 条"
          f" → 活 {src['alive']} / 死 {src['dead']} / 未知 {src['unknown']}"
          f" | {sup['note']}")


def _run_backup() -> None:
    """本地数据备份(2026-11-02):matrix.db 快照 + license.json,保留 14 份。"""
    from app.services.local_backup import run_backup

    print("[backup]", run_backup())


def _run_acctcheck() -> None:
    """★ 账号体检(2026-11-09):看平台是不是已经把号停用了。

    触发背景:知乎「愚夫愚妇雨」页面顶部挂着「无法使用,您的账号已被「停用」」,
    而库里 state 仍是 healthy —— 只从发布错误串推状态,平台停用这种"没报错、
    只是不让你用"的判决就永远进不了库。每天一次页面体检,探到就落 banned
    + critical 告警(系统救不回来,必须人去申诉)。
    """
    from app.services.account_probe import check_all
    from app.services.account_hub import AccountHub
    from app.services.alerting import raise_alert, resolve_alert

    with get_session_factory()() as db:
        rows = check_all(db)
        hub = AccountHub(db)
        for r in rows:
            print(f"[acctcheck] {r['name']}(#{r['id']}) {r['state']}"
                  f" → {r['action']} {r.get('evidence', '')}".rstrip())
            if r["action"] == "banned":
                raise_alert(
                    db, "account_banned", str(r["id"]),
                    f"「{r['name']}」已被平台停用({r.get('evidence', '')}),"
                    f"系统侧无法自救 —— 需要人工申诉/解封;申诉通过后调 "
                    f"POST /api/accounts/{r['id']}/reinstated 放回待验证",
                    level="critical")
        for r in rows:
            if r["action"] == "ok":
                # 体检通过:顺手清掉历史停用告警(可能已申诉成功)
                resolve_alert(db, "account_banned", str(r["id"]))
        # ★ 体检完把"还能不能投"的事实摆出来:一个平台全灭时必须有人知道
        alive = {}
        for acc in hub.all():
            alive.setdefault(acc.platform, 0)
            if acc.can_post:
                alive[acc.platform] += 1
        for plat, n in alive.items():
            if n == 0:
                raise_alert(db, "platform_dead", plat,
                            f"{plat} 平台已无可用账号(健康号 0 个)—— "
                            f"这个平台的投放实际已停摆", level="critical")
            else:
                resolve_alert(db, "platform_dead", plat)


def _run_redu() -> None:
    """★ 业务库(redu)取材(2026-11-23):补物料池的料。

    ## 为什么要有这一班
    物料池的料一直是"采集来的帖子 + 网盘链接"改写的,料源单一;业务库那边
    每天在积累"什么资料有人要"(阅读量/质量评分),但两边不通 —— 人要手动
    导,等于没有。这一班把那条链自动化。

    ## 为什么先看库存
    生成一条要一次 LLM 调用(约 5-10 秒、有成本),而素材是**有保鲜期**的
    (放久了当季资料的时效就废了)。池子里还堆着 20+ 条 pending 时继续生成,
    只是把新鲜的挤成过期的。所以先看库存,够了就不干 —— 这不是省成本,
    是"别让好料烂在池子里"。
    """
    from app.db.models import Material
    from app.services.redu_bridge import build_materials, report_ping
    from config.settings import get_settings

    st = get_settings()
    if not st.redu_enabled:
        print("[redu] 未启用,跳过")
        return
    with get_session_factory()() as db:
        # ★ 环境体检独立于"要不要取材":库存满也要 ping,否则一次故障
        #   会挂到下次真正取材为止,期间面板一直看不到（2026-11-24 §6）。
        ok, detail = report_ping(db, st=st)
        if not ok:
            print(f"[redu] {detail.get('detail')}")
            _job_warn("redu", "业务库 ping 失败,本轮跳过")
            return
        pending = db.query(Material).filter(Material.state == "pending").count()
        if pending >= _REDU_STOCK_MAX:
            print(f"[redu] 物料池已有 {pending} 条 pending(阈值 {_REDU_STOCK_MAX}),"
                  f"本轮不取材")
            return
        try:
            got = build_materials(db, limit=2, dry_run=False, st=st)
        except Exception as exc:  # noqa: BLE001 - 作业不许把调度带崩
            print(f"[redu] 取材失败:{str(exc)[:200]}")
            _job_warn("redu", f"业务库取材失败:{str(exc)[:160]}")
            return
        if not got.get("ok"):
            # 库连不上是**环境问题**,不是账号问题 —— 记 warn 不记 fail,
            # 连着报几轮才值得人看(隧道/服务器有没有挂)
            print(f"[redu] {got.get('reason')}")
            _job_warn("redu", str(got.get("reason"))[:160])
            return
        made = got.get("created") or []
        print(f"[redu] 入池 {len(made)} 条,跳过 {got.get('skipped')},"
              f"拒 {len(got.get('rejected') or [])} 条")
        for m in made:
            print(f"[redu]   #{m.get('material_id')} [{m['platform']}] "
                  f"{m['title'][:30]} ({m['len']}字) ← {m['ref']}")
        _job_ok("redu")


_HANDLERS = {
    "collect": _run_collect, "bridge": _run_bridge, "plan": _run_plan,
    "publish": _run_publish, "warm": _run_warm, "survival": _run_survival,
    "bump": _run_bump, "audit": _run_audit,
    "monitor": _run_monitor, "attribution": _run_attribution,
    "panhealth": _run_panhealth, "backup": _run_backup,
    "acctcheck": _run_acctcheck, "redu": _run_redu,
    "pansupply": _run_pansupply,
}


#: ★ 冷启动补跑白名单(2026-11-20)。值 = (心跳缺口分钟, 允许小时起, 允许小时止)。
#: 只放**低频且错过一班就断档**的作业:plan 一天四班、collect 两小时一班。
#: publish(10 分钟)/survival(20 分钟)/bridge(30 分钟)节奏短,下一次自然就补上了,
#: 不需要额外逻辑 —— 每多一条补跑路径就多一份"重复执行"的风险。
_BOOT_CATCHUP: dict[str, tuple[int, int, int]] = {
    "plan": (_JOB_INTERVALS.get("plan", 360) + 30, 8, 22),
    "collect": (_JOB_INTERVALS.get("collect", 120) + 60, 8, 23),
}


def _boot_catchup(sched: BaseScheduler, handlers: dict) -> None:
    """冷启动补跑:进程在 cron 那一刻不在线,那一班就整轮消失。

    ★ 实测(2026-11-20):12:01:39 该出计划,而服务 12:02:15 才起来 ——
      12:00 这一班直接跳过,下一班 18:00,中间 **6 小时没有任何新任务入
      库**,而日志一片安宁。APScheduler 不会补"进程不在"期间错过的班次
      （`misfire_grace_time` 只管"调度器活着但被阻塞"）,这一班得自己判断。

    ★ 判据是**心跳缺口**,不是"进程刚起":
      重启很常见(看门狗、改配置、部署),一重启就补一遍计划,一天能排出
      十几次,把日限和素材库存一起打爆。缺口没到"整轮没跑"就不补。

    ★ 只在允许的时段补:凌晨起来补一班计划没有任何意义(发不出去),还会
      让第二天的日限被提前吃掉。
    """
    import random

    from sqlalchemy import select as _select

    from app.db.models import JobHeartbeat

    now = datetime.now()
    try:
        with get_session_factory()() as db:
            beats = {b.job_id: b.last_run_at
                     for b in db.scalars(_select(JobHeartbeat)).all()}
    except Exception as exc:  # noqa: BLE001 - 判断失败就当不补,别挡启动
        print(f"[scheduler] 补跑判断失败(忽略):{exc}")
        return
    for job_id, (gap_min, h_from, h_to) in _BOOT_CATCHUP.items():
        fn = handlers.get(job_id)
        last = beats.get(job_id)
        if fn is None or last is None:
            continue                      # 从没跑过的新库:不补
        gap = (now - last).total_seconds() / 60
        if gap < gap_min:
            continue                      # 这班刚跑过,只是重启
        if not (h_from <= now.hour < h_to):
            continue
        delay = random.randint(60, 180)    # 别和启动瞬间的其他请求挤在一起
        try:
            sched.add_job(fn, id=f"{job_id}:boot", name=f"{job_id}(补跑)",
                          trigger="date",
                          run_date=now + timedelta(seconds=delay),
                          max_instances=1, replace_existing=True)
            print(f"[scheduler] {job_id} 已 {gap:.0f} 分钟没跑 → "
                  f"{delay}s 后补一班")
        except Exception as exc:  # noqa: BLE001
            print(f"[scheduler] 补跑 {job_id} 安排失败:{exc}")


def register(sched: BaseScheduler) -> None:
    from config.settings import get_settings

    st = get_settings()
    # ★ 启动自检(2026-11-24,审计 #4):注册了却没有心跳判据的作业,
    #   `stalled_jobs` 不巡、`/api/jobs` 不列 = 静默失效。`acctcheck` 漏了
    #   两个月就是这么来的。只报不抛 —— 别让一条元数据把启动搞坏。
    from app.services.job_status import check_coverage

    _uncovered = check_coverage([j[0] for j in JOBS])
    if _uncovered:
        print(f"[scheduler] ⚠ 作业未登记心跳判据:{','.join(_uncovered)} "
              f"(stalled_jobs 不巡、看板不列)")
    # ★ 冷启动标记先行(2026-10-24 夜审第 4 轮):`stalled_jobs` 靠这枚
    #   `_boot` 心跳区分"调度器刚起,作业还没轮到第一班"和"调度器死了,
    #   作业不来了"。没有它,桌面端每次开会话后的前 30~80 分钟,所有作业
    #   都会被判停滞、monitor 逐个发 critical(假红比没有红更糟,第 ㉘ 条)。
    #   `_beat` 自己绝不抛出:写不进去只 warning,宽限没拿到只是退回旧
    #   行为(误报),不会把启动搞坏。
    _beat(_BOOT_JOB_ID)
    # ★ 崩溃恢复先行:上次死在 publish 中途的任务会卡在 running,
    #   既捞不起来又占着并发上限。每次注册调度器时重置回 pending。
    try:
        n = _recover_stale_running()
        if n:
            print(f"[scheduler] 已恢复 {n} 条中断的发帖任务")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 恢复中断任务失败:{exc}")
    #: job_id → 包好告警/心跳的执行体。循环里攒起来,给 `_boot_catchup` 用 ——
    #: 补跑必须走同一份执行体,否则补的那一班不落心跳、不告警(等于隐形作业)。
    handlers: dict = {}
    for job_id, trigger, _desc in JOBS:
        fn = _HANDLERS[job_id]
        if job_id == "warm":
            # ★ 养号频率读 `warm_interval_hours`。以前这里写死 "*/4" ——
            #   配置项定义了却没人读,改它一点反应都没有(假配置)。
            trigger = {"trigger": "cron",
                       "hour": f"*/{max(1, int(st.warm_interval_hours))}"}

        def wrapped(_fn=fn, _id=job_id):
            # ★ 三道保险,顺序即优先级:
            #   1. 作业崩溃 → job_fail 告警(critical)。以前崩溃只躺在
            #      APScheduler 日志里,守护进程跑一周都没人知道
            #   2. 作业跑成 → 消警(恢复确认纪律)
            #   3. finally 落心跳 —— "该来没来"由 _run_monitor 判
            try:
                _fn()
            except Exception as exc:  # noqa: BLE001
                _job_fail(_id, f"{type(exc).__name__}: {exc}"[:200])
                raise
            else:
                _job_ok(_id)
            finally:
                _beat(_id)      # ★ 无论成败都要落心跳

        handlers[job_id] = wrapped

        # ★ jitter = 触发时间随机推迟 0~N 秒。
        #   cron 的 `*/10` 是**整点触发** —— 作业每次都落在 :00/:10/:20,
        #   这是最典型的机器特征(真人不会每 10 分钟准点刷一次贴吧)。
        #   上限 5 分钟:既要打散,又必须远小于停滞判据的容错(间隔×2.5+5 分钟),
        #   否则自己把自己的心跳判成停滞,告警就会自伤。
        jitter = min(int(_JOB_INTERVALS.get(job_id, 10) * 60 * 0.2), 300)
        grace = 300
        # ★ 养号的 jitter 要单独放大(2026-11-11 查日志才发现):
        #   5 分钟上限配 1 小时节拍,等于"每个整点准时开机器,最多迟到 5 分钟"。
        #   11-11 凌晨的实测时刻:00:00:27 / 01:02:46 / 02:00:40 / 04:01:44 /
        #   05:04:13 / 06:01:51 / 07:00:47 / 09:01:43 —— **全部落在整点后
        #   0-5 分钟**。`next_warm_at` 抽得再随机,也被这道闸量化回整点了。
        #   放到 40 分钟 ⇒ 实际上号时刻在整点后 0-40 分钟连续分布;
        #   间隔 60~100 分钟,仍远小于停摆容差(60×2.5+5=155 分钟)。
        #   ⚠️ grace 必须跟着放大:APScheduler 把"触发时间已过 > grace"判成
        #   misfire **跳过执行**,jitter=2400 配 grace=300 会让大半轮次直接消失。
        if job_id == "warm":
            jitter = 2400
            grace = 2700
        try:
            sched.add_job(wrapped, id=job_id, name=_desc, jitter=jitter,
                          max_instances=1, coalesce=True,
                          misfire_grace_time=grace, **trigger)
        except TypeError:
            # 老 APScheduler / 自定义 scheduler 不认 jitter → 退回不加
            sched.add_job(wrapped, id=job_id, name=_desc,
                          max_instances=1, coalesce=True,
                          misfire_grace_time=grace, **trigger)

    # ★ 最后一件事:补上"进程不在时错过"的那一班(见 `_boot_catchup`)。
    #   放在最后 —— 补跑用的 `wrapped` 必须已经把心跳/告警都包好。
    _boot_catchup(sched, handlers)
