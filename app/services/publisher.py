# -*- coding: utf-8 -*-
"""发帖编排(L3)—— 门禁 + 执行 + Auto-Bump。

## ★ 门禁是硬约束,Agent 也不能突破
6.12 的决策 Agent 决定"想发什么",**门禁决定"能不能发"**。
第 7 节的风控参数在任何自主度级别下都不允许被绕过。
"""
from __future__ import annotations

import random

from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.adapters.base import PublishResult, get_adapter
from app.db.models import (Account, Material, PanLink, PublishTask,
                           PublishedPost, RestSlot, Target)
from app.services.bionic import in_quiet_hours, post_delay
from app.infra.circuit import get_circuit
from app.infra.egress import request_context
from app.services.similarity import (semantic_collision, too_similar,
                                     topic_collision)
from app.services.alerting import raise_alert, resolve_alert
from config.settings import Settings, get_settings
from vendor._compat import get_logger

logger = get_logger(__name__)

#: 顶帖回复池(按人格取,不要让每次顶帖内容都一样)。
#: ★ 2026-11-06 无链化一致性修正:三平台正文已全部去链(TIEBA/WEIBO
#:   LINK_MODE=none),旧话术"链接还在/链接更新了/自取"是**自曝**——
#:   正文无链评论区却暗示有资源,二次导流嫌疑 + 诱发"骗回复"举报。
#: ★ 2026-11-23 第二次修:上一版 8 条**全是"顶"**(顶一下/帮顶/干货贴顶上去/
#:   好帖别沉…),而且被连顶 5 次 ⇒ 同一个号在一条帖下连说 5 句营销腔。
#:   那比不顶更糟:它同时(1)把流量数据污染成假的,(2)是最典型的刷量形态。
#:   现在换成"回访者会说的话",一个"顶"字都不留。
BUMP_POOL = ["这个我也在用,附议", "上次刷到没存,这回补上收藏",
             "正好在找这类,先存了", "细节比我想的细,受教",
             "第 2 条我自己踩过坑,说得对", "回头再翻一遍",
             "说得挺实在,不吹", "有用,转给室友了"]

#: 单帖顶帖次数上限,按平台分(2026-11-23)。
#: 贴吧保留 2 次 —— 回复真能把帖顶回首页,是有效动作;
#: 微博/知乎各 1 次 —— 自己评论自己的帖对曝光几乎无增益,只留一个"作者回访"的痕迹。
_BUMP_MAX = {"tieba": 2, "weibo": 1, "zhihu": 1}
_BUMP_MAX_DEFAULT = 1


def _bump_max_for(platform: str) -> int:
    return int(_BUMP_MAX.get(platform, _BUMP_MAX_DEFAULT))


class Gate:
    """★ 发帖前门禁。全部通过才发,任一不满足 → 挂起下轮再试,**不强行发**。"""

    def __init__(self, db: Session, st: Settings | None = None) -> None:
        self.db = db
        self.st = st or get_settings()
        # ★ 单例:每次 new 会让"连续失败 5 次熔断 + 24h 逐级加重"完全失效
        self.circuit = get_circuit(self.st, db)

    def check(self, acc: Account, mat: Material,
              target: Target | None = None,
              exclude_task_id: int | None = None,
              first_post_test: bool = False,
              at: datetime | None = None) -> tuple[bool, str]:
        """`at` = 判定所用的时刻,默认"现在"。

        ★ 为什么需要它(2026-11-23 修):发前彩排(preflight)会**提前一天**
          校验一条任务,而门禁里所有时间类判据(休息日 / 24h 日限 / 同号间隔 /
          预热期 / 静默时段)都写死了 `datetime.now()` ⇒ 明天的任务被今天
          的间隔和日限拦下,彩排变红灯、任务挂起 6h,白丢一次发布。
          现场:#82(计划 11-24 12:47)在 11-23 12:11 被"距上次发帖仅 1763s"
          拦下;#78(计划 11-23 22:24)在 11-22 22:41 被"今日已发 2 条"拦下。
          真实发布路径**必须**用 now,所以默认值不动,只让彩排显式传计划时刻。
        """
        st = self.st
        now = at or datetime.now()
        # 0.4 ★ 发布权限档(2026-11-19):`none` 的号**根本不该进发帖流程**。
        #   未实名的号在平台上本来就不允许发布,协议路同样发不出去 ——
        #   放它进来只会:发一次失败一次 → 状态机掉 unknown → 冷却 →
        #   养号额度还被烧掉,最后人看到的是"这号怎么老失败"。
        #   提前拦下,把"是资质问题、不是故障"写在拦截原因里。
        from app.services import transport as tp_gate

        if tp_gate.publish_right_of(acc) == tp_gate.NONE:
            return False, ("账号无发布权限(publish_right=none:平台不允许未实名/"
                           "受限账号发布,先实名或改走草稿档)")
        # 0.1 ★ 新号两道闸(2026-11-19)。排在最前面 —— 它们判的不是
        #   "养得够不够",而是"号的新旧形状",比发育分更靠前。#6 就是
        #   在 warm=0 被豁免的路径上发出去的,所以这道**不给任何豁免**。
        ok_age, why_age = new_account_gate(self.db, acc, st, at=now)
        if not ok_age:
            return False, why_age
        # 0 ★ 发育门槛:没养到 40 分的号不许发帖(6.7.1 分档的下限)
        #   `first_post_test` 是**手工测试专用的显式豁免**(2026-11-09):
        #   新号接入当天想验证端到端链路,但 warm=0 必然被这一关拦。
        #   三条纪律,缺一不可:
        #     ① 默认 False —— 调度器路径完全不受影响,自动发帖照旧卡 40 分;
        #     ② 只放行 warm 与 unknown 状态,封禁/验证墙/过期一律照拦;
        #     ③ 调用方(tools/first_post_test.py)必须先证明"这号一帖没发过"
        #        并写 account_event 留痕 —— 不许用它当日常发帖的后门。
        if int(acc.warm_level or 0) < st.warm_post_gate and not first_post_test:
            return False, f"发育不足(warm_level={acc.warm_level} < {st.warm_post_gate})"
        # 1
        if acc.state != "healthy" and not (
                first_post_test and acc.state == "unknown"):
            return False, f"账号状态={acc.state}"
        # 1.5 ★ 每周随机休息日(2026-11-06 前人失败复盘,B 级对策):
        #     7×24 匀速产出=托管脚本画像。放在贵检查之前 —— 休息日
        #     连探针都不该烧
        if _is_rest_day(acc, self.db, now.date()):
            return False, "本周休息日(拟人节奏:每周随机 1 天不发,养号浏览照旧)"
        # 2
        if acc.in_cooldown:
            return False, "账号冷却中"
        # 3
        if self.circuit.is_open("account", str(acc.id)):
            return False, f"熔断中(剩 {self.circuit.cooldown_left('account', str(acc.id)):.0f}s)"
        if target and self.circuit.is_open("target", str(target.id)):
            return False, "目标位熔断中"
        if target and target.banned:
            return False, "目标位已关停(本土作战判定)"
        # 3.5~3.7 ★ 出口门禁(P0-4)。**动用真账号之前**先验出口:
        #   绑了代理就得过 48h 预热;出口必须与登录时同源;先发一枚游客请求确认干净。
        from app.infra.egress import guest_ok, origin_ok, proxy_ready

        # ★ 3.45 出口验证码墙冷却(2026-11-20):放在 proxy_ready / 游客探针
        #   **之前** —— 墙立着的时候那枚游客请求没有任何信息量(匿名读一直是
        #   通的,被拦的只有写),白打一次反而多一条请求特征。
        #   实证:11-20 13:10:50 与 13:20:06 两条任务在同一个出口上连撞两次
        #   `errno=224011`,各自吃了一次写尝试;第二次本该被这里拦住。
        from app.services.account_hub import AccountHub

        wall = AccountHub(self.db, st).egress_wall_until(acc.id)
        # ★ `> now` 而不是 `is not None`(2026-11-23):彩排提前一天跑时,
        #   墙(今天 20:31 到期)在任务时刻(明天 12:47)早已过期,拿"此刻
        #   还在冷却"去拦明天的任务 = 把临时状态当成永久状态。
        if wall is not None and wall > now:
            left = (wall - now).total_seconds() / 3600
            return False, (f"出口冷却中(验证码墙,剩 {left:.1f}h —— "
                           f"同出口读正常、只有写被拦,换出口或等轮换)")

        ok, why = proxy_ready(self.db, acc.id)
        if not ok:
            return False, f"出口:{why}"
        ok, why = origin_ok(acc)
        if not ok:
            return False, f"出口:{why}"
        ok, why = guest_ok(acc, request_context(acc))
        if not ok:
            return False, f"出口:{why}"
        # 4 内容相似度(★ 必须按 `similarity_window_hours` 窗口取,不是全历史 ——
        #   全历史会让"上周发过一样的内容"一直拦着今天,那等于把号永久废掉)
        #   ★ 2026-10-26 夜审第 3 轮:只算**真发过**的。原来按任务 created_at
        #   取,pending / failed / cancelled 的任务物料也进 recent —— 一条从
        #   没发成功的任务,能让它的相似内容 24h 内被误拦(文案说的是"近期
        #   已发",与 matrix.material_reuse_ok 同一个根:把"排过"当"发过")。
        #   改经 PublishedPost 反查真实发布;当前任务此刻是 running,天然不在
        #   结果里,不需要额外排除自己。
        since = now - timedelta(hours=st.similarity_window_hours)
        # ★ 2026-11-06 升级:比较范围从"本号"扩到"同平台全部账号"。
        #   同质化连坐是平台级的集群判定 —— 两个知乎号发得像 = 举手
        #   "我们是同一个小作坊",之前只跟自己比,拦不住这种连坐。
        # ★ 2026-11-27:一次查询同时取标题和正文,字面查重与主题查重共用,
        #   两次查库既浪费又容易在窗口边界取到不一致的样本。
        rows = self.db.execute(
            select(Material.title, Material.body)
            .join(PublishTask, PublishTask.material_id == Material.id)
            .join(Account, Account.id == PublishTask.account_id)
            .join(PublishedPost, PublishedPost.task_id == PublishTask.id)
            .where(Account.platform == acc.platform,
                   PublishedPost.published_at >= since).limit(100)).all()
        recent = [r[1] for r in rows]
        hit = too_similar(mat.body, recent, st.similarity_threshold)
        if hit:
            return False, ("内容与近期已发太像(同平台跨号比对,"
                           f"疑似撞 {hit[:40]}...)")
        # 4.2 ★ 主题级去重(2026-11-27)。字面查重抓不住"换皮重发":
        #   实测「考研网课老师怎么选：主流搭配对比」与「网课老师怎么选？
        #   各科主流选择对比」bigram 只有 0.40,但读者看到的是同一篇 ——
        #   连着几天发同题稿矩阵最显眼的特征,比字面重复更伤质量。
        #   窗口比字面查重宽(72h vs 24h),同平台跨号共用。
        topic_since = now - timedelta(hours=st.topic_window_hours)
        topic_rows = self.db.execute(
            select(Material.title)
            .join(PublishTask, PublishTask.material_id == Material.id)
            .join(Account, Account.id == PublishTask.account_id)
            .join(PublishedPost, PublishedPost.task_id == PublishTask.id)
            .where(Account.platform == acc.platform,
                   PublishedPost.published_at >= topic_since).limit(100)).all()
        titles = [r[0] for r in topic_rows if r[0]]
        title_hit = topic_collision(mat.title or "", titles)
        if title_hit:
            return False, (f"主题与近{st.topic_window_hours}h已发重复(同平台跨号,"
                           f"撞题:{title_hit[:34]})")
        # 4.3 ★ 语义向量判重(2026-11-27)。主题指纹看"词面",语义向量看
        #   "同义改写"——「网课老师怎么选」和「考研辅导老师选择指南」
        #   词面不重合但读者看是同一篇。外部 embedding 可用时硬拦;
        #   本地降级向量区分度不够(实测真假撞题区间重叠),只记日志。
        from app.services.embedding import backend_name

        sem = semantic_collision(mat.title or "", titles)
        if sem:
            if backend_name() == "local:tfidf":
                logger.info("语义向量疑似撞题(本地降级,不拦):物料#%s %.2f %s",
                            mat.id, sem[1], sem[0][:34])
            else:
                return False, (f"语义与近{st.topic_window_hours}h已发重复"
                               f"(相似度{sem[1]:.2f},撞题:{sem[0][:34]})")
        # 4.5 ★ 错峰三约束(矩阵并发 / 目标位间隔 / 素材复用)。
        #     这三条以前**一个都没被调用** —— 设计图上有,门禁里没有。
        from app.services.matrix import (can_start_post, material_reuse_ok,
                                         target_cooldown_ok)

        ok, why = can_start_post(self.db, st, exclude_id=exclude_task_id)
        if not ok:
            return False, f"错峰:{why}"
        ok, why = material_reuse_ok(self.db, mat.id, st, at=now)
        if not ok:
            return False, f"错峰:{why}"
        if target:
            ok, why = target_cooldown_ok(self.db, target.id, st, at=now)
            if not ok:
                return False, f"错峰:{why}"
        # 5 盘链验活
        if mat.pan_link_id:
            from app.services.pan_bridge import link_ready

            pan = self.db.get(PanLink, mat.pan_link_id)
            # ★ 用 `link_ready` 而不是裸判 `status == "done"`:复用来的链
            #   (`reused`)同样是可用链,只认 done 会把复用成果判成"未转存"
            if link_ready(pan):
                if st.pan_verify_enabled:
                    # ★ 发帖前二次验活(带 TTL)。以前这个 `verify()` 写好了却
                    #   从没被调用过,而且迅雷分支会假绿成 True
                    from app.services.pan_bridge import verify

                    ok, why = verify(self.db, pan, st)
                    if not ok:
                        return False, f"盘链验活失败:{why}"
            elif st.pan_borrow_enabled:
                # ★ 2026-11-24:自有链不可用时走**借链**过渡。只在开关打开时
                #   才允许 —— 借的是别人的盘,链死了我们改不了,不能默认开。
                #   这里**不做** `verify`:它验的是 `our_url`,而借来的是
                #   `origin_url`;借链的存活由 `src_alive` + TTL 把关
                #   (见 `link_fallback.is_borrowable`)。
                from app.services import link_fallback

                url, why = link_fallback.local_borrow(self.db, mat, st)
                if not url:
                    return False, f"盘链未转存成功,且不可借:{why}"
            else:
                return False, "盘链未转存成功"
        # 6 日限额
        # ★ 知乎走**滚动 24h 窗口**(2026-11-09 情报落地)。口径与计数收在
        #   `daily_used` —— 彩排的 L4 也调它,不许再各写一套(2026-11-23)。
        n, cap = daily_used(self.db, acc, st, at=now)
        if n >= cap:
            return False, (f"{'近24h' if acc.platform == 'zhihu' else '今日'}"
                           f"已达上限 {n}/{cap}")
        # 6.5 代理预热期(2026-11-05 补,TiebaMecha 经验):`warmup_until`
        #     以前**只在 API 里展示,门禁从不检查** —— "新绑代理 48h 内
        #     只做低风险操作"的设计停在纸面上。IP 突变后直接发帖会触发
        #     平台关联检测(异地/换机登录 + 立即产出 = 盗号行为形状)。
        #     养号(browse/search/page)不受此闸 —— 预热期的定义就是
        #     "只做低风险",warm 走的是那份白名单。
        if acc.warmup_until and acc.warmup_until > now:
            return False, (f"代理预热期至 {acc.warmup_until:%m-%d %H:%M},"
                           f"期间只养号不发帖")
        # 7 间隔
        if acc.last_post_at:
            delta = (now - acc.last_post_at).total_seconds()
            if delta < st.post_interval_min:
                return False, f"距上次发帖仅 {delta:.0f}s"
        # 8 活跃窗口(静默时段)
        # ★ 判据走 `bionic.in_quiet_hours` 单一来源(2026-10-23 第 5 轮):
        #   这里原来是 `quiet_from <= h < quiet_to` 的字面量,而它在
        #   **跨零点**配置(22→6,最自然的"夜间静默"写法)下永远不成立 ——
        #   凌晨照常放行发帖(机器特征),没有任何告警。昼夜系数那边
        #   同一份判断,已一起收进那个函数。
        if in_quiet_hours(now, st=st):
            return False, "静默时段"
        # 9 敏感词(默认关闭)
        if st.enable_sensitive_filter and _hit_sensitive(mat.body):
            return False, "命中敏感词"
        # 9.5 ★ 引流手法闸(2026-11-10,默认开启):素材来自采集同行 + LLM 仿写,
        #     文案不受完全控制。这里只拦"把流量带离站外的**动作**"(加微信 /
        #     公众号回复关键词 / 扫码进群 / QQ群号),不拦"公众号"这种名词 ——
        #     库里就有两条正常叙述提到公众号,按词拦会误杀。
        from app.services.content_guard import audit as content_audit

        ok_c, why_c = content_audit(f"{mat.title}\n{mat.body}")
        if not ok_c:
            return False, why_c
        # 10 画像一致性
        p = acc.profile
        if p and p.consistency_score < st.consistency_gate:
            return False, f"画像一致性 {p.consistency_score:.2f} 过低"
        return True, ""


