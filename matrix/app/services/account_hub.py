# -*- coding: utf-8 -*-
"""★ 三平台统一账号池(7 态状态机 + 分级冷却)。

改写自 `D:\\code\\redian\\app\\services\\xhs_accounts.py`(919 行)——
那是整个 redian **最值钱的设计**,本项目三平台共用一套。

## 改造点(相对上游)
1. `discover()` 改成从**本项目 DB**读(上游是从 session 文件 + cookie 库 + .env 三处扫)
2. `from_error()` 三份映射表:贴吧(aiotieba) / 知乎 / 微博
3. 新增 `warm_level` 与 `AccountProfile` 联动(上游没有养号概念)
4. 持久化落在 DB 而非 `system_config` 表

## ★ 两条不能丢的纪律(上游拿真号换来的)
1. `HARMFUL_STATES`(rate_limited / restricted)下**禁止任何重试** ——
   重试只会延长冷却,越试越糟。
2. **账号级而非档案级**:两个 profile 可能是同一个号(上游踩过),
   用 `account_tag` 识别,孪生档案取**最坏**状态。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Account, AccountEvent, WarmScore
from config.settings import Settings, get_settings
from vendor._compat import get_logger

logger = get_logger(__name__)

#: 状态 → 冷却时长
COOLDOWN: dict[str, timedelta] = {
    "guest": timedelta(minutes=5),
    "expired": timedelta(minutes=15),
    # ★ 2026-11-06 由 12h 加到 24h(知乎软压制实测):验证墙标记 ~24h 才自然
    #   消退,且**每次失败的发布尝试都会续期标记** —— 12h 到期去试=拿头撞墙
    #   还把窗口期撞没。24h + 「到期先试水」纪律(见 ALERT_HINT)。
    "need_verify": timedelta(hours=24),
    "rate_limited": timedelta(hours=3),
    "restricted": timedelta(hours=6),
}

#: need_verify 解禁后的**试水纪律**(写进告警,给人和调度器都看):
#:   第一发必须是短内容(想法/评论级),成功才恢复长文发布;失败立刻再憋 24h。
VERIFY_PROBE_HINT = ("解禁后先发一条「想法」级短内容试水;若再弹验证墙,"
                     "立即重挂 24h 冷却,严禁连试 —— 每次失败都会续期标记")

#: ★ 这三种状态**只能等**,绝不能靠重试绕过
#: `banned`(2026-11-09 补):知乎「账号已被停用」是**账号级判决**,不是限流。
#:   实测(愚夫愚妇雨):把号当 healthy 继续排发帖,每次尝试都是一次"顶风作案",
#:   而冷却机制会把 restricted 到期降 unknown → 又被选出来 → 再撞墙。
#:   放进 HARMFUL_STATES 后 pick() 永不返回;且 `mark_banned` 不写 cooldown,
#:   `recover_expired` 只捞有 cooldown 的行,所以**不会被自动解除**。
HARMFUL_STATES: frozenset[str] = frozenset({"rate_limited", "restricted",
                                            "banned"})

#: 选号优先级(数字越小越优先)
_STATE_RANK: dict[str, int] = {
    "healthy": 0, "unknown": 1, "guest": 2, "expired": 3,
    "need_verify": 4, "rate_limited": 5, "restricted": 6, "banned": 7,
}

#: 平台错误 → 池状态。**判据要落在真正要用的能力上,别靠文案措辞猜**
#: ★ 2026-11-24 更正(审计 #13):三张表**并非同构**。验证码类在知乎/微博
#:   走 need_verify,但**贴吧的「验证码/224011」是出口级 → rate_limited**
#:   (见 tieba 表下面的实证:同号读/养号都正常,只有"写"被要码)。
#:   维护时别按"三平台同构"去改贴吧分支 —— 那是把已验证的例外改回去。
#   第 7 轮夜审补上贴吧的中文关键词 —— 贴吧服务端的错误消息是中文
#   ("您操作的频率过快,请先输入验证码" 这类),只靠英文 "verify" 匹配,
#   真出现验证码墙时会被判成 unknown(5 分钟),号继续拿头撞墙;
#   映射成 need_verify(12h + 人重新登录)才会停。
#   ⚠️ 顺序即优先级:"登录" 必须排在 "验证" 前 —— "登录态验证失败"
#   是 expired 不是 need_verify,加关键词时别插到前面去。
ERROR_MAP: dict[str, dict[str, str]] = {
    "tieba": {
        "need verify": "need_verify", "verify": "need_verify",
        "频繁": "rate_limited", "frequent": "rate_limited",
        # ★ 贴吧限流的**真实文案**是"您操作的频率过快,请稍后再试"(第 8 轮
        #   夜审接错误传播时才发现:以前只收"频繁",服务端原文一个关键词都
        #   匹配不上,限流也只判 unknown)。用整词"频率过快"而不是拆开的
        #   "频率"/"过快" —— 后者会误伤"验证码发送频率过快"这类验证码文案。
        "频率过快": "rate_limited",
        "封禁": "restricted", "ban": "restricted", "block": "restricted",
        "登录": "expired", "login": "expired", "-100": "expired",
        "游客": "guest", "guest": "guest",
        # ★ 2026-11-12 二次纠正：协议路发帖回 `errno=224011 交互需要验证码`，
        #   与"滑块墙"同类 —— 要求完成一次交互验证，是**出口/频率级**。
        #   判 need_verify 就是判无期（不在 HARMFUL_STATES，没人捞它）。
        #   实证：同期同出口，同号的只读请求全正常、养号 5/5 成功，
        #   只有"写"这一个动作被要求验证 ⇒ 账号是好的，出口被标记。
        #   `验证码` 必须排在 `验证` 前面，否则永远先命中后者。
        "验证码": "rate_limited", "captcha": "rate_limited",
        "验证": "need_verify",
    },
    "zhihu": {
        # ★ 账号级判罚要排在 "403" 前面(2026-11-12)：「小陈跨考记」被平台判
        #   「您的账号由于存在异常行为暂时被限制使用」,响应是 **HTTP 403** ——
        #   dict 里 "403" 在前面,整句先命中它 → 误判 expired → 15 分钟冷却
        #   到期又放出来继续喂动作。限制使用不会自己好,只能人去过验证。
        "限制使用": "need_verify", "存在异常行为": "need_verify",
        # 2015「网络环境或行为异常」是出口/设备被判异常 —— 与内容无关,
        # 冷却后换出口重试才是正解。
        "网络环境或行为异常": "rate_limited",
        "403": "expired", "401": "expired", "login_expired": "expired",
        "429": "rate_limited", "risk": "rate_limited",
        # ★ 知乎限流的真实文案是「近期发布频率过高,请24小时后重试」
        #   (2026-10 实操复盘:该 toast 只闪 1~2 秒,「限流」二字不出现)
        #   —— 不认这两个词,限流就只会判 unknown(号白洗一遍)。
        "频率过高": "rate_limited", "限流": "rate_limited",
        "验证": "need_verify", "captcha": "need_verify",
        # ★ 停用/封号是账号级判决(2026-11-09 实测「账号已被「停用」」横幅),
        #   必须排在 "封" 前面 —— 否则只会落到 restricted,冷却到期又被放出来。
        "停用": "banned", "封号": "banned", "永久封禁": "banned",
        "封": "restricted",
    },
    "weibo": {
        "login_expired": "expired", "432": "expired", "419": "expired",
        "登录": "expired",               # m.weibo.cn 的 "请先登录"
        "risk": "rate_limited", "418": "rate_limited",
        "频繁": "rate_limited",          # "操作太频繁" / "发微博太多啦,休息一会儿吧"
        "10022": "rate_limited", "10023": "rate_limited",
        "验证": "need_verify", "captcha": "need_verify",
        "封": "restricted",
    },
}


class AccountHub:
    def __init__(self, db: Session, st: Settings | None = None) -> None:
        self.db = db
        self.st = st or get_settings()

    # ---------------- 发现 / 选择 ----------------

    def all(self, platform: str | None = None) -> list[Account]:
        q = select(Account).where(Account.enabled.is_(True))
        if platform:
            q = q.where(Account.platform == platform)
        return list(self.db.scalars(q).all())

    def recover_expired(self) -> int:
        """★ 高危状态冷却到期 → 降级 unknown(2026-11-04 补,原设计缺口)。

        HARMFUL_STATES 纪律是"冷却期内禁止重试",但冷却**结束后**没有任何
        恢复路径 —— state 永远停在 restricted/rate_limited,`pick()` 过滤
        HARMFUL_STATES、`can_post` 认 healthy,账号**永久停摆** = 上游教训
        "记号只写得进摘不掉"。处置:到期降级为 **unknown**(不是直接
        healthy —— 不开"一次成功翻案"的后门,恢复仍需真实成功动作洗白)。
        """
        now = datetime.now()
        rows = list(self.db.scalars(select(Account).where(
            Account.state.in_(HARMFUL_STATES),
            Account.cooldown_until.is_not(None),
            Account.cooldown_until < now)).all())
        for acc in rows:
            acc.state = "unknown"
            acc.cooldown_until = None
            self.db.add(acc)
            self.db.add(AccountEvent(
                account_id=acc.id, kind="cooldown_expired",
                note="高危状态冷却到期,降级 unknown 待真实动作洗白"))
        if rows:
            self.db.commit()
        return len(rows)

    def pick(self, platform: str | None = None, n: int = 1,
             min_warm: int | None = None) -> list[Account]:
        """★ 选号:healthy 优先 → unknown → 其余按冷却剩余时间排。

        `min_warm`:发帖场景传 `warm_post_gate`,养号场景不传(潜行号也要养)。
        """
        cands = [a for a in self.all(platform)
                 if not a.in_cooldown and a.state not in HARMFUL_STATES]
        if min_warm is not None:
            cands = [a for a in cands if a.warm_level >= min_warm]

        def key(a: Account) -> tuple[int, float, float]:
            # 冷却剩余越短越优先;同状态按权重降序
            left = 0.0
            if a.cooldown_until:
                left = (a.cooldown_until - datetime.now()).total_seconds()
            return (_STATE_RANK.get(a.state, 9), max(left, 0.0), -a.post_weight)

        cands.sort(key=key)
        return cands[:n]

    # ---------------- 结果上报 ----------------

    def report(self, acc: Account, ok: bool, err: str = "", *,
               platform: str | None = None) -> str:
        """报结果 → 状态迁移 + 冷却。返回新状态。"""
        if ok:
            # ★ 成功**不等于**"可以恢复任何状态"。
            #   HARMFUL_STATES / need_verify / expired 只能等人重新登录
            #   (`note_relogin`)或等冷却自然结束 —— 一次成功就洗成 healthy,
            #   等于给"HARMFUL_STATES 禁止重试"这条纪律开了一个后门。
            #   (真实风险:养号动作成功 ≠ 账号登录态健康,拿它翻案会误判。)
            if acc.state in HARMFUL_STATES or acc.state in ("need_verify", "expired"):
                self.db.commit()
                return acc.state
            acc.state = "healthy"
            acc.cooldown_until = None
            self.db.add(acc)
            self.db.commit()
            return acc.state

        new_state = self.from_error(platform or acc.platform, err)
        acc.state = new_state
        # ★ 停用没有"冷却到期"这回事(2026-11-09):写 cooldown 等于给
        #   recover_expired 一条把它降级 unknown、然后重新被选中的路。
        acc.cooldown_until = (None if new_state == "banned"
                              else datetime.now() + COOLDOWN.get(
                                  new_state, timedelta(minutes=5)))
        self.db.add(acc)
        self.db.add(AccountEvent(account_id=acc.id, kind=new_state,
                                 until=acc.cooldown_until, note=(err or "")[:200]))
        # ★ 触发风控是重罚(见 6.7.1 积分表)
        if new_state in HARMFUL_STATES:
            self.add_warm(acc, -20 if new_state == "rate_limited" else -100,
                          f"风控:{new_state}")
        self.db.commit()
        return new_state

    @staticmethod
    def from_error(platform: str, err: str) -> str:
        """平台错误串 → 状态。匹配不上就当 `unknown`(不要乱判 restricted)。"""
        s = (err or "").lower()
        for kw, state in ERROR_MAP.get(platform, {}).items():
            if kw.lower() in s:
                return state
        return "unknown"

    def note_relogin(self, acc: Account) -> None:
        """★ 人把要求做的事做完了 —— 这件事本身就是清记号的时机。

        (上游教训:记号只写得进摘不掉,会导致账号永久停用。)
        """
        acc.state = "healthy"
        acc.cooldown_until = None
        self.db.add(acc)
        self.db.add(AccountEvent(account_id=acc.id, kind="relogin_ok"))
        self.db.commit()

    # ---------------- unhuman（知乎人机验证） ----------------

    def note_read_block_kind(self, acc: Account, kind: str,
                             note: str = "") -> None:
        """记下这个号的**读侧限制类型**（如 `imfrozen`）。

        ★ 为什么要单独记（2026-11-25）：限制类型决定了处置方式，而类型只有
          `captcha_appeal` 那个接口肯说（`redirect_url` 里的 `type=`）。
          巡检本身不该为了一句话每次多打一个请求，所以由拿到类型的那次
          （`tools/zhihu_unhuman.py --get`）写一条事件，之后 `mark_unhuman`
          继承它 —— 告警文案才能说出"这是 imfrozen，写侧没事，只能人工"，
          而不是笼统的"读写全 403"。
        """
        kind = (kind or "").strip()
        if not kind:
            return
        self.db.add(AccountEvent(account_id=acc.id, kind="read_block_kind",
                                 until=None,
                                 note=f"{kind} {note}".strip()[:200]))
        self.db.commit()

    def read_block_kind(self, account_id: int) -> str:
        """该号已知的读侧限制类型，没有则空串。"""
        row = self.db.scalars(select(AccountEvent).where(
            AccountEvent.account_id == int(account_id),
            AccountEvent.kind == "read_block_kind").order_by(
            AccountEvent.id.desc()).limit(1)).first()
        if row is None or not row.note:
            return ""
        return str(row.note).split()[0]

    def unhuman_until(self, account_id: int) -> datetime | None:
        """该号还在 unhuman 退避窗口内吗？在 → 返回到期时间，否则 None。

        ★ 为什么必须"先问再探"(2026-11-18 实证)：账号被知乎固定在
          `unhuman` 通道后，**每探一次就是一次负面互动**。20 帖 × 2 请求
          / 20 分钟 ≈ 2880 次/天，等于替它把限制续期。探测本身不产生信息
          （结果必然是 403），所以这段时间唯一正确的动作是**不发请求**。

        ★ 2026-11-24 修正：**看最新一条 `unhuman` / `unhuman_clear`，谁在前信谁**。
          以前只查 `kind="unhuman"` 且 `until` 非空 —— 于是 `clear_unhuman`
          写了清除事件也摘不掉窗口（clear 的 `until` 恒为 None，被过滤掉），
          窗口必须等满 6h×2^n 才失效。
          实测代价：11-23 开了 48h 窗口（到 11-25 16:13），而 11-24 09:50
          带 cookie + 签名读 `answers/{aid}` 已回 **200**，账号早就好了；
          窗口内探活被迫走匿名，匿名现在一律 403（`need_login` / `10003`
          缺签名），于是 7 条帖永远 `probe_failed` —— **探测侧自己把恢复
          的证据挡在门外**。clear 是"真的恢复"的分界点，必须能撤销窗口。
        """
        row = self.db.scalars(select(AccountEvent).where(
            AccountEvent.account_id == int(account_id),
            AccountEvent.kind.in_(("unhuman", "unhuman_clear"))).order_by(
            AccountEvent.id.desc()).limit(1)).first()
        if row is None or row.kind == "unhuman_clear":
            return None
        if row.until is None:
            return None
        return row.until if row.until > datetime.now() else None

    def egress_wall_until(self, account_id: int) -> datetime | None:
        """该号所在出口还在"验证码墙"冷却里吗？在 → 返回到期时间。

        ★ 与 unhuman 的区别（2026-11-20 立）：unhuman 是**账号**被降权，
          换身份也躲不掉；这里是**出口 IP** 被要求人机验证 —— 贴吧
          `errno=224011`，同一出口读得通、养号也成功，只有**写**被拦。
          所以处置不同：unhuman 停"探测"，这里停"写"。

        ★ 为什么必须落库而不是只看进程内状态：11-20 13:10 与 13:20 两条
          任务在同一个出口上连撞两次 224011，中间隔 10 分钟 —— 两条各自
          吃了一次写尝试。服务重启会清掉内存态，撞墙记录必须跨重启有效。

        ★ 2026-11-24 修（与 `unhuman` 一模一样的死锁）：原来只查
          `kind="egress_wall"` 且 `until` 非空 —— 落过一条墙记录之后，
          无论后续怎么证实"墙已经过去了"，**没有任何一条记录能摘掉它**，
          只能干等时间走满。而贴吧的实证恰恰是墙会自己过去：11-22 14:00
          撞、11-23 11:36 就发成功了（21h 后）；同一天 12:31 又撞。⇒
          "等满 16h/24h"纯粹是白停。现在看最新一条
          `egress_wall` / `egress_wall_clear`，谁在前信谁。
        """
        row = self.db.scalars(select(AccountEvent).where(
            AccountEvent.account_id == int(account_id),
            AccountEvent.kind.in_(("egress_wall", "egress_wall_clear"))
        ).order_by(AccountEvent.id.desc()).limit(1)).first()
        if row is None or row.kind == "egress_wall_clear":
            return None
        if row.until is None:
            return None
        return row.until if row.until > datetime.now() else None

    def clear_egress_wall(self, acc: Account, why: str = "") -> bool:
        """**证实写通道已恢复** → 撤掉出口写冷却。返回是否真的撤了一条。

        ★ 与 `note_egress_wall` 对称（2026-11-24 立）：只记不撤 = 死锁。
          撤的判据必须来自**真实写成功**（发帖成功，或一次低风险写动作
          成功），不能是"时间到了"—— 时间到不代表墙没了，11-23 12:31
          那次就是冷却走满后立刻又撞。
        """
        if self.egress_wall_until(acc.id) is None:
            return False                    # 本来就没墙:别造无意义事件
        self.db.add(AccountEvent(account_id=acc.id, kind="egress_wall_clear",
                                 until=None,
                                 note=(why or "写通道已恢复")[:200]))
        self.db.commit()
        try:
            from app.services.alerting import resolve_alert

            resolve_alert(self.db, "egress_wall", str(acc.id))
        except Exception:                   # noqa: BLE001 - 告警坏了不许影响发布
            pass
        logger.info("账号#%s 出口写冷却已解除(%s)", acc.id, (why or "")[:60])
        return True

    def note_egress_wall(self, acc: Account, note: str = "",
                         hours: int = 4) -> datetime:
        """记一次出口验证码墙，开 `hours` 小时的**写**冷却。返回到期时间。

        ★ 不碰 `acc.state` / `cooldown_until`：账号和内容都没毛病，罚它是
          冤案（第 3 条纪律：业务否不许罚账号）。这里只做两件事：
          ① 这个号接下来 `hours` 小时内不再发起写请求；
          ② 落一条 warning 让人知道"该换出口了"。
        ★ 已有窗口期内**不重复记账、也不延长**;窗口过期后如果又撞,
          按 7 天内的撞墙次数 4h→8h→16h→24h 递增(封顶 24h)—— 出口一直
          不换就越来越少去打它,而不是每撞一次往后推一点。
        """
        from sqlalchemy import func

        cur = self.egress_wall_until(acc.id)
        if cur is not None:
            return cur
        since = datetime.now() - timedelta(days=7)
        strikes = int(self.db.scalar(
            select(func.count()).select_from(AccountEvent).where(
                AccountEvent.account_id == acc.id,
                AccountEvent.kind == "egress_wall",
                AccountEvent.ts >= since)) or 0)
        span = min(int(hours) * (2 ** min(strikes, 3)), 24)
        until = datetime.now() + timedelta(hours=max(span, 1))
        self.db.add(AccountEvent(account_id=acc.id, kind="egress_wall",
                                 until=until,
                                 note=(note or "出口要求人机验证")[:200]))
        self.db.commit()
        try:
            from app.services.alerting import raise_alert

            raise_alert(
                self.db, "egress_wall", str(acc.id),
                f"「{acc.nickname or acc.label}」出口被要求人机验证"
                f"（{note[:80]}）：同出口读正常、只有写被拦 —— 已停写 "
                f"{span}h（第 {strikes + 1} 次）。频繁出现就换一条出口。",
                level="warning")
        except Exception:  # noqa: BLE001 - 告警坏了不许影响发帖结果
            pass
        return until

    def has_open_unhuman(self, account_id: int) -> bool:
        """有没有"已发生但还没被 clear"的 unhuman？

        ★ 为什么需要这个判断（2026-11-20）：采集成功时可以顺手 `clear_unhuman`
          ——采集通了就是"真的恢复"的直接证据，比等探针更早。但**不能每次都写**
          clear 事件：一天 12 轮采集就是 12 条 `unhuman_clear`，事件表会被这类
          "什么都没发生"的记录灌满，事后复盘反而找不到真正的转折点。
          只有攒着一笔未清的账时才落一条，才等于"恢复的那一刻"。
        """
        from sqlalchemy import func

        last_unhuman = self.db.scalar(select(func.max(AccountEvent.ts)).where(
            AccountEvent.account_id == int(account_id),
            AccountEvent.kind == "unhuman"))
        if last_unhuman is None:
            return False
        last_clear = self.db.scalar(select(func.max(AccountEvent.ts)).where(
            AccountEvent.account_id == int(account_id),
            AccountEvent.kind == "unhuman_clear"))
        return last_clear is None or last_unhuman > last_clear

    def mark_unhuman(self, acc: Account, note: str = "",
                     hours: int = 6, kind: str = "") -> datetime:
        """记一次 unhuman 并开退避窗口 + 告警。返回窗口到期时间。

        ★ 不写 `acc.state`、不碰 `cooldown_until`：unhuman 是**接口级降权**
          （`/api/v4/me` 仍 200），不是登录态失效、也不是封号。改 state 会让
          `pick()` 把号整个摘掉，而专栏那条链（zhuanlan 域）其实还能走 ——
          实测 `PUT zhuanlan.../publish` 回的是 404 资源不存在，不是 403。
          这里只做两件事：**停止探测** + **让人知道要去过验证**。

        ★ 2026-11-19 指数退避：#5 实测被"准时打"了整整一天 ——
          19:15 → 01:22 → 07:23 → 13:43，**间隔正好 6 小时**，因为退避窗口
          等于巡检周期：每轮巡检时窗口刚好过期，于是又带 cookie 探一次、
          又被判 unhuman、又开 6h。这不是"运气不好"，是**设计上的共振**。
          所以第 n 次连续 unhuman 退避 `6h × 2^n`（封顶 168h / 7 天），
          让窗口一定跨过下一轮巡检。
          "连续"的口径 = 自上次 `clear_unhuman`（探测真的恢复）之后。
        """
        from sqlalchemy import func

        from app.services.alerting import raise_alert

        # 自上次"真的恢复"以来已经 unhuman 过几次 —— 决定这次退避多长
        last_clear = self.db.scalar(select(func.max(AccountEvent.ts)).where(
            AccountEvent.account_id == acc.id,
            AccountEvent.kind == "unhuman_clear"))
        q = select(func.count()).select_from(AccountEvent).where(
            AccountEvent.account_id == acc.id, AccountEvent.kind == "unhuman")
        if last_clear is not None:
            q = q.where(AccountEvent.ts > last_clear)
        strikes = int(self.db.scalar(q) or 0)
        # 6h → 12h → 24h → 48h 封顶。★ 封顶**不是**"封到 168h"：退避只是
        # "少打几次"，不是"停用"。若真的一直没人管，48h 一次的低频重试是
        # 必要的 —— 号可能自己恢复了，而 `clear_unhuman` 只在探测成功时才
        # 会被调用，没有探测就永远摘不掉。
        backoff = min(hours * (2 ** min(strikes, 5)), 48)

        until = datetime.now() + timedelta(hours=max(int(backoff), 1))
        self.db.add(AccountEvent(account_id=acc.id, kind="unhuman", until=until,
                                 note=((f"[{kind}] " if kind else "")
                                       + (note or "知乎 unhuman"))[:200]))
        self.db.commit()
        # ★ 2026-11-25 文案修正：旧文案写"任何 www 域 v4 **读写**都 403"，
        #   当天下半场实测推翻了这个说法 —— 同一个号、同一时刻：
        #     建草稿 `POST zhuanlan/api/articles/drafts` → 200（拿到 draft id）
        #     删草稿 `DELETE .../articles/{id}`          → 200
        #   也就是说**写侧完全正常，被压的只有 www 域 v4 的读**。
        #   文案把"读写全废"写死，人看到会以为号废了、只想换号；
        #   实际发帖链路一条都没受影响，只有"存活确认/采集"缺数据。
        #   需要人做的动作也因此不同：不是"抢救账号"，是"有空去解冻"。
        frozen = (kind or "").strip()
        # 没显式给类型时，继承"上一次问出来的类型"（见 note_read_block_kind）。
        # 这样同一条限制从第二次告警起文案就是准的，不必每轮重问一遍接口。
        if not frozen:
            try:
                frozen = self.read_block_kind(acc.id)
            except Exception:  # noqa: BLE001 - 记账失败不许拖崩发帖/巡检
                frozen = ""
        if frozen == "imfrozen":
            tip = ("读侧被限制（type=imfrozen，系统判定异常流量）——"
                   "**写侧正常，发帖不受影响**，缺的只是存活确认与采集。"
                   "自动申诉走不通（接口回 287「小程序暂不支持解封」），"
                   "需人工：知乎 App 摇一摇 / 绑定手机发短信 / 私信知乎小管家。")
        else:
            tip = ("读侧被要求过人机验证 ——"
                   "写侧未受影响，发帖可继续；可人工打开 "
                   "zhihu.com/account/unhuman 过验证。")
        raise_alert(
            self.db, "account_unhuman", str(acc.id),
            f"知乎 #{acc.id}「{acc.nickname}」读侧受限"
            f"（连续第 {strikes + 1} 次{f'，type={frozen}' if frozen else ''}）："
            f"{tip}已停止探测 {backoff}h。",
            level="critical")
        return until

    def clear_unhuman(self, acc: Account) -> None:
        """探测恢复正常 → 撤掉 unhuman 告警，并把**退避计数归零**。

        ★ 两件事必须一起做：只撤告警不归零，下一轮 unhuman 会接着按
          第 N 次算退避（越退越久，永不复原）；只归零不撤告警，人会一直
          看见一条早已不成立的 critical。`unhuman_clear` 事件就是那个
          "连续计数"的分界点，`mark_unhuman` 靠它数 strikes。

        ★ 幂等（2026-11-20）：**没账可清就什么都不做**。以前探针每成功一次
          都无条件写一条 clear 事件，实测 783 条账号事件里 **673 条是
          `unhuman_clear`**，而真正的 `unhuman` 只有 6 次 —— 真正有价值的
          转折点被"什么都没发生"的记录埋掉了，事后复盘时根本翻不到。
        """
        from app.services.alerting import resolve_alert

        if not self.has_open_unhuman(acc.id):
            return
        self.db.add(AccountEvent(account_id=acc.id, kind="unhuman_clear",
                                 note="探测恢复正常，退避计数归零"))
        self.db.commit()
        resolve_alert(self.db, "account_unhuman", str(acc.id))

    def mark_banned(self, acc: Account, evidence: str = "") -> None:
        """★ 平台侧「账号已被停用」—— 写死 banned,不写冷却、不自动恢复。

        为什么要单独一个入口(2026-11-09):`report(ok=False)` 的路子会按
        ERROR_MAP 猜状态、还会带冷却;停用是**平台已判决**,系统能做的只有
        "立刻停手 + 报给人申诉"。证据串原样留痕,事后能复盘是哪句话触发的。
        """
        acc.state = "banned"
        acc.cooldown_until = None
        self.db.add(acc)
        self.db.add(AccountEvent(account_id=acc.id, kind="banned",
                                 note=(evidence or "平台提示账号已被停用")[:200]))
        self.db.commit()
        # ★ 顺手撤掉在途任务(2026-11-09):号已被平台停用,排队中的任务
        #   只会一轮轮撞门禁——每 10 分钟一条 publish_fail,把真问题淹掉。
        #   撤单而不是删单:fail_reason 写清原因,复盘时还看得见。
        try:
            from app.db.models import PublishTask

            rows = self.db.scalars(select(PublishTask).where(
                PublishTask.account_id == acc.id,
                PublishTask.status.in_(("pending", "running")))).all()
            for t in rows:
                t.status = "cancelled"
                t.fail_reason = "账号已被平台停用,撤掉在途任务"
                self.db.add(t)
            if rows:
                self.db.commit()
                logger.warning("账号#%s 停用,已撤掉 %s 条在途任务",
                               acc.id, len(rows))
        except Exception as exc:          # noqa: BLE001 - 撤单失败不影响判死
            logger.warning("停用后撤单失败:%s", exc)
        logger.warning("账号#%s(%s)被平台停用:%s", acc.id, acc.label, evidence)

    def note_reinstated(self, acc: Account, note: str = "") -> None:
        """★ 人工申诉成功后的回归入口:落到 unknown,**不直接给 healthy**。

        直接给 healthy 等于相信"申诉成功=能发帖",而解封初期往往还有观察期;
        落 unknown 让下一轮真实动作(养号/首帖)去洗白,失败照常记状态。
        """
        acc.state = "unknown"
        acc.cooldown_until = None
        self.db.add(acc)
        self.db.add(AccountEvent(account_id=acc.id, kind="reinstated",
                                 note=(note or "人工申诉/解封成功")[:200]))
        self.db.commit()

    # ---------------- warm_level ----------------

    def add_warm(self, acc: Account, delta: int, reason: str = "") -> int:
        """调整 warm_level 并留痕。**钳制在 0-100**。"""
        acc.warm_level = max(0, min(100, int(acc.warm_level) + int(delta)))
        self.db.add(acc)
        self.db.add(WarmScore(account_id=acc.id, delta=int(delta), reason=reason[:128]))
        self.db.commit()
        return acc.warm_level

    # ---------------- 看板 ----------------

    def snapshot(self) -> dict[str, list[Account]]:
        """四分类:usable / wait / human / shadowed。"""
        out: dict[str, list[Account]] = {"usable": [], "wait": [],
                                         "human": [], "shadowed": []}
        for a in self.all():
            if a.state == "banned":
                # ★ 停用要人申诉,归"人的活";和限流那种"等冷却"的 shadowed
                #   分开,否则看板上会安静地少一个号,没人知道要打电话给平台。
                out["human"].append(a)
            elif a.state in HARMFUL_STATES:
                out["shadowed"].append(a)
            elif a.state == "need_verify":
                out["human"].append(a)
            elif a.can_post:
                out["usable"].append(a)
            else:
                out["wait"].append(a)
        return out

    def account_state_map(self) -> dict[str, str]:
        """★ 账号级(非档案级)状态聚合:同一 `account_tag` 取**最坏**状态。"""
        worst: dict[str, str] = {}
        for a in self.all():
            tag = a.account_tag or f"#{a.id}"
            cur = worst.get(tag)
            if cur is None or _STATE_RANK.get(a.state, 9) > _STATE_RANK.get(cur, 9):
                worst[tag] = a.state
        return worst