def _cap_by_warm(acc: Account, st: Settings) -> int:
    """按 warm_level 分档:40-59 → 1;60-79 → 3;80+ → 5(见 6.7.1)。"""
    w = int(acc.warm_level or 0)
    if w >= 80:
        return st.daily_post_limit
    if w >= 60:
        return min(3, st.daily_post_limit)
    return 1


#: ★ 平台级日额钳制(2026-11-05 风控复盘,外部实战经验落地):
#:   掘金「无人值守AI内容矩阵」系列实测 —— "同一账号短时间连续发文,
#:   触发知乎风控的概率极高",作者把知乎压到**每天每号 1 篇**后稳定。
#:   本地实证同日呼应:11-05 zh2 号 11:25 发文成功,11:35(间隔 10 分钟)
#:   再发即撞「行为异常,请进行安全验证」验证墙。
#:   知乎对发文频率的敏感度显著高于贴吧/微博,单独收口;其余平台仍走
#:   warm 分档,不动。
#:
#: ★ 贴吧也收口到 1(2026-11-24)。实证不是猜的:
#:   · 11-23 11:36「河南农业大学吧」发成功,12:31(55 分钟后)同号第二条
#:     直接 `errno=224011 交互需要验证码`,网页路同一时刻也是滑块墙;
#:   · 11-22 那条连撞 5 次(重试预算),之后 11-23~11-24 又各撞一次,
#:     出口 `219.135.168.160` 从此**一直**要验证。
#:   ⇒ 同号一天发第二条不只是"容易失败",它会把出口 IP 打成"需要人机验证",
#:     之后连第一条也发不出去(11-24 11:40 就是这样撞的)。一天一条是
#:     **保住链路**的下限,不是保守。
_PLATFORM_DAILY_CAP: dict[str, int] = {"zhihu": 1, "tieba": 1}


def published_kind(platform: str, target) -> str:
    """这次发布写成什么形态。**只用于标注,不参与额度计算**。

    ★ 知乎回答和文章必须同池占那 1 条/24h(见 `_PLATFORM_DAILY_CAP`)——
    已发记录加 `kind` 是为了让看板分得清"今天发的是回答还是文章",不是
    给回答另开一条名额。判断依据用 `Target.kind=="question"`,与
    `ZhihuAdapter.publish` 的分派口径(`target` 非空 → 回答)同源。
    """
    if platform == "zhihu":
        return ("answer" if target is not None
                and getattr(target, "kind", "") == "question" else "article")
    return "post"


def new_account_gate(db: Session, acc: Account, st: Settings | None = None,
                     at: datetime | None = None) -> tuple[bool, str]:
    """新号两道闸:静默期 + 首帖观察期。★ 门禁与计划层**共用这一个判据**。

    这两条是 2026-11-19 从**死掉的三个号**里量出来的,不是拍脑袋的保险值:

    | 号 | 注册 → 首发 | 结局 |
    |---|---|---|
    | #6 | **9 分钟**(走 first_post_test) | 37 分钟后被平台锁帖,永久封 |
    | #2 | 395h,但首发后 2.4h/0.6h/0.2h 连发 3 条 | 次日封 |
    | #5 | 70.6h(与 #6 同日注册) | 至今 healthy |

    #6 的病不是内容差,是**时间形状**:"新注册 + 绑新出口 + 20 分钟内产出
    第一条内容"就是盗号/机器人的标准开头。而 #5 是同一批、同一天注册的对照,
    差别只有"隔了三天才发"。这类信号的权重远超文案质量 —— 文案再干净,
    形状不对也白搭。

    ★ 为什么不给 `first_post_test` 豁免:那工具存在的理由是"验证端到端链路",
      而 #6 恰恰是从它这里出去的 —— 给它开口子等于这两道闸压根不存在。
      验链路走 `/api/preflight` 彩排 + 草稿探针,不需要拿真号去试。
    """
    st = st or get_settings()
    # ★ `at` 基准时刻(审计 #6):Gate.check 的彩排会提前一天判,这里两条
    #   时间判据(静默期/首帖观察期)原来写死 now —— 明天的任务被今天的
    #   日限形状拦下。与 Gate.check 统一口径:默认 now 不变,彩排显式传 at。
    now = at or datetime.now()
    posted = db.scalar(select(func.count()).select_from(PublishedPost)
                       .where(PublishedPost.account_id == acc.id)) or 0
    if posted == 0:
        if not acc.created_at:
            return True, ""
        age_h = (now - acc.created_at).total_seconds() / 3600
        if age_h < st.new_account_rest_h:
            return False, (f"新号静默期 {age_h:.0f}h/{st.new_account_rest_h}h"
                           "(新号立刻产出=机器人形状,先养号)")
        return True, ""
    if posted == 1:
        # ★ 用真实发布记录取首帖时间,不用 `acc.last_post_at` —— 后者只有一个
        #   值,首发后就是"最近一次",算不出"离首帖多久"。
        first = db.scalars(select(PublishedPost)
                           .where(PublishedPost.account_id == acc.id)
                           .order_by(PublishedPost.published_at)
                           .limit(1)).first()
        if first is not None and first.published_at:
            gap_h = (now - first.published_at).total_seconds() / 3600
            if gap_h < st.first_post_guard_h:
                return False, (f"首帖观察期 {gap_h:.0f}h/{st.first_post_guard_h}h"
                               "(首帖还在审,别紧接着再发)")
    return True, ""


def platform_daily_cap(acc: Account, st: Settings) -> int:
    """该账号实际可用的日发帖上限。★ 单一来源。

    ★ 2026-11-18:之前这个 `min(...)` 只写在 `Gate.check` 里,计划层不知道
    平台日限的存在 —— 于是知乎号一天被排两条任务,第二条到门口才被门禁
    判「近24h已达上限」→ cancelled,名额白占一个。上限的算法写在两个地方
    迟早会分叉,收成一个函数,门禁与计划层都调它。
    """
    return min(st.daily_post_limit, _cap_by_warm(acc, st),
               _PLATFORM_DAILY_CAP.get(acc.platform, st.daily_post_limit))


def daily_window_start(acc: Account, at: datetime) -> datetime:
    """日限统计窗口起点。★ 与 `platform_daily_cap` 同属一套口径。

    知乎走**滚动 24h**(情报:晚上十点发过,第二天早上发仍失败,要等到
    当晚十点后);其余平台按自然日。
    """
    if acc.platform == "zhihu":
        return at - timedelta(hours=24)
    return at.replace(hour=0, minute=0, second=0, microsecond=0)


def daily_used(db: Session, acc: Account, st: Settings,
               at: datetime | None = None) -> tuple[int, int]:
    """`at` 时刻该号已发条数与上限,`(n, cap)`。★ 单一来源。

    ★ 2026-11-23:彩排的 L4 自己写了一套(`滚动 24h` 全平台 + 硬编码
      微博 2/其余 3),与门禁(知乎滚动 24h、其余自然日、cap 走
      `platform_daily_cap`)完全对不上 —— 同一件事两个答案,彩排报红灯
      而门禁放行,或者反过来。收成这一个函数,两边都调它。
    """
    at = at or datetime.now()
    since = daily_window_start(acc, at)
    n = db.scalar(select(func.count()).select_from(PublishedPost).where(
        PublishedPost.account_id == acc.id,
        PublishedPost.published_at >= since)) or 0
    return int(n), platform_daily_cap(acc, st)


#: ★ 账号存活向最小词库。**不是内容审查**,是"发了必被封号"的类别词:
#   菠菜 / 色情 / 假证 / 走私 / 诈骗 —— 这几类是平台机器审核重点,
#   命中后不是删帖是封号,对矩阵是纯损失。
#: ⚠️ 2026-11-23 起词表**由 `risk_rules` 统一维护**,这里只做 re-export ——
#:   两张表各改一半是个迟早要踩的坑(改了一张以为另一张也改了)。
#:   定位见 `enable_sensitive_filter`(默认关闭,运营方自决)。
from app.services.risk_rules import SENSITIVE_WORDS  # noqa: E402


def rest_slot_map(db: Session, week_key: str) -> dict[int, int]:
    """本周"休息日"分配表:`账号id → weekday(0=周一)`。

    ★ 2026-11-13 修正。原来是每个号各自 `md5(id:本周)%7`,彼此独立 →
      实测 6 个号里 4 个算出周五,当天活跃号(#3 微博 / #4 贴吧)**同时**
      休息,矩阵整体停产。这不只是"浪费一天":每周固定那天全网静默,
      是比"从不休息"**更强**的周期画像,与拟人意图正好相反。
      改为按 id 升序依次落位、撞位顺延,保证同期启用号休息日互不重叠。
      仍为确定性派生:同一周内稳定、跨周自然轮换,不引入随机漂移。
    上限 7 个启用号 —— 超过 7 个必然重叠,此时顺延会回落到已占位。

    ★ 2026-11-20 落库(`rest_slots`)。上面那套"按当前启用集合现算"有个
      致命前提:**本周内账号集合不能变**。而集合天天在变(封禁/启用/新增),
      一变 `used` 就变,后面所有号的 slot 全部重排 —— 已经排好的任务当场
      落在新的休息日上。实证:任务 #74 在 11-19 排到 11-20 时算的是
      "#5 休息日=周六",到 11-20 当天变成周五,白撞一次彩排红灯、当天
      知乎一条没发。

      现在的规则:**已分配的不动,只给新号补空位**。所以
      ① 同一周内老号的休息日绝对稳定(排程与门禁同一答案);
      ② 新号/恢复号只找没人占的 weekday,不会把别人挤走;
      ③ 跨周仍然自然轮换(week_key 变了就是全新一张表)。

      写库用 `flush` 而非 `commit`:本函数会在 `Gate.check` 与
      `next_post_day` 两个纯检查路径被调用,擅自 commit 会把调用方
      尚未完成的改动提前落盘。真正的持久化交给调用方的事务。
    """
    import hashlib

    ids = [r[0] for r in db.execute(
        select(Account.id)
        .where(Account.enabled == 1, Account.state != "banned")
        .order_by(Account.id))]

    # ① 该周已分配的全部行(**包含当前不启用的号**)。
    #    不启用也要读出来:`used` 必须是完整占位表,否则新号会去抢一个
    #    "暂时没人用"的 weekday,等那个号恢复启用就撞车了。
    out: dict[int, int] = {}
    try:
        for row in db.scalars(select(RestSlot).where(
                RestSlot.week_key == week_key)).all():
            out[int(row.account_id)] = int(row.slot)
    except Exception as exc:  # noqa: BLE001 - 老库没建表时退化为现算
        logger.warning("读 rest_slots 失败(退化为现算):%s", exc)

    # ② 新号补位:按 id 升序,撞位顺延到第一个空 weekday
    missing = [aid for aid in ids if aid not in out]
    if missing:
        used = set(out.values())
        added: list[RestSlot] = []
        for aid in sorted(missing):
            base = int(hashlib.md5(
                f"{aid}:{week_key}".encode()).hexdigest()[:8], 16) % 7
            slot = base
            for _ in range(7):
                if slot not in used:
                    break
                slot = (slot + 1) % 7
            used.add(slot)
            out[aid] = slot
            added.append(RestSlot(week_key=week_key, account_id=aid,
                                  slot=slot))
        db.add_all(added)
        try:
            db.flush()
        except Exception as exc:  # noqa: BLE001 - 落库失败不许影响判定
            # 并发/唯一键冲突:内存里的答案仍然可用(是同一份确定性算法),
            # 只是这轮没落盘,下次重算结果相同。
            logger.warning("休息日分配落库失败(本轮用内存结果):%s", exc)
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
    return out


def _is_rest_day(acc: Account, db: Session | None = None,
                 on: date | None = None) -> bool:
    """每周随机 1 天为该账号的"休息日"(2026-11-06 前人失败复盘)。

    多个翻车记录共同指向:从不休息本身就是机器节律 —— 真人有偷懒、
    有事、有不想发的日子;7×24 匀速产出的账号画像=托管脚本。休息日
    由 账号id × ISO周号 哈希确定性派生,同一周内稳定、跨周自然轮换。
    只停发帖;浏览类养号照旧(完全断登是更进一步,归 warm 侧)。

    `db` 传了就按全局错开表取值(见 `rest_slot_map`);不传则退化为
    单号独立计算 —— 只给无会话的离线自测用,生产路径必须传。
    `on` 是指要判断的**那一天**(默认今天)。排任务时要判断"落点那天"
    是不是休息日,而不是"现在" —— 跨零点的落点会判错。
    """
    day_dt = on or datetime.now().date()
    iso = day_dt.isocalendar()
    day = day_dt.weekday()
    if db is not None:
        slot = rest_slot_map(db, f"{iso[0]}-W{iso[1]}").get(acc.id)
        return slot is not None and day == slot
    import hashlib
    key = f"{acc.id}:{iso[0]}-W{iso[1]}"
    return day == int(hashlib.md5(key.encode()).hexdigest()[:8], 16) % 7


def next_post_day(acc: Account, db: Session) -> datetime:
    """下一个**非休息日**的发帖起点:当天 09:00 + 0~2h 抖动。

    ★ 休息日的红灯日内不会自愈 —— 原来统一 `now + 6h` 重排,6 小时后
      还是同一个周五,只能反复撞墙到第二天。这里直接跳到下一个不休息
      的日子,并且带抖动,避免所有被拦的任务在 09:00 整点同时涌出。
    ★ 同号多任务不许落到同一分钟(2026-11-16):两条知乎任务 #59/#60
      各自独立顺延,却都算出 `10:53:00` —— 同号同刻双发,一条必撞
      平台日限(知乎滚动 24h 只放 1 篇),白耗一次彩排与一次重试。
      已知落点被占时往后错开 45~110 分钟,直到当天放下为止。
    """
    from app.db.models import PublishTask

    def _taken(day, cand: datetime) -> bool:
        lo = cand - timedelta(minutes=30)
        hi = cand + timedelta(minutes=30)
        day_dt = datetime(day.year, day.month, day.day)
        return db.query(PublishTask.id).filter(
            PublishTask.account_id == acc.id,
            PublishTask.status == "pending",
            PublishTask.scheduled_at >= day_dt,
            PublishTask.scheduled_at < day_dt + timedelta(days=1),
            PublishTask.scheduled_at >= lo,
            PublishTask.scheduled_at <= hi,
        ).first() is not None

    today = datetime.now().date()
    for i in range(1, 9):
        day = today + timedelta(days=i)
        iso = day.isocalendar()
        slot = rest_slot_map(db, f"{iso[0]}-W{iso[1]}").get(acc.id)
        if slot is None or day.weekday() != slot:
            # ★ 落点走平台黄金窗口(2026-11-16),不再是写死的 09:00+0~2h ——
            #   微博 21:00-22:40 的窗口被这条硬编码带全量破坏过。
            base = prime_time_in_day(acc, day)
            _start, end = prime_window_in_day(acc, day)
            cand = base
            for _ in range(6):
                if cand > end:
                    break       # 窗口装不下这么多条 → 换下一天(见下)
                if not _taken(day, cand):
                    return cand
                cand = cand + timedelta(minutes=random.randint(45, 110))
            # ★ 错开出窗口就换天(2026-11-20):以前这里 return cand,于是
            #   实测出现 23:07 / 23:55 两条微博任务 —— 名义上"避开同时刻",
            #   实际是熬夜发文,窗口设计(21:00-22:40)整个被绕过。
            #   一个晚上堆 4 条、白天一条没有,这本身就是与"真人"相反的形状。
            continue
    return datetime.now() + timedelta(hours=6)  # 兜底:理论上到不了


def _hit_sensitive(text: str) -> bool:
    """本地词库。★ 定位是账号存活手段,不是内容审查;开关默认关闭。"""
    if not text:
        return False
    return any(w in text for w in SENSITIVE_WORDS)


def _note_fail(db: Session, gate: Gate, acc: Account, why: str,
               st: Settings | None = None, action: str = "发帖") -> None:
    """失败接线:熔断记账 + 告警。★ 两条告警各管一件事 ——
    - `publish_fail`:这个号在硬失败(适配器异常/平台拒绝)。gate:/rate: 让位
      不算失败,那是设计内的"过会儿再试",报警就是狼来了
    - `circuit`:连续失败到阈值、熔断刚跳闸。这是 critical,号已经被关了

    告警服务自己按 (kind, key) 去重,同一账号反复失败只累加 count,
    不会每轮刷屏;所以这里不用判断"要不要报",直接报。

    `action` = 这次失败的是什么动作(发帖/顶帖)—— 告警文案要能一眼
    看出是哪条路在败,否则"发帖失败"会把顶帖的账记到发帖头上。
    """
    tripped = gate.circuit.record_fail("account", str(acc.id))
    # ★ 告警文案用昵称(2026-11-09 用户约定):"账号#4"对不上 App 里那个人,
    #   看到告警也不知道该去申诉哪个号。
    name = acc.nickname or acc.label or f"#{acc.id}"
    try:
        if tripped:
            raise_alert(db, "circuit", str(acc.id),
                        f"「{name}」连续失败触发熔断,剩 "
                        f"{gate.circuit.cooldown_left('account', str(acc.id)):.0f}s",
                        level="critical", st=st)
        raise_alert(db, "publish_fail", str(acc.id),
                    f"「{name}」{action}失败:{why}"[:500], level="warning", st=st)
    except Exception as exc:  # noqa: BLE001 - 告警通道自己挂了不拖崩发帖
        logger.warning("告警发送失败(不影响发帖结果):%s", exc)


def _note_ban(db: Session, acc: Account, why: str,
              st: Settings | None = None) -> None:
    """★ 平台已判决封禁/停用 = 终局,不是"失败一次"(2026-11-09)。

    证据:贴吧「飞鱼知州」11-04 起 toast 全是「您的帐号涉及违规操作,现已被
    吧务团队封禁,可进行申诉」,而适配器给的 `banned:` 前缀被 `from_error`
    按 "封禁" 判成 restricted(冷却 6h)→ 到期降 unknown → 又被排上 →
    5 天里同一句话报了 16 次,一次都没成。**重试不会解封,只会把违规记录写厚。**

    处置:落 `banned`(无冷却、不自动恢复)+ critical 告警喊人申诉。
    """
    from app.services.account_hub import AccountHub
    from app.services.alerting import raise_alert

    AccountHub(db, st).mark_banned(acc, why)
    name = acc.nickname or acc.label or f"#{acc.id}"
    # ★ 封禁之后,这个号的 `publish_fail`(「发帖失败」)就**不再是待办了** ——
    #   根因已经升级成一件事(申诉),再挂一条"发帖失败 x4"只会让人重复排查。
    #   2026-11-20 实测:账号#1 被封后那条 warning 挂了半个月,没人能摘。
    try:
        from app.services.alerting import resolve_alert

        resolve_alert(db, "publish_fail", str(acc.id))
    except Exception:  # noqa: BLE001 - 摘告警失败不影响封禁处置
        pass
    try:
        raise_alert(db, "account_banned", str(acc.id),
                    f"「{name}」被平台封禁/停用({why[:160]})—— 系统侧救不回来,"
                    f"需人工申诉;通过后调 POST /api/accounts/{acc.id}/reinstated",
                    level="critical", st=st)
    except Exception as exc:  # noqa: BLE001
        logger.warning("封禁告警发送失败:%s", exc)


def _note_ok(db: Session, acc: Account, task=None) -> None:
    """★ 恢复确认纪律:不能只报坏不报好。

    一次成功就把 publish_fail / circuit 两条告警消掉。注意这**不**洗白
    账号状态机里的 rate_limited/restricted —— 那是 `AccountHub.report`
    的职责,那边明确禁止 report(ok=True) 翻案。这里消的只是"告警噪音"。

    ★ `preflight_fail/<task_id>` 也要按任务消(2026-11-11):彩排红灯用
      `raise_alert(..., str(t.id))` 记在**任务**维度,而成功分支只按账号
      消警 —— 于是任务 #50 早上 04:11 因"静默时段"被挂起、10:21 已正常
      发出,那条告警仍挂在未解决列表里。**告警只进不出,人就会开始忽略它。**
    """
    try:
        resolve_alert(db, "publish_fail", str(acc.id))
        resolve_alert(db, "circuit", str(acc.id))
        if task is not None:
            resolve_alert(db, "preflight_fail", str(task.id))
    except Exception as exc:  # noqa: BLE001
        logger.warning("告警恢复确认失败:%s", exc)


def _lint_material(db: Session, mat: Material, acc: Account,
                   st: Settings) -> None:
    """发布前正文体检:**只记录,不拦**。

    ★ 为什么只记录(2026-11-20):`bad` 级问题(悬空引子/空正文)已经在
      `rewriter` 封口时修过一轮;能走到发布还留 `bad` 的,多半是采集来的
      原文 —— 拦掉等于这个素材永远发不出去,而"不发"比"发一篇略糙的"
      更伤矩阵的产出节律。
    ★ 为什么还要报:没人看得见的质量问题等于没有质量。按**平台**聚合
      (`key=platform`),同平台反复出次品只累加 count,不刷屏 —— 一眼
      能看出"哪个平台的素材在出问题"。
    """
    try:
        from app.services import body_quality as bq

        # ★ 只对**带链素材**要求 CTA(2026-11-20);免责声明**不再要求**
        #   (2026-11-23):它是盗版自认,不是保护。缺了不报,有了由
        #   `risk_rules.scan` 判 `rewrite` 并要求删。
        has_link = bool(mat.pan_link_id)
        # ★ 质量分(2026-11-27):lint 只报"坏了没",分才回答"好不好"。
        #   换皮重发/编造百分比/套话开头都不触发 lint,但没有一条稿子
        #   该因此被算作满分。分数进日志和看板,不参与发布决定。
        q = bq.score(mat.body, title=mat.title or "")
        detail = "; ".join(f"{x['kind']}(-{x['deduct']})" for x in q["issues"])
        logger.info("文案质量:物料#%s %s分(%s)%s", mat.id, q["score"],
                    q["level"], " " + detail if detail else "")
        probs = bq.lint(mat.body, require_cta=has_link)
        if not probs:
            return
        level = bq.worst(probs)
        logger.warning("正文体检:物料#%s(%s) %s", mat.id, level,
                       bq.summary(probs))
        if level != "bad":
            return
        from app.services.alerting import raise_alert

        raise_alert(db, "content_quality", acc.platform,
                    f"{acc.platform} 正文体检不合格:{bq.summary(probs)}"[:300],
                    level="warning", st=st)
    except Exception as exc:  # noqa: BLE001 - 旁路检查不许拖崩发布
        logger.warning("正文体检自身异常(忽略):%s", exc)


def _risk_gate(db: Session, mat: Material, acc: Account, st: Settings):
    """发布前违规闸(2026-11-23)。`PublishResult` = 拒发,`None` = 放行。

    ## 为什么这道闸拦,而正文体检不拦
    正文体检的 `bad` 是"读者看出不对"(排版),损失是难看 —— 难看的稿子
    还能赚曝光;这里的 `block` 是"平台会删/会封"(涉考作弊、站外联系方式),
    赚到的是账号风险分。两种损失不是一个量级。

    ## 为什么 `rewrite` 只告警
    存量 24 条物料带"请支持正版/如有侵权删除",全拦会直接断粮。这类句子
    **确定性可剥**,剥掉比拦下划算 → 自认声明走自动剥离(改完写回,不算失败);
    其余 `rewrite`(包过/绝对化/诱导互动)只记告警,收敛交给生成端 prompt ——
    在发布口逐条改文案,等于让发布流程做运营的活。
    """
    from app.services import risk_rules

    try:
        body, dropped = risk_rules.strip_selfreport(mat.body or "")
        if dropped:
            mat.body = body
            db.add(mat)
            db.commit()
            logger.info("发布前剥掉盗版自认:物料#%s 删 %d 句", mat.id, len(dropped))

        hits = risk_rules.scan(mat.body or "", platform=acc.platform)
        lv = risk_rules.worst(hits)
        if lv == risk_rules.BLOCK:
            why = risk_rules.summary(hits, limit=2)
            logger.warning("违规拦截:物料#%s(%s) %s", mat.id, acc.platform, why)
            from app.services.alerting import raise_alert
            raise_alert(db, "risk_block", acc.platform,
                        f"{acc.platform} 素材#{mat.id} 命中禁发规则:{why}"[:300],
                        level="warning", st=st)
            return PublishResult(False, needs_human=True, error=f"risk:{why}")
        if hits:
            logger.warning("违规提示:物料#%s(%s) %s", mat.id, acc.platform,
                           risk_rules.summary(hits, limit=3))
        return None
    except Exception as exc:  # noqa: BLE001 - 闸自身异常不许拖崩发布
        # 异常时**放行**:误报(规则写错)会让好素材永远发不出去,而规则本身
        # 有单测覆盖;崩溃是代码问题,不是内容问题,不该惩罚素材。
        logger.warning("违规闸自身异常(按放行处理):%s", exc)
        return None


def ensure_link_ready(db: Session, mat: Material,
                      st: Settings) -> tuple[bool, str]:
    """发布前确认素材的盘链**活着、且不带同行引流** → `(放行, 原因)`。

    四态处理不是"宁可全拦",也不是"全都放":
      · `ok`      放行;
      · `dead`    拦下 —— 死链发出去读者点开是空,比不发更伤号;
      · `dirty`   当场修(改名 → 重建分享 → 回写 our_url → 同步正文),
                  修成功放行,修失败拦下;
      · `unknown` 放行 + 告警 —— 网盘接口抖一下就把整条发布线停掉是不对的,
                  旁路检查不许变成单点故障。
    """
    from app.services import link_fallback
    # ★ 2026-12-01 悬空 CTA 闸:正文写了"需要的自取/整理好了拿走"这类承诺,
    #   `link_of` 却拿不到链 → 读者点进来找不到东西,比不发更伤号。
    #   放在最前面 —— 原先 `pan_link_id=None` 直接放行,这类稿子畅通无阻。
    bad, why = link_fallback.promised_link_missing(db, mat, st)
    if bad:
        return False, why

    if not getattr(mat, "pan_link_id", None):
        return True, ""
    pan = db.get(PanLink, mat.pan_link_id)
    if pan is None or not (pan.our_url or "").strip():
        return True, ""
    try:
        from app.services import link_fallback
        from app.services.pan_bridge import (LINK_DEAD, LINK_DIRTY, LINK_OK,
                                             inspect_share, repair_share_name)

        # ★ 2026-11-30:自有链不可用时先看能不能**借原链**。
        #   以前这里只认 `our_url`,死了就拦 —— 而 `link_of` 明明会降级借
        #   同资源的原链(读者能打开、内容同源)。两边口径分叉的后果是
        #   借链通道形同虚设:430 条自有链全死 ⇒ 每条帖都在这里被拦下。
        own_ok, own_why = link_fallback.own_usable(pan, st)
        if not own_ok:
            url, _why = link_fallback.local_borrow(db, mat, st)
            if url:
                logger.info("盘链降级借原链:素材#%s 链#%s 自有链不可用(%s)→ %s",
                            mat.id, pan.id, own_why, url[:48])
                return True, ""
            return False, f"盘链已失效:{own_why}"

        info = inspect_share(pan.our_url, st, db)

        state = info.get("state")
        if state == LINK_OK:
            return True, ""
        if state == LINK_DEAD:
            return False, f"盘链已失效:{info.get('reason')}"
        if state == LINK_DIRTY:
            fixed = repair_share_name(db, pan, st)
            if fixed.get("ok"):
                logger.info("盘链已自动修正(素材#%s 链#%s):%s → %s,同步正文 %s 条",
                            mat.id, pan.id, fixed.get("old_url"),
                            fixed.get("new_url"), fixed.get("relinked"))
                return True, ""
            return False, f"盘链带同行引流,修复失败:{fixed.get('reason')}"
        logger.info("盘链未能核实(放行,发布后观察):%s", info.get("reason"))
        return True, ""
    except Exception as exc:  # noqa: BLE001 - 检查坏了不许阻断正常发布
        logger.warning("盘链体检异常(放行):%s", str(exc)[:160])
        return True, ""


def publish(db: Session, acc: Account, mat: Material, target: Target | None = None,
            st: Settings | None = None, task=None,
            first_post_test: bool = False) -> PublishResult:
    """执行一次发帖。**先过门禁,再调适配器**。

    ★ `task` 传进来才会写 `PublishedPost.task_id`。不写的话
      `Strategist.feedback` 拿不到素材 → 老虎机的臂永远收不到更新(P1)。
    ★ `first_post_test` 只给 tools/first_post_test.py 用(手工首帖试验),
      透传给 Gate 做显式豁免;默认 False,不影响任何自动调度路径。
    """
    st = st or get_settings()
    gate = Gate(db, st)
    ok, why = gate.check(acc, mat, target,
                         exclude_task_id=getattr(task, "id", None),
                         first_post_test=first_post_test)
    if not ok:
        logger.info("门禁拦截:「%s」物料#%s —— %s",
                    acc.nickname or acc.label, mat.id, why)
        return PublishResult(False, error=f"gate:{why}")

    from app.services.account_hub import AccountHub

    hub = AccountHub(db, st)
    # ★ 内部速率墙:同一分钟里叠着多个作业(采集/转存/巡检/顶帖)时,
    #   单看每个动作都合规,合起来就是密集轰炸。等一个空位再发。
    from app.infra.ratelimit import throttle

    ok, why = throttle(f"publish:{acc.id}", st.rpm_limit, st=st)
    if not ok:
        return PublishResult(False, error=f"rate:{why}")

    # ★ 动作令牌(2026-10-31):发帖的执行许可在授权服务器手里 ——
    #   启动闸(guard)就算被破解者 patch 掉,没有服务器私钥签发的
    #   令牌也发不出帖;卡被禁用/盗版客户端在这里现行。
    from app.infra.license import action_token

    ok, why = action_token("publish", st=st)
    if not ok:
        logger.warning("动作令牌拦截:「%s」物料#%s —— %s",
                       acc.nickname or acc.label, mat.id, why)
        return PublishResult(False, error=f"license:{why}")

    # ★ 盘链闸(2026-11-09):直到这天,链接从来没被发布路径检查过一次 ——
    #   死链能发出去(读者点开是空),带同行公众号的链也能发出去(替同行导流)。
    #   彩排只读体检过一遍,这里才是动手的地方:脏链当场改名+重建+回写,
    #   修不好就拦下。宁可不发,不发死链、不给同行导流。
    link_ok, link_why = ensure_link_ready(db, mat, st)
    if not link_ok:
        logger.warning("盘链拦截:「%s」物料#%s —— %s",
                       acc.nickname or acc.label, mat.id, link_why)
        return PublishResult(False, error=f"link:{link_why}")

    # ★ 违规闸(2026-11-23):放在链接之后、发送之前 —— 前面几道都是"能不能发",
    #   这道是"该不该发"。涉考作弊/站外联系方式命中即拒(见 `_risk_gate`)。
    blocked = _risk_gate(db, mat, acc, st)
    if blocked is not None:
        return blocked

    # ★ 内容卫生(2026-11-10):零宽字符是**哈希对抗**手段,一个字符就够;
    #   旧密度 0.3 造出的存量素材占比 20%+,那是混淆指纹 —— 平台不用做语义
    #   分析,数字符就能认出这段文本被人为处理过。发布前按当前密度重洗一遍:
    #   只动零宽,不重排句序、不动链接(注入器自己跳过 URL 区间)。
    #
    # ★ 2026-11-19:开放接口下**跳过这一步**。零宽字符在协议路是"躲重复检测",
    #   在开放接口是"送审核不过" —— 内容审核看的是文本本身,夹了不可见字符
    #   只会更容易被判机器生成(实测同类内容 53401 的概率明显升高)。
    #   同一个动作在两条路上收益相反,所以必须按通道分叉,不能"统一处理"。
    from app.services import transport as tp

    use_open = tp.is_open(st)
    # ★ 账号权限档在**协议路**上的两种拦截(2026-11-19):
    #   · `draft` —— 协议路没有"草稿"这个形态,硬发等于无视人给的权限档;
    #   · `none`  —— 平台不允许这个号发布(未实名),协议路同样发不出去。
    #   门禁那一层已经拦了 `none`,这里再拦一次是**纵深防御**:`first_post_test`
    #   之类的显式豁免会绕过门禁,而"绕过了门禁"恰恰是最需要这层兜底的时候。
    if not use_open:
        right_now = tp.publish_right_of(acc)
        if right_now in (tp.DRAFT, tp.NONE):
            err = tp.no_right_error(acc.platform, right_now)
            logger.warning("账号权限档=%s,协议路发不了:「%s」",
                           right_now, acc.nickname or acc.label)
            # ★ 这里直接返回,走不到下面统一的失败处理 —— 告警必须自己抛,
            #   否则"这个号一直发不了"这件事在库里一点痕迹都没有。
            _alert_manual(db, acc, err, st)
            return PublishResult(False, needs_human=True, error=err)
    if not use_open:
        from app.services.obfuscator import needs_restyle, restyle, zw_ratio

        if needs_restyle(mat.body):
            before = zw_ratio(mat.body)
            # ★ 不传 `st.obfuscate_density`(2026-11-20):那是"从零生成"的密度,
            #   0.04 洗出来是 3.8%,仍高于阈值 ⇒ 下一篇又判超标,永远洗不完。
            #   重洗走 `restyle` 自己的目标密度(≈1.2%),洗一次落地。
            mat.body = restyle(mat.body)
            db.add(mat)
            db.commit()
            logger.info("正文零宽重洗:物料#%s %.1f%% → %.1f%%",
                        mat.id, before * 100, zw_ratio(mat.body) * 100)

        # ★ 正文体检(2026-11-20):发布前把"读者一眼能看出不对"的毛病记下来。
        #   **不拦** —— 去链化后的悬空引子已经在 rewriter 里修过了,能走到这里
        #   还留 `bad` 的多半是采集来的原文,拦掉等于让这个素材永远发不出去。
        #   记进日志 + 事件,才看得出"哪个环节在产出次品"。
        _lint_material(db, mat, acc, st)

    try:
        if use_open:
            ch = tp.open_channel(acc.platform)
            if ch is None:
                # ★ 不静默回落协议路:回落 = 混合模式,应用会陪号一起被冻结
                logger.warning("通道缺失:平台 %s 没有开放接口通道(transport=open)",
                               acc.platform)
                return PublishResult(False, error=tp.no_channel_error(acc.platform))
            # ★ 权限档(2026-11-19):先问"这个号允许怎么发",再决定调哪个方法。
            #   档位可以显式写在账号上(人知道这个号没认证),也可以由通道
            #   能力自动推出来。两条来源在这里合流,下面只有三个分支。
            right = tp.publish_right_of(acc, ch)
            if right == tp.NONE:
                # 未实名/被限制:平台不允许这个号发布,重试一百次也一样
                logger.warning("账号无发布权限:「%s」", acc.nickname or acc.label)
                return PublishResult(False, needs_human=True,
                                     error=tp.no_right_error(acc.platform, right))
            if right == tp.DRAFT:
                # ★ 降级路径:账号已实名但**没有发表权限**时
                #   (典型:未认证公众号 —— 草稿能建、发表恒 48001),唯一合规
                #   做法是"API 生成草稿 + 人工点发表"。这不是失败,是资质决定的形态。
                if not getattr(ch, "can_draft", False):
                    logger.warning("账号只能走草稿,但平台 %s 没有草稿能力",
                                   acc.platform)
                    return PublishResult(False, needs_human=True,
                                         error=tp.no_right_error(acc.platform, right))
                draft = ch.save_draft(acc, mat.title, mat.body,
                                      url=_material_url(db, mat))
                if not draft.ok:
                    return draft
                # 草稿**不是**发帖成功:平台上前台不可见,统计口径必须分开
                logger.info("已建草稿待人工发表:物料#%s 账号#%s", mat.id, acc.id)
                return PublishResult(False, url=draft.url, tid=draft.tid,
                                     error="draft_only", needs_human=True)
            res = ch.publish(acc, mat.title, mat.body,
                             url=_material_url(db, mat))
        else:
            adapter = get_adapter(acc.platform)
            res = adapter.publish(acc, mat.title, mat.body,
                                  target.key if target else "")
    except NotImplementedError as exc:
        return PublishResult(False, error=f"adapter:{exc}")
    except Exception as exc:  # noqa: BLE001
        why = f"{type(exc).__name__}: {exc}"[:200]
        _note_fail(db, gate, acc, why, st)
        # ★ 状态机接线:失败必须回写账号状态,否则 rate_limited/restricted
        #   永远不会出现,HARMFUL_STATES 的"禁止重试"纪律就是一句空话
        hub.report(acc, False, why)
        return PublishResult(False, error=why)

    if not res.ok:
        why = res.error or "publish failed"
        # ★ `env:` = 环境/页面态失败,不是账号的错(2026-11-12)。
        #   典型:贴吧编辑器弹窗点开后自己塌了、页面还没进填写阶段。
        #   以前它和"账号被限流"走同一条路 —— `_note_fail`(熔断+告警)
        #   加 `hub.report(False)`(状态机掉 unknown),于是一个好号会因为
        #   前端抽风被记上"发帖失败",反复几次就触发熔断、进冷却,真正该
        #   发的帖子反而发不出去。**罚错号和放过坏号一样贵。**
        #   这里只留日志:任务本身仍是 failed(不重排,避免反复开编辑器
        #   制造脚本形态),但账号分文不动。
        if why.startswith(("env:", "retry-later:")):
            logger.warning("发帖环境类失败(不计账号):「%s」%s",
                           acc.nickname or acc.label, why[:180])
            # ★ 出口级验证码墙要**立冷却**(2026-11-20)。以前这里只打一行日志
            #   就返回,于是同一出口上的下一条任务 10 分钟后又去撞一次 ——
            #   每次撞都是一次真实的写请求,在平台看来就是"脚本在硬试"。
            #   现在立 4h 写冷却,门禁会在冷却期内直接拦(不烧请求)。
            # ★ 2026-11-24 扩到 `env:` 里的墙：协议路撞 224011 现在改走浏览器
            #   兜底,浏览器撞的是**滑块墙**,回来是 `env:` 前缀。只认
            #   `retry-later:` 的话,那次滑块墙不进冷却 ⇒ 同一出口上后面的
            #   任务照旧一个个把 Chromium 拉起来撞同一面墙。
            if why.startswith("retry-later:") or _is_wall_reason(why):
                try:
                    hub.note_egress_wall(acc, why, hours=4)
                except Exception as exc:  # noqa: BLE001 - 记账失败不许拖崩发帖
                    logger.warning("立出口冷却失败(忽略):%s", exc)
            return res
        # ★ `target-used:` = 这个目标位对这条号**已经用尽**（知乎：该问题
        #   已答过）。2026-11-12 加。它不是故障、不是账号问题，也不该重试
        #   （再发还是同一句"已回答过"）—— 只让目标位退避，账号分文不动。
        #   混进普通失败会被记成"发帖失败"，几次就把好号打进冷却。
        if why.startswith("target-used:"):
            logger.info("目标位已用尽(不计账号):「%s」%s",
                        acc.nickname or acc.label, why[:180])
            if target:
                gate.circuit.record_fail("target", str(target.id))
            return res
        # ★ `transport:` = 通道配置问题(这个平台没有开放接口通道),不是号的病。
        #   2026-11-19 加。它与 `env:` 同类:**罚错号和放过坏号一样贵**。
        if why.startswith("transport:"):
            logger.warning("通道配置问题(不计账号):「%s」%s",
                           acc.nickname or acc.label, why[:180])
            # ★ 但"账号没有发布权限"这一类**必须留痕**:它不是配置错,
            #   是这个号没实名 / 接口权限没批。静默返回的结果是人只看到
            #   "最近怎么不发帖了",要查一整天。
            if res.needs_human:
                _alert_manual(db, acc, why, st)
            return res
        # ★ `needs_human` = 只有人能解(重新授权/申请权限),重试一百次也一样。
        #   2026-11-19 加。以前所有失败都往下走 `_note_fail` + `hub.report(False)`,
        #   于是一个 token 过期的号会被记成"发帖失败"、掉进 unknown、进冷却 ——
        #   而它其实一点毛病没有,只是等一次授权。
        #   处置:不记账号失败、不重试,但**必须落告警** —— 否则 token 静默过期,
        #   表现成"最近怎么不发帖了",能被查一整天。
        if res.needs_human:
            logger.warning("需要人工介入(不计账号):「%s」%s%s",
                           acc.nickname or acc.label, why[:180],
                           f" —— {_hint_of(why)}" if _hint_of(why) else "")
            _alert_manual(db, acc, why, st)
            return res
        _note_fail(db, gate, acc, why, st)
        if target:
            gate.circuit.record_fail("target", str(target.id))
        # ★ 封禁/停用是终局:不再 report(那只会落 restricted→到期又放出来)
        if why.startswith("banned:"):
            _note_ban(db, acc, why, st)
            return res
        hub.report(acc, False, why)
        return res

    hub.report(acc, True)
    gate.circuit.record_success("account", str(acc.id))
    _note_ok(db, acc, task)
    # 发成功 = 通道是通的,把「需重新授权」那条告警收掉(否则它会永远挂着)
    if use_open:
        _resolve_manual(db, acc)
    # ★ 同一条纪律:发成功就说明出口的验证码墙已经过去了,把那条 warning
    #   摘掉(2026-11-20)。只报不摘的告警会让"未解决告警"整张表失去待办
    #   价值 —— 详见 11-20 那次 17 条里 9 条是噪音的复盘。
    _resolve_egress(db, acc)
    # ★ 发成功 = 这个出口的**写通道真的通了**,把冷却窗口一并撤掉
    #   (2026-11-24)。以前只摘告警、不撤事件 ⇒ 冷却照旧走满,
    #   于是"11-23 11:36 发成功、12:31 又撞"之后仍然按剩余小时数白停。
    #   撤窗口的判据只能是真实写成功,不能是时间到。
    try:
        hub.clear_egress_wall(acc, "发帖成功,出口写通道已恢复")
    except Exception as exc:  # noqa: BLE001 - 旁路失败不许影响发布结果
        logger.warning("撤出口冷却失败(不影响发布结果):%s", exc)
    acc.last_post_at = datetime.now()
    mat.state = "used"
    mat.used_count = int(mat.used_count or 0) + 1
    if target:
        target.last_post_at = datetime.now()
        db.add(target)
    post = PublishedPost(account_id=acc.id, platform=acc.platform,
                         target_id=target.id if target else None,
                         kind=published_kind(acc.platform, target),
                         url=res.url, tid=res.tid, alive=True,
                         task_id=getattr(task, "id", None))
    db.add(post)
    db.add(acc)
    db.add(mat)
    db.commit()
    logger.info("发帖成功:「%s」→ %s", acc.nickname or acc.label, res.url[:70])
    return res


#: 「只有人能解」的失败 → 该做什么。写给人看的,不是给机器看的。
#: ★ 告警只写错误码(如 `token_expired`)时,值夜班的人还得回来翻代码才知道
#:   要干嘛。把动作写进告警文本,省掉那一次翻找。
_HUMAN_HINT = {
    "no_token": "未授权:跑 tools/weibo_open_auth.py --url 重新授权",
    "token_expired": "token 过期:重新走一次授权页(多数应用没有 refresh_token)",
    "draft_only": "已建草稿:去平台后台点「发表」",
    "permission_denied": "接口权限未批:去开放平台申请对应 Scope",
    "no_publish_right": "这个号没有发布权限:先去平台完成实名/认证;"
                        "暂时发不了就把它设成「仅草稿」,别让它空转烧号",
}


def _hint_of(why: str) -> str:
    """从错误串里找"人该做什么"。

    ★ 两种形态都要认:
      · `token_expired`            —— 第一段就是语义;
      · `transport:no_publish_right:weibo:none` —— 第一段是命名空间,
        **第二段**才是语义。只认第一段会让带前缀的错全部没有提示,
        而这几个恰好是最需要提示的(都是"只有人能解"的)。
    """
    parts = [p.strip() for p in why.split(":")]
    for seg in parts[:2]:
        if seg in _HUMAN_HINT:
            return _HUMAN_HINT[seg]
    return ""


def _material_url(db: Session, mat: Material) -> str:
    """取素材对应的**可发链接**。没有就返回空串(= 纯文字发布)。

    ★ 不从正文里正则捞链接。正文里的链接可能是"引导语里的示例"、也可能是
      别人的链 —— 捞错了就是替同行导流(与 `ensure_link_ready` 同一套顾虑)。
    ★ 2026-11-24 起走 `link_fallback.link_of`:
      自有链在**读者视角**活着 → 用自己的;
      死了但原链还活着、且 `pan_borrow_enabled` 打开 → 借原链(过渡手段);
      否则空串。
      为什么必须走统一入口:自有链 `status=done` 不代表今天能打开 ——
      实测 430 条 done 里 0 条可开,老的 `return pan.our_url` 会让死链
      直接发出去。
    """
    from app.services import link_fallback

    url, _src = link_fallback.link_of(db, mat)
    return url


def _alert_manual(db: Session, acc: Account, why: str, st: Settings) -> None:
    """把"只有人能解"的失败落成告警。

    ★ 告警本身坏了**不许把发布带崩**:它是旁路,不是主路。
      (见 `ensure_link_ready` 同一纪律:旁路检查不许变成单点故障)
    """
    try:
        from app.services.alerting import raise_alert

        hint = _hint_of(why)
        raise_alert(db, "open_auth", f"{acc.platform}:{acc.id}",
                    f"账号#{acc.id}({acc.nickname or acc.label}) "
                    f"开放接口需人工处理:{why[:100]}"
                    + (f" —— {hint}" if hint else ""),
                    level="warning", st=st)
    except Exception as exc:  # noqa: BLE001
        logger.warning("写授权告警失败(不影响发布结果):%s", exc)


def _resolve_manual(db: Session, acc: Account) -> None:
    try:
        from app.services.alerting import resolve_alert

        resolve_alert(db, "open_auth", f"{acc.platform}:{acc.id}")
    except Exception as exc:  # noqa: BLE001
        logger.warning("收授权告警失败(不影响发布结果):%s", exc)


#: 这些措辞说明"被平台的人机验证挡住了"——协议路(`224011` 图片验证码)
#: 与网页路(滑块 / 百度安全验证)都算。判据只能用措辞,不能用状态码:
#: 两条路的返回体形状完全不同(一个 errno,一个页面截图路径)。
_WALL_HINTS = ("验证码", "安全验证", "滑块", "224011")


def _is_wall_reason(why: str) -> bool:
    """这句失败原因是"被人机验证挡住"吗(而不是账号/内容的问题)。"""
    return bool(why) and any(w in why for w in _WALL_HINTS)


def _resolve_egress(db: Session, acc: Account) -> None:
    """发成功 → 摘掉这个号的出口冷却告警(2026-11-20)。

    ★ 和 `_resolve_manual` / `_resolve_preflight` 同一条纪律:**只报不摘的
      告警等于没有告警**。冷却窗口到期后告警如果还挂着,人会被指去查一条
      早就不存在的出口问题。
    """
    try:
        from app.services.alerting import resolve_alert

        resolve_alert(db, "egress_wall", str(acc.id))
    except Exception as exc:  # noqa: BLE001
        logger.warning("收出口告警失败(不影响发布结果):%s", exc)


#: 顶帖时**临时性**工具失败的判据。命中即只退避,绝不放弃帖子。#  ★ 2026-11-16:#18 因一次 `TimeoutError:run_async 超时(25s)` 被永久封顶。
#    超时/连接重置是"这次运气不好",与选择器漂移(结构性)完全不同:
#    前者下一轮大概率就好了,后者才会一直撞。
_TRANSIENT_TOOL_HINTS = ("timeout", "timed out", "超时", "connectionerror",
                         "connectionreset", "connection aborted", "代理",
                         "proxy", "temporarily", "econnreset", "econnaborted")


def _is_transient_tool_fail(why: str) -> bool:
    return any(h in (why or "").lower() for h in _TRANSIENT_TOOL_HINTS)


def auto_bump(db: Session, post: PublishedPost, st: Settings | None = None
              ) -> PublishResult | None:
    """★ Auto-Bump:顶帖。

    停止条件(任一命中就停):
    - 单帖最多 5 次
    - 发布满 48h
    - 帖子已死
    - 账号不可用 / 熔断中 / 距上次发帖未到间隔

    ⚠️ **顶帖也是发请求,一样要过门禁**。以前这里只查了账号可用性,
    熔断、间隔、速率墙全是空的 —— 顶帖把号顶封了比不发帖更冤。

    ★ 失败路径与 `publish()` 同一套接线(2026-10-23 夜审第 1 轮补):
    异常/业务失败都走 `_note_fail`(熔断记账 + 告警)+ `AccountHub.report`
    回写状态机 —— 被限流的号会进 rate_limited,下轮 `can_post` 直接挡回,
   不会再顶。`NotImplementedError` 例外:适配器没实现不是号的错,不罚。
    """
    st = st or get_settings()
    if not post.alive:
        return None
    # ★ 顶帖上限按平台(2026-11-23)。原来是全局 5 次、间隔 4h —— 一条微博
    #   在 20 小时内被自己连顶 5 次,评论区全是"帮顶/干货贴,顶上去"这类
    #   模板话术(实测 11 条微博的 comments_count 恒等于 5,全部来自同一个号)。
    #   这既把"流量"数据污染成假的,又是最典型的刷量形态。
    #   贴吧保留 2 次(回复真能把帖顶起来,是有效动作);微博/知乎各 1 次
    #   (自己评论自己的帖对曝光几乎无增益,只是留个"作者回访"的痕迹)。
    if post.bump_count >= _bump_max_for(post.platform):
        return None
    if datetime.now() - post.published_at > timedelta(hours=48):
        return None
    # ★ 静默时段同样要挡顶帖(2026-11-16)。Auto-Bump 是 20 分钟一轮的 cron,
    #   之前只有发帖/养号过静默闸,顶帖没有 —— 实测 11-15 **03:00:50** 微博
    #   #17 与知乎 #16 在同一秒各顶了一次:两个平台、两个号、同一分钟,
    #   这是比"从不休息"更硬的机器特征(真作者凌晨三点不会同步回访两平台)。
    #   静默段只跳过,不写任何状态:不是失败,下一轮到点自然恢复。
    if in_quiet_hours(datetime.now(), st):
        return None
    # ★ 顶帖最小间隔(2026-11-10):Auto-Bump 每 20 分钟一轮,该闸之前不存在 ——
    #   一条新帖会在 100 分钟内被连顶 5 次,那是刷量形态,不是"作者回来看一眼"。
    #   旧数据没有 `last_bump_at`(None)→ 视为"从没顶过",放行一次后开始计时。
    # ★ 首顶最小延迟(2026-11-16)。`bump_interval_min` 管的是"两次顶帖之间",
    #   而新帖 `last_bump_at` 为空 → 直接跳过那条检查,20 分钟一轮的 cron
    #   第一次跑到就顶。实测 #19:11:01 发、11:42 自评 —— "刚发完作者立刻
    #   回来评论"是自导自演的招牌动作。真人是帖沉了才回来顶。
    first_delay_s = int(getattr(st, "bump_first_delay_h", 6) or 0) * 3600
    if first_delay_s > 0 and (
            datetime.now() - post.published_at).total_seconds() < first_delay_s:
        return None
    if post.last_bump_at:
        gap = (datetime.now() - post.last_bump_at).total_seconds()
        if gap < st.bump_interval_min:
            return None
    acc = db.get(Account, post.account_id)
    if not acc or not acc.can_post:
        return None
    gate = Gate(db, st)
    if gate.circuit.is_open("account", str(acc.id)):
        return None
    if acc.last_post_at:
        delta = (datetime.now() - acc.last_post_at).total_seconds()
        if delta < st.post_interval_min:
            return None
    from app.infra.ratelimit import throttle

    ok, why = throttle(f"bump:{acc.id}", st.rpm_limit, st=st)
    if not ok:
        logger.info("顶帖让位:%s", why)
        return None

    import random

    from app.services.account_hub import AccountHub

    hub = AccountHub(db, st)
    text = random.choice(BUMP_POOL)
    # ★ 2026-11-19:顶帖也要按通道分叉。
    #   第一版是"开放接口下**显式跳过**顶帖"——当时 `channels.weibo_open`
    #   确实还没有 comment。跳过本身是对的(绝不能悄悄用协议路的
    #   `comment()` 去撞「非法调用各端私有业务接口」那条红线),但它把
    #   "这一轮不顶"写成了永久行为:通道已经能评论了,顶帖却还在睡觉。
    #   现在按**能力位**判:`can_comment=False` 才跳过,否则走通道。
    from app.services import transport as tp

    use_open = tp.is_open(st)
    try:
        if use_open:
            ch = tp.open_channel(acc.platform)
            if ch is None or not getattr(ch, "can_comment", False):
                # 通道缺失 / 该平台开放接口没有评论能力:不顶帖,**也不许回落**
                logger.info("开放接口下该平台无评论能力,跳过顶帖:帖子#%s", post.id)
                return None
            res = ch.comment(acc, post.tid or post.url, text)
        else:
            res = get_adapter(acc.platform).comment(
                acc, post.tid or post.url, text, url_hint=post.url or "")
    except NotImplementedError as exc:
        return PublishResult(False, error=f"adapter:{exc}")
    except Exception as exc:  # noqa: BLE001
        why = f"{type(exc).__name__}: {exc}"[:200]
        # ★ 状态机接线(与 publish() 同一纪律,2026-10-23 夜审第 1 轮):
        #   顶帖失败也必须回写账号状态 + 熔断记账 + 告警。以前这条路只
        #   返回错误串 —— 被限流时账号永远停在 healthy,而 auto_bump 的
        #   放行条件(`can_post`)只认 healthy ⇒ 下轮照样顶,越试越糟,
        #   HARMFUL_STATES 的"禁止重试"对顶帖这条路形同虚设。
        _note_fail(db, gate, acc, why, st, action="顶帖")
        hub.report(acc, False, why)
        return PublishResult(False, error=why)
    if not res.ok:
        # ★ 业务失败(适配器返回 ok=False)同样回写:文案里带真实原因,
        #   `from_error` 靠它映射(匹配不上才是 unknown 短冷却)。
        why = res.error or "bump failed"
        # ★ 与 `publish()` 同一条归因纪律(2026-11-12 二次补漏):
        #   滑块墙/出口被标记这类是**环境**问题,不是号的错。以前这里没有
        #   前缀分流,`_note_fail` + `hub.report(False)` 照罚 —— 实证:15:03
        #   「飞鱼知州」回帖撞滑块墙,当场落 need_verify + 24h 冷却,一个
        #   刚发帖成功的健康号被自己的顶帖流程关停一天。
        #   环境类失败只做**退避**(推进 last_bump_at,不记失败次数):
        #   既不罚号,也不至于每 20 分钟开一次浏览器去撞同一堵墙。
        if why.startswith(("env:", "retry-later:")):
            post.last_bump_at = datetime.now()
            db.add(post)
            db.commit()
            logger.warning("顶帖环境类失败(不计账号,退避):帖子#%s %s",
                           post.id, why[:160])
            return res
        # ★ `bad_target:` = 帖子标识本身喂不进这个接口(微博开放接口只认数字
        #   long mid,`mblogid` 短码必失败)。这是**结构性**的:重试一百次一个
        #   结果。放弃这条帖子的顶帖,账号分文不动。
        #   不做这一支的话,它会掉进下面的 `needs_human` 分支,靠
        #   `from_error` 猜归因 —— 猜错就是把工具的病记到号头上。
        if why.startswith("bad_target:"):
            post.bump_count = 5
            db.add(post)
            db.commit()
            logger.warning("顶帖目标不可用(不计账号,放弃该帖):帖子#%s %s",
                           post.id, why[:140])
            return res
        # ★ `needs_human` = 我们这边工具/页面不可用(选择器漂了、DOM 改版、
        #   目标是 404 页),**不是平台的判决**。以前这里先 `_note_fail` +
        #   `hub.report(False)` 再放弃帖子,于是同一个纯工具问题每小时把号
        #   打成 unknown + 25 分钟冷却:实证 2026-11-04 知乎两号一上午被
        #   "填不进评论框"打 unknown 三回,2026-11-12 #5 又因专栏/问题页
        #   评论框定位失败重复一次。#5 是现在唯一的知乎号,它被打成
        #   `unknown` 之后 `Gate` 直接拒发(state≠healthy) —— **工具的病,
        #   账号吃锁**。
        #   现在:放弃该帖(不停撞),但只有 `ERROR_MAP` 真判出账号级问题时
        #   才动状态机。判据交给映射表,不让一个布尔值代劳。
        if res.needs_human:
            # ★ 超时/连接类 = "这一次没成",不是"这帖永远不能顶"(2026-11-16)。
            #   实证:11-15 17:42 帖子#18 顶帖报
            #   `协议预检:TimeoutError:run_async 超时(25s)`,被下面那行
            #   `bump_count = 5` 当成结构性失败**永久放弃** —— 而它一次都没
            #   顶成过(13:41 那次是滑块墙,只退避)。网络抖一下就判死刑,
            #   与"unknown ≠ dead"同族:未知不许当终局。
            #   这类只推进 `last_bump_at` 退避一轮,重试额度与帖子寿命都不动。
            if _is_transient_tool_fail(why):
                post.last_bump_at = datetime.now()
                db.add(post)
                db.commit()
                logger.warning("顶帖暂时失败(不罚号/不放弃帖子,退避):"
                               "帖子#%s %s", post.id, why[:140])
                return res
            post.bump_count = 5
            db.add(post)
            db.commit()
            from app.services.account_hub import AccountHub as _Hub

            blamed = _Hub.from_error(acc.platform, why)
            if blamed in ("need_verify", "expired", "rate_limited",
                          "restricted", "banned"):
                _note_fail(db, gate, acc, why, st, action="顶帖")
                hub.report(acc, False, why)
                logger.warning("顶帖需人工介入且判定为账号问题(%s),放弃该帖:"
                               "帖子#%s %s", blamed, post.id, why[:80])
            else:
                logger.warning("顶帖工具侧失败(不罚账号),放弃该帖后续顶帖:"
                               "帖子#%s %s", post.id, why[:120])
            return res
        _note_fail(db, gate, acc, why, st, action="顶帖")
        if why.startswith("banned:"):
            _note_ban(db, acc, why, st)
            post.bump_count = 5
            db.add(post)
            db.commit()
            return res
        hub.report(acc, False, why)
        return res
    post.bump_count = int(post.bump_count or 0) + 1
    # ★ 只有**真发出去**才记 own_comments(2026-11-23)。效能统计要用它
    #   把"自己说的话"从平台的 replies 里扣掉,否则自评会被当成读者互动。
    post.own_comments = int(post.own_comments or 0) + 1
    post.last_bump_at = datetime.now()
    db.add(post)
    db.commit()
    # ★ 成功也要回写状态(2026-11-10 补缺口):以前只有失败分支调
    #   `hub.report(False)`,成功分支只加计数 —— 于是一个被误判成 unknown 的
    #   号,哪怕顶帖次次都成,也永远洗不白(「记号只写得进摘不掉」的变体)。
    #   顶帖是**真实写操作**(评论真发出去了),比养号浏览更有资格证明账号可用;
    #   `report(ok=True)` 内部仍把 HARMFUL/need_verify/expired 挡在外面,
    #   不会靠一次成功给风控号翻案。
    hub.report(acc, True)
    # ★ 与发布成功分支对齐(2026-11-10):清熔断计数 + 消告警。
    #   少了 record_success,顶帖成功后熔断计数仍挂在那里,下一次偶发失败就
    #   更容易跳闸;少了 _note_ok,"publish_fail 已恢复"这条事实没人写,
    #   告警会一直挂在未解决列表里(只报坏不报好)。
    gate.circuit.record_success("account", str(acc.id))
    _note_ok(db, acc)
    return res


#: 各平台发布黄金窗口(本地时间)。依据(2026-11-06 平台风控调研):
#: - 知乎:发布后 2 小时是唯一冷启动赛马窗口,初始池 50-100 人;
#:   全站活跃高峰在工作日晚 8-10 点,窗口贴高峰 = 初始观众最多
#: - 贴吧:工作日 10:00-15:00 是从业者实证的安全时段(夜间机审
#:   压力大、误杀率高;白天过审后再接受夜间抽查,存活率高)
#: - 微博:活跃高峰晚 21-23 点;深夜集中发博本身是行为指纹
#: 窗口尾部各留 20 分钟缓冲,再叠分钟抖动,相位不固定。
_PLATFORM_WINDOWS: dict[str, tuple[tuple[int, int], tuple[int, int]]] = {
    "zhihu": ((20, 0), (21, 40)),
    "tieba": ((10, 0), (14, 40)),
    "weibo": ((21, 0), (22, 40)),
}


def _snap_prime_time(base: datetime, jitter_s: int,
                     window: tuple[tuple[int, int], tuple[int, int]]) -> datetime:
    """把计划吸附到今天(或最近的下一个)黄金窗口内随机一点。

    已在窗口内 → 只加抖动;窗口未到 → 今天窗口内随机;已过 → 明天。
    随机落点让"每晚 20:00 准时发"这种自律再次不成为指纹。
    """
    (sh, sm), (eh, em) = window
    start = base.replace(hour=sh, minute=sm, second=0, microsecond=0)
    end = base.replace(hour=eh, minute=em, second=0, microsecond=0)
    if base > end:                        # 今日窗口已过 → 明天
        start += timedelta(days=1)
        end += timedelta(days=1)
    if base >= start:                     # 已在窗口内,原样 + 抖动
        return base + timedelta(seconds=jitter_s)
    span = int((end - start).total_seconds())
    return start + timedelta(seconds=random.randint(0, span) + jitter_s)


def prime_window_in_day(acc: Account, day) -> tuple[datetime, datetime]:
    """`day` 当天该平台的黄金窗口 `[start, end]`(按 chronotype 平移)。

    ★ 窗口边界的**单一来源**(2026-11-20)。以前只有"窗口内随机一点"那一半
      (`prime_time_in_day`),没有"窗口到几点为止"那一半 —— 于是
      `next_post_day` 的错开逻辑把任务一路推到 23:07 / 23:55(微博窗口
      21:00-22:40),名义上"已过黄金窗口",实际是熬夜发帖。
      只要有人要问"这还在窗口里吗",就必须问同一份窗口定义。
    """
    win = _PLATFORM_WINDOWS.get(acc.platform)
    if win is None:
        start = datetime(day.year, day.month, day.day, 9, 0)
        return start, start + timedelta(hours=2)
    chrono = (acc.profile.chronotype if acc.profile else "") or "day"
    (sh, sm), (eh, em) = _chronotype_window(win, chrono)
    return (datetime(day.year, day.month, day.day, sh, sm),
            datetime(day.year, day.month, day.day, eh, em))


def prime_time_in_day(acc: Account, day) -> datetime:
    """`day` 当天该平台黄金窗口内的随机时刻(按 chronotype 平移)。

    无窗口定义的平台原样返回 09:00+0~2h(与旧行为一致)。
    """
    start, end = prime_window_in_day(acc, day)
    span = max(int((end - start).total_seconds()), 60)
    return start + timedelta(seconds=random.randint(0, span))


def next_prime_time(acc: Account, after: datetime) -> datetime:
    """`after` 之后的下一个黄金窗口内随机时刻。

    ★ 2026-11-16。重排/顺延以前各自落点:退避落 `now+delay`、休息日落
      `09:00+0~2h` —— **谁都不看平台黄金窗口**。后果实测得很清楚:
      微博窗口是 21:00-22:40,实际 5 条里 3 条落在 09:2x-09:40,全部来自
      `next_post_day` 那条 09:00 硬编码带;知乎窗口 20:00-21:40,今天这条
      落在 11:01。**固定上午发**是比"每天同一分钟"更稳的机器画像,而且
      绕过了当初调研黄金窗口的全部理由(知乎赛马期/贴吧躲夜间机审/微博高峰)。
      现在所有改 `scheduled_at` 的路径统一过这里。
    已在窗口内 → 原样返回(不打乱正常计划)。
    """
    win = _PLATFORM_WINDOWS.get(acc.platform)
    if win is None:
        return after
    chrono = (acc.profile.chronotype if acc.profile else "") or "day"
    (sh, sm), (eh, em) = _chronotype_window(win, chrono)
    for i in range(0, 4):
        d = after.date() + timedelta(days=i)
        start = datetime(d.year, d.month, d.day, sh, sm)
        end = datetime(d.year, d.month, d.day, eh, em)
        if after >= start and after <= end:
            return after
        if end <= after:
            continue
        s = max(start, after)
        span = int((end - s).total_seconds())
        if span <= 0:
            continue
        return s + timedelta(seconds=random.randint(0, span))
    return after


def _chronotype_window(win: tuple[tuple[int, int], tuple[int, int]],
                       chronotype: str) -> tuple[tuple[int, int], tuple[int, int]]:
    """按账号作息倾向平移黄金窗口(2026-11-06 接线,chronotype 以前是假配置)。

    - early:整体提前 1h(早起人群),起始不早于 6 点
    - night:整体推后 1h(夜猫人群),但尾部最多超出原窗口 20 分钟 ——
      贴吧 10-15 点安全时段是吧务/机审实证,不能为差异化把号推进夜间机审
    同平台同窗口是"所有号同一分钟档发布"的群体指纹;作息错开让相位
    天然分散,这是行为差异化的零成本手段。
    """
    (sh, sm), (eh, em) = win
    start_m = sh * 60 + sm
    end_m = eh * 60 + em
    late_cap = end_m + 20                   # 尾部硬上限:原窗口 + 20 分钟
    if chronotype == "early":
        start_m = max(start_m - 60, 6 * 60)
        end_m -= 60
    elif chronotype == "night":
        start_m += 60
        end_m = min(end_m + 60, late_cap)
    if end_m <= start_m:                    # 平移后窗口非法(挤没了) → 不平移
        return win
    return ((start_m // 60, start_m % 60), (end_m // 60, end_m % 60))


def schedule(db: Session, plans, st: Settings | None = None) -> list[PublishTask]:
    """把 Agent 的计划落成任务(不立即发,由调度器按 `scheduled_at` 取)。

    ★ 2026-11-20:落点撞上这个号的**休息日**就直接挪到下一个非休息日。
      以前不看 —— 11-19(周四,正是 #3 微博的休息日)照样生成了 4 条任务,
      每条都要等到发前彩排才被拦、再顺延,留下 4 条"任务#xx 彩排未过"的
      告警。**可预知的条件要在排程时就用掉**,不该让下游反复撞墙。
    """
    st = st or get_settings()
    out = []
    base = datetime.now()
    #: 本次已分配的 (账号, 落点) —— 同号两条任务落在同一刻会互相撞平台日限
    #: (知乎滚动 24h 只放 1 篇),后到的那条必失败且白耗一次彩排。
    used: list[tuple[int, datetime]] = []
    for i, p in enumerate(plans):
        jitter = random.randint(0, 240)
        acc = db.get(Account, p.account_id)
        when = base + timedelta(seconds=i * post_delay(st) + jitter)
        if acc is not None and _is_rest_day(acc, db, when.date()):
            when = next_post_day(acc, db)
        elif acc is not None:
            win = _PLATFORM_WINDOWS.get(acc.platform)
            if win is not None:
                # ★ 黄金窗口吸附(2026-11-06 调研):知乎贴冷启动赛马期、
                #   贴吧躲夜间机审、微博贴活跃高峰;窗口内随机相位
                # ★ 作息错开(2026-11-06 接线):同平台账号按 chronotype
                #   平移窗口,相位不再全体同档
                chrono = (acc.profile.chronotype if acc.profile else "") or "day"
                when = _snap_prime_time(base, jitter,
                                        _chronotype_window(win, chrono))
        # ★ 同号错开(2026-11-20):`next_post_day` 只看**库里已有的** pending,
        #   同一轮刚算出来还没落库的它看不到 ⇒ 同号两条计划可能算出同一刻。
        #   这里按"45 分钟内算撞"往后推,和 `next_post_day` 用同一个口径。
        for _ in range(6):
            clash = any(a == p.account_id
                        and abs((when - w).total_seconds()) < 45 * 60
                        for a, w in used)
            if not clash:
                break
            when += timedelta(minutes=random.randint(45, 110))
        used.append((p.account_id, when))
        t = PublishTask(material_id=p.material_id, account_id=p.account_id,
                        target_id=p.target_id, scheduled_at=when)
        db.add(t)
        out.append(t)
    db.commit()
    return out
