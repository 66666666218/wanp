# -*- coding: utf-8 -*-
"""转存换链(L3)—— 别人的链 → 我自己的链。

★ 本模块是本项目**独有**的能力:所有 GitHub 对标项目都只发不采、不换链。

## 盘型范围:只做三家(百度 / 夸克 / 迅雷)
三家之外 `_kind_of` 判 `unsupported`,**直接丢弃不重试**。

## ★ 死链终态判定(redian 用 15 条死链换来的教训)
- 措辞**明确**的 → `skipped`(终态,不再重试)
- 措辞**含糊**的 → `failed`,留一轮再试
旧实现一律记 failed,结果死链每天重试一遍,永远重试不完。
"""
from __future__ import annotations

import hashlib
import logging
import re
from datetime import datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.db.models import Material, PanAccount, PanLink, SourcePost
from app.services.pan_space import (describe as describe_space,
                                    is_space_error, share_required_bytes,
                                    space_verdict)
from app.services.risk_rules import media_piracy_reason
from config.settings import Settings, get_settings
from vendor._compat import get_logger, throttled_log
from vendor.pan_urls import kind_of

logger = get_logger(__name__)

#: ★ 只收**措辞明确**的。含糊的宁可留 failed 再试一次,也别误判终态
DEAD_LINK_HINTS = (
    "分享地址已失效", "链接失效", "分享不存在", "分享已取消", "分享已被删除",
    "分享文件已被删除", "文件不存在", "已被和谐", "违规内容", "含违规",
    "41011",                    # 夸克:分享地址已失效
    "get_share_user_banned",    # 迅雷:分享者被封
)


def is_dead_link(message: str) -> bool:
    return any(h in (message or "") for h in DEAD_LINK_HINTS)


def cookie_ready(kind: str, st: Settings | None = None,
                 db: Session | None = None) -> bool:
    """该盘型有没有**一条可用** cookie(账号池里的,或 `.env` 里的)。

    ★ 2026-10-19 修:以前没配 cookie 时 `_transfer_baidu` 返回
    `{"message": "未配置 pan_baidu_cookie"}`,`_fail` 顺手把它记成 `failed`,
    而 `failed` **不再参与 `pending` 选取**。于是调度器每 30 分钟啃 10 条,
    几小时后 44 条 pending 全变 failed —— 等真的填了 cookie,
    `bridge_pending` 一条都选不到,**转存永远停在"待处理 0"**。
    症状是全绿的("作业跑成了"),实质是队列被自己吃空了。
    这类"配置缺失被写成业务失败"的构型,与第 7 轮 `.err` 是同一族。

    ★ 2026-10-25(多号池):口径交给 `pan_accounts.has_cookie` ——
      "配没配"不再等于"读一个 .env 字段",而是"池里或环境里有没有活的一条"。
      两处各判一次必然漂移:池里有号、这里读 .env 说没有 ⇒ 整轮跳过,
      界面写"未配置 cookie"而池子里明明挂着两个号。
    """
    from app.services.pan_accounts import has_cookie

    return has_cookie(db, kind, st or get_settings())


#: 需要 cookie/凭据才能转存的盘型(2026-10-25 起三家全接)
COOKIE_KINDS = ("baidu", "quark", "xunlei")

#: 配额缓存已搬到 `pan_accounts`(2026-10-25)。多号池要按 cookie 逐个查,
#: 两份缓存必然出现"池里说满了、转存说没满"—— 缓存 key 也统一成 cookie 指纹。
#: 这里只留一个薄壳 `quota_state`,不再自持缓存。

#: 配额被挡时每轮最多跑几条**只判重**(2026-10-19)。
#: 判重每条要打一次分享页请求;不限量的话 527 条一起打会被百度限流,
#: 20:00 之后连正常采集都跟着变慢(记账用 limit,别指望"反正不转存所以无所谓")。
_DEDUP_ONLY_MAX = 6


def quota_state(kind: str, st: Settings | None = None,
                db: Session | None = None,
                need: int | None = None) -> tuple[bool, str, dict]:
    """该盘型**现在能不能转存**。返回 `(可以, 原因, 配额详情)`。

    ★ 2026-10-19 新增:百度实测 `total=5.10TB used=4.74TB expire=true` ——
      SVIP 过期后空间降级到 2TB,账号处于**超额**状态,百度拒绝一切转存
      (连 0 字节的目录分享都回 `errno=-32 剩余空间不足`)。
      没有这道门,调度器每 30 分钟啃 10 条,每条记一次 `failed`,
      试满 5 次转 `skipped` ⇒ **续费之后那些完好无损的链已经被系统自己判死了**。
      这与 `cookie_ready` 是同一族教训:"外部前置条件缺失"绝不能写成"业务失败"。
    ★ 查不到配额(`ok=False`)时**放行**:不能因为配额接口抖动就停掉整个转存链路。

    ★ 2026-10-25(多号池):从"一个号能不能写"变成"**有没有哪个号能写**"。
      以前百度被锁 = 整个盘型 hold(750 条链全停),而池里第二个号明明还有空间。
      现在逐个账号问配额,挑第一个"确定装得下 `need`"的;全被锁才 False,
      并且**逐条给出原因**(哪个号、为什么)—— 只回一句"空间不足"等于让人自己猜。
    ★ 详情里带 `cookie`/`label`:转存必须用**同一个**号的 cookie。
      检查用 A 号、写用 B 号,"这个号还有空间"就成了空话。
    """
    st = st or get_settings()
    from app.services import pan_accounts

    if db is None:
        # 兼容:没有会话时只认 `.env`(调用方本该传 db;这里不静默假装池子是空的)
        creds = pan_accounts.pool(None, kind, st)
        if not creds:
            return False, f"未配置 {pan_accounts.ENV_FIELD.get(kind, kind)}", {}
        c = creds[0]
        # ★ 2026-11-24:夸克**接上了**配额门。以前这里写着"夸克未接配额门,
        #   放行而非冒充已检查" —— 那时确实没有接口;现在
        #   `/1/clouddrive/member` 证明了有,而 #7 剩 138KB 还被放行,
        #   白跑 478 次转存。查得到就必须查。
        info = pan_accounts.quota_for(c.cookie, st, kind=kind)
        info = {**info, "cookie": c.cookie, "label": c.label}
        if info.get("blocked"):
            return False, info.get("reason") or "空间不足", info
        return True, "", info

    cred, info, why = pan_accounts.pick(db, kind, st, need=need)
    if cred is None:
        return False, (why or "没有可用的网盘账号"), {}
    return True, "", {**info, "cookie": cred.cookie,
                      "label": cred.label, "account_id": cred.account_id}


def quota_ready(kind: str, st: Settings | None = None,
                db: Session | None = None) -> tuple[bool, str]:
    """该盘型现在能不能转存(薄壳,见 `quota_state`)。"""
    ok, why, _info = quota_state(kind, st, db)
    return ok, why


def reuse_ready(kind: str, st: Settings | None = None,
                db: Session | None = None) -> tuple[bool, str]:
    """跨盘复用专用判据:**那个盘上的链现在打不打得开**。

    ★ 与 `quota_ready`(能不能**写**)是两个问题,不能互相顶上(2026-10-25):
      复用的链在**对方服务器**上,我这边有没有那个盘的 cookie、有没有空间,
      跟"这条链能不能打开"无关。
    ★ 所以:那个盘**一个号都没配** ⇒ **不知道**,放行(第 ㉗ 条:不知道 ≠ 坏)。
      以前这里错用了 `quota_ready`,于是"夸克没配 cookie"被当成"夸克不可用",
      连带把一条本来能直接复用的链又去转了一遍 —— 多花一次转存,还可能失败。
    ★ 只有"那个盘的号**确定**都被锁了"才拦:锁住的号建出来的链,人点开是
      错误页;发出去比不发更糟(错链让人怀疑我们发的每一条)。
    """
    st = st or get_settings()
    from app.services import pan_accounts

    creds = pan_accounts.pool(db, kind, st)
    if not creds:
        # 没有号 ⇒ 没有"被锁"这回事,也就不据此下结论
        return True, ""
    rows = ([r for r in db.scalars(select(PanAccount).where(
        PanAccount.kind == kind)).all()] if db is not None else [])
    live = [r for r in rows if r.enabled]
    if not live:
        return True, ""
    # ★ 2026-11-24 改对了:这里**不许**用 `quota_for` 的 `blocked`。
    #   `blocked` 的头号含义是"**空间满**",而空间满跟"已经建好的链能不能
    #   打开"毫无关系 —— 盘塞满了,链照样能点开。旧实现只有百度走 quota、
    #   夸克走 blocked 快照,而夸克**从不**置 blocked,于是这个错一直没暴露;
    #   本月夸克接上真配额后,#7 的"空间将满"会立刻把 153 条夸克链判成
    #   "不可复用" —— 一个正确的新读数触发一个错误的旧判据。
    #   现在只认**账号级封锁**(封禁/失效/违规):那才会让人点开看到错误页。
    blocked_reasons = [(r.blocked_reason or "") for r in live
                       if pan_accounts._blocked_fresh(r)]
    hard = [w for w in blocked_reasons
            if any(h in w for h in _ACCOUNT_BAN_HINTS)]
    if hard and len(hard) == len(live):
        return False, hard[0][:120]
    return True, ""


#: 这些提示说明"账号侧写能力被锁",不是这条链的问题
_QUOTA_HINTS = ("剩余空间不足", "空间不足", "errno=-32")

#: **账号级封禁**(不是空间满)—— 只有这类才会让"已经建好的链"点开是错误页。
#: 空间满只是不能写,链照样能读;把两者混成一个 `blocked` 会误伤复用。
_ACCOUNT_BAN_HINTS = ("封禁", "封号", "冻结", "限制使用", "违规", "已失效")


def _mark_quota_blocked(reason: str, cookie: str = "",
                        db: Session | None = None,
                        account_id: int | None = None) -> None:
    """把这份 cookie 置为 blocked:后续整轮不再往这个号打转存请求。

    依据是**平台自己回的错误** —— 比再查一次 `/api/quota` 更可信(也省一次请求)。
    ★ 必须按 cookie 置:池里有多个号,把"其中一个满了"记成"整家盘满了",
      就是又回到"750 条链全 hold"那个坑。
    ★ **两件事都做**(2026-10-25 冒烟抓到只做了一半):①内存缓存
      (`mark_blocked`,省请求)②DB 行(`block_row`,面板才看得见)。
      只写缓存时,用户打开控制台看到的是一片绿,而实际这个号已经被百度拒了。
    ★ `account_id` 优先于指纹寻址:迅雷轮换 refresh_token 后指纹会变
      (见 `pan_accounts._row_by_cred`),行 id 永远稳定。
    """
    from app.services import pan_accounts

    ck = cookie or pan_accounts.primary_cookie("baidu", get_settings())
    pan_accounts.mark_blocked(ck, reason)
    pan_accounts.block_row(db, ck, reason, account_id=account_id)



def _fail(pan: PanLink, message: str, db: Session,
          need: int | None = None, free: int | None = None,
          cookie: str = "", account_id: int | None = None) -> dict:
    """统一失败处理:**死链是终态,其余可重试**。

    ★ **编程错误必须单独识别**:把 `TypeError`(参数名写错)、`AttributeError`
    (调了上游不存在的私有方法)当成"业务失败"记 `failed`,会导致
    **每 30 分钟重试一次、永远重试不完**,而控制台只看到一片 `failed`
    看不出是代码 bug —— 这正是上游"死链一律记 failed"那个坑的代码版。
    所以这类错误:打 `logger.exception`(带堆栈)+ 记终态。

    ★ `need`/`free` = 这一条至少要占多少 / 盘上还剩多少(转存前判重时顺手
      读到的)。带上它们才能把空间不足**拆成两种**(2026-10-20):
        · 单包太大(`need > free`)⇒ `space_short`:只不搬**这一条**,
          链路照推,别的链照样转;不消耗重试次数。
        · 盘真的满了/账号被锁 ⇒ 走下面的配额分支(整轮 hold)。
      不拆的后果:一个 7TB 的包会把**整条转存链**停掉,而盘里明明还有 6TB。
    ★ `cookie`:这条链是用**哪个号**试的。配额被锁要按号记账 ——
      池里有多个号时,"其中一个满了"记成"整家盘满了"就白搭了多号池。
    """
    # ★ "需提取码"**不是死链**(2026-10-19):我们自己的报错文案里带
    #   "链接失效或需提取码",死链判定一看见"链接失效"就记终态 skipped ——
    #   于是一条只是**缺码**的链被永久判死。等提取码补回来时它已经不在队列里,
    #   永远不会再试。缺码是可修复的,必须留 failed 可重试。
    if any(h in (message or "") for h in NEED_PWD_HINTS):
        pan.status = "failed"
        pan.dead_reason = ("缺提取码(可补码后重试): " + (message or ""))[:255]
        pan.checked_at = datetime.now()
        db.add(pan)
        db.commit()
        return {"status": pan.status, "dead": False, "message": message}
    # ★ 单包太大(2026-10-20):**先于**配额分支判 —— 它和"盘满"的修法相反。
    #   判据必须是 `need > free` 两边都有数;任何一边不知道都往下走
    #   (不知道 ≠ 这个包装不下,宁可多试一次)。
    if is_space_error(message) and space_verdict(need, free) == "short":
        pan.tries = max(0, int(pan.tries or 0) - 1)
        pan.status = "space_short"
        pan.dead_reason = ("单包比剩余空间大(不是链的问题,清盘/续费/换账号后可搬): "
                           + describe_space(need, free))[:255]
        pan.checked_at = datetime.now()
        db.add(pan)
        db.commit()
        logger.info("转存跳过(单包太大,不消耗重试):%s", pan.origin_url[:60])
        return {"status": "space_short", "dead": False, "message": message}
    # ★ 配额被锁**不是这条链的错**(2026-10-19):`errno=-32 剩余空间不足` 是
    #   账号级写能力被锁(实测 SVIP 过期后超额,连 0 字节目录都拒)。
    #   两件事必须做:① 这次**不算一次尝试**(回滚 tries)—— 否则续费那天
    #   这些链已经"试满 5 次"被判成 skipped,资源白丢;② 缓存置 blocked,
    #   后续整轮不再傻打请求。这是 `cookie_ready` 的同一族:外部前置条件
    #   缺失不能写成业务失败。
    if any(h in (message or "") for h in _QUOTA_HINTS):
        pan.tries = max(0, int(pan.tries or 0) - 1)
        # ★ account_id 必须带上(2026-10-25 冒烟抓到):迅雷的 refresh_token
        #   会轮换,轮换后 blob/指纹都变了 —— 只按指纹找行会**找不到**,
        #   而"找不到"不报错,只是悄悄没置锁,面板上那个号还是绿的。
        _mark_quota_blocked(message or "空间不足", cookie, db,
                            account_id=account_id)
        pan.status = "failed"
        pan.dead_reason = ("配额不足(账号写能力被锁,续费/清空间后自动恢复): "
                           + (message or ""))[:255]
        pan.checked_at = datetime.now()
        db.add(pan)
        db.commit()
        logger.warning("转存被配额挡住(不计入重试次数):%s", (message or "")[:120])
        return {"status": pan.status, "dead": False, "message": message}
    bug = message.startswith(("TypeError", "AttributeError", "NameError",
                              "ImportError", "ModuleNotFoundError"))
    if bug:
        logger.exception("转存代码缺陷(已记终态,勿重试):%s", message)
        pan.status = "skipped"
        pan.dead_reason = f"[code-bug] {message}"[:255]
    elif is_dead_link(message):
        pan.status = "skipped"
        pan.dead_reason = (message or "")[:255]
    else:
        pan.status = "failed"
        pan.dead_reason = (message or "")[:255]
    pan.checked_at = datetime.now()
    db.add(pan)
    db.commit()
    return {"status": pan.status, "dead": pan.status == "skipped", "message": message}


#: 已经确认存在的转存目标目录(进程内)。key = (cookie 头, dir)
_BAIDU_DIR_OK: set[tuple[str, str]] = set()

#: 这些提示说明"只是缺提取码",不是死链
NEED_PWD_HINTS = ("需提取码", "需要提取码", "提取码错误", "缺少提取码",
                  "提取码不正确")


def recover_missing_codes(db: Session, limit: int = 300) -> int:
    """补码自愈(2026-11-04):从源帖正文回挖提取码,救回"缺提取码"的链。

    ## 为什么需要它
    缺码链**不会自愈**(`_should_skip`:"缺提取码,补码后才会重试",本轮
    不打请求)—— 只会越积越多。实测:218 条 `failed|缺提取码` 卡死,其中
    116 条的源帖正文里**本来就写着提取码**,当初采集时窗口没抓到。

    ## 怎么做
    复用 `pan_codes.code_for_link`(按 share id 定位链后窗口取码,
    **不猜**——窗口里没有就返回空),对每条缺码链回查源帖 title+snippet;
    挖到就回填 `src_pwd` 并复位重试(status=pending、清死因、tries=0)。

    ★ 只动 `failed` 且死因以"缺提取码"开头的链:pending 的链还没试过,
    缺码可能正常(夸克免码),轮到它时转存流程自己会处理;别把没坏的事
    务重置了 tries 计数。

    返回本次补上的条数。调度器每轮转存前调用(见 `_run_bridge`)。
    """
    from app.services.pan_codes import code_for_link

    rows = db.execute(
        select(PanLink, SourcePost.title, SourcePost.snippet)
        .outerjoin(SourcePost, SourcePost.id == PanLink.source_post_id)
        .where(PanLink.status == "failed",
               PanLink.dead_reason.like("缺提取码%"),
                or_(PanLink.src_pwd.is_(None), PanLink.src_pwd == ""))
        .limit(limit)).all()
    fixed = 0
    for pan, title, snippet in rows:
        code = code_for_link(f"{title or ''}\n{snippet or ''}",
                             pan.origin_url or "")
        if not code:
            continue
        pan.src_pwd = code[:16]
        pan.status = "pending"
        pan.dead_reason = ""          # NOT NULL 列,清死因用空串
        pan.tries = 0
        # ★ 刷 checked_at(2026-11-05):它是 expire_stale_pending 的"新鲜度"锚点,
        #   不刷的话刚补码复活的链立刻被判"入队超龄"清掉 —— 白救。
        pan.checked_at = datetime.now()
        fixed += 1
    if fixed:
        db.commit()
    return fixed

#: ★ "这条链能用吗 / 还要不要再试"的口径**搬去 `app/services/pan_status.py`**
#:   (2026-10-22 架构审查 P0-1:同一判据原先在 pan_bridge / pan_health /
#:   控制台各写一份,加新状态必然漂移)。这里 import 过来用,不再自造一份。
from app.services.pan_status import TODO_STATUSES, is_usable

# ---------------- 标题匹配自有资源(2026-10-31,"不转存直接发"的兜底层) ----------------
#: 标题去噪:盘链标题里的水分词。不去掉会把"《X》高清全集4K资源分享"
#: 对成完全不同的东西。⚠️ 保持与实测脚本同一份口径(2026-10-31 实测:
#: 无关资源相似度上限 0.44,同款资源在 0.95+,阈值 0.92 有充足间隔)。
_TITLE_NOISE = re.compile(
    r"(网盘|百度云|百度网盘|夸克网盘|阿里云盘|资源|分享|链接|下载|观看|更新"
    r"|完整版?|全集|高清|无水印|超清|蓝光|1080p|4k|提取码|访问码|免费|领取|在线)",
    re.I)


def _norm_title(s: str) -> str:
    """标题归一:去标点/空白、转小写、去水分词 —— 只留真正的"资源名"。"""
    return _TITLE_NOISE.sub("", re.sub(r"[^\w\u4e00-\u9fff]+", "", (s or "").lower()))


#: 子串命中的最短可信长度(2026-11-25)。
#: ★ 为什么要有:`ppt模版`(5 字)、`中国风笔刷`(5 字)这类**通用短名**会被
#:   `fn in title` 判成 1.00 命中任意长标题,直接发出**错的资源**。
#:   而合法的"标题内嵌资源名"形态(`…以便阅读。「全新版大学英语视听说教程1 王敏华`)
#:   里,资源名一般 ≥ 8 字,抬到 8 正好把通用短名挡在外面。
_CONTAIN_MIN = 8


def _title_hit(title_n: str, file_n: str) -> bool:
    """归一标题与归一文件名是否**同一份资源**。

    两条路:①一方包含另一方 —— 但被包含的那一方必须够长(见 `_CONTAIN_MIN`);
    ②否则交给相似度(`_reuse_by_title` 里按阈值判)。
    """
    if not title_n or not file_n:
        return False
    if title_n in file_n or file_n in title_n:
        return min(len(title_n), len(file_n)) >= _CONTAIN_MIN
    return False


def _reuse_by_title(db: Session, pan: PanLink, st: Settings) -> dict | None:
    """第 4 层判重兜底:清单读不到时,按**来源帖标题**对自有盘文件索引。

    ★ 为什么需要它:上面三层判重全部依赖"能读到源分享的清单"——
      分享失效/需提取码/真空分享时判不了重,只能排队转存;而转存被配额挡住
      时(百度 #2 已 98%),这类链就永远积压(实测 1092 条 pending 全是这路)。
      但"要的资源可能早就在盘里" —— 对一遍文件索引,重合就直接建链去发,
      一次转存都不用(`/share/pset` 不占空间,配额门挡不住它)。

    ★ 只做**高置信**匹配(`pan_title_match_ratio`,默认 0.92):
      发错资源比发不出更伤 —— 阈值宁高勿低,中间地带放走去正常转存。

    ★ 命中后登记 `resource_key="title:<归一标题哈希>"`:同标题的链下次
      直接在 `find_share` 命中,不再重复建链。
    """
    if not pan.source_post_id:
        return None
    from app.db.models import PanFile, SourcePost
    from app.services import pan_accounts
    from app.services.pan_library import (find_share, path_tag, real_path,
                                          remember_share)

    sp = db.get(SourcePost, pan.source_post_id)
    title = _norm_title(getattr(sp, "title", "") or "")
    if len(title) < 6:
        return None                      #: 太短,匹配不置信

    #: 已为这个标题建过链 → 直接复用,不再打建链接口
    key = "title:" + hashlib.sha1(title.encode()).hexdigest()[:16]
    mine = find_share(db, "baidu", key)
    if mine and mine.share_url:
        pan.our_url = mine.share_url
        pan.pwd = mine.pwd or ""
        pan.status = "reused"
        pan.dead_reason = f"标题匹配自有资源({mine.sample or key})"[:255]
        pan.checked_at = datetime.now()
        db.add(pan)
        db.commit()
        logger.info("标题匹配复用(已建过):%s → %s", pan.origin_url[:50],
                    mine.share_url[:50])
        return {"status": "reused", "our_url": mine.share_url, "pwd": pan.pwd,
                "dead": False, "message": "自有盘已有同款(按标题匹配),复用已有链"}

    #: 粗筛 + 精比,挑最像的一个文件(目录名包法五花八门,只比文件)
    from difflib import SequenceMatcher

    def _grams(s: str, n: int = 2) -> set[str]:
        return {s[i:i + n] for i in range(len(s) - n + 1)} if len(s) >= n else {s}

    tg = _grams(title)
    best, best_row = 0.0, None
    rows = db.scalars(select(PanFile).where(
        PanFile.kind == "baidu", PanFile.is_dir == False,  # noqa: E712
        PanFile.size > 0)).all()
    for r in rows:
        fn = _norm_title(r.name or "")
        if len(fn) < 6:
            continue
        if _title_hit(title, fn):
            best, best_row = 1.0, r
            break
        fg = _grams(fn)
        if len(tg & fg) / max(1, min(len(tg), len(fg))) < 0.3:
            continue                     #: 2-gram 重叠太低,精确比也没意义
        ratio = SequenceMatcher(None, title, fn).ratio()
        if ratio > best:
            best, best_row = ratio, r
    if best_row is None or best < float(st.pan_title_match_ratio):
        return None

    #: 建链要百度登录态:账号池优先(被锁的号**建链照样能建** —— 不占空间,
    #: 所以这里故意不走 `candidates`(它会把被锁号全筛掉),直接用凭据池。
    #: ★ 必须**按索引标签挑号**(2026-11-25):文件在 `[pan8]` 里,却拿 #2 的
    #:   cookie 去分享 → `errno=-3 文件已被删除或移动`,与"资源真没了"同形。
    tag = path_tag(best_row.path)
    ck = pan_accounts.cookie_for_tag(db, "baidu", tag) \
        or next((c.cookie for c in pan_accounts.pool(db, "baidu", st)
                 if (c.cookie or "").strip()), "") \
        or (st.pan_baidu_cookie or "").strip()
    if not ck:
        logger.info("标题匹配命中但无百度凭据,放回转存队列:%s(→ %s)",
                    title[:30], best_row.name[:40])
        return None

    from vendor.baidupan_transfer import BaiduPanClient

    try:
        res = BaiduPanClient(ck).share_own_paths([real_path(best_row.path)],
                                                 share_pwd=st.pan_share_pwd)
    except Exception as exc:  # noqa: BLE001 - 建链失败放回队列,下轮再试
        logger.warning("标题匹配建链失败(%s):%s —— %s",
                       best_row.name[:40], type(exc).__name__, str(exc)[:80])
        return None
    if not res.get("share_url"):
        return None

    pan.our_url = res["share_url"]
    pan.pwd = res.get("password", "") or ""
    pan.status = "reused"
    pan.dead_reason = f"标题匹配自有资源({best_row.name})"[:255]
    pan.checked_at = datetime.now()
    db.add(pan)
    db.commit()
    #: 登记进资源库:同标题的链下次 `find_share` 直接命中
    try:
        remember_share(db, "baidu", key, pan.our_url, pan.pwd,
                       [{"name": best_row.name, "size": int(best_row.size or 0),
                         "is_dir": False}])
    except Exception as exc:  # noqa: BLE001 - 记账失败不许带崩建链
        logger.warning("登记标题匹配分享失败(不影响本次):%s", exc)
    logger.info("标题匹配自有资源:%s → %s(%.2f)%s", title[:30],
                pan.our_url[:50], best, best_row.name[:30])
    return {"status": "reused", "our_url": pan.our_url, "pwd": pan.pwd,
            "dead": False,
            "message": f"自有盘已有同款资源(按标题匹配 {best:.2f}),直接建链去发"}


def link_ready(pan: PanLink | None) -> bool:
    """这条盘链现在能不能拿出去发:状态可用 **且** 真有我们自己的地址。"""
    return is_usable(pan)


def _reuse(db: Session, pan: PanLink, st: Settings) -> tuple[dict | None, dict]:
    """三层判重的第 1、2 层。返回 `(命中结果|None, 已读到的清单)`。

    ★ 顺序不能反:先看"有没有链",再看"有没有文件"。
      反过来会先撞上"文件在但没链"的死结,把本可以直接复用的链也跳掉。
    ★ 第二个返回值是**顺手带出来**的:转存成功后登记分享链要用同一份清单,
      再调一次 `share_manifest` = 白打一次网盘接口（还会把"登记失败"
      变成另一个可能出错的点）。
    """
    empty: dict = {}
    if pan.kind not in ("baidu", "quark"):
        return None, empty
    from app.services.pan_library import (already_have, find_share,
                                          find_share_anywhere,
                                          share_manifest)

    man = share_manifest(pan.kind, pan.origin_url, st,
                         password=(pan.src_pwd or ""), db=db)
    if not man.get("ok"):
        # ★ 拿不到清单 ≠ 空分享。**不许**据此判重,照旧转存(最坏是多转一次)
        logger.info("判重跳过(清单读不到):%s —— %s",
                    pan.origin_url[:60], man.get("reason"))
        return None, empty

    key = man["key"]
    hit = find_share(db, pan.kind, key)
    if hit and hit.share_url:
        pan.our_url = hit.share_url
        pan.pwd = hit.pwd or ""
        pan.status = "reused"
        pan.dead_reason = f"复用已有链({hit.sample})"
        pan.checked_at = datetime.now()
        db.add(pan)
        db.commit()
        logger.info("复用已有链:%s → %s", pan.origin_url[:50], hit.share_url[:50])
        return {"status": "reused", "our_url": hit.share_url, "pwd": pan.pwd,
                "dead": False, "message": "我们建过这条链,直接复用"}, man

    # ★ 跨盘复用(2026-10-22 接线):同一份资源我在**另一个盘**上建过链,
    #   这个盘就不必再转一次。现在百度被锁(SVIP 过期 + 超额)而夸克还没配
    #   cookie,正是"能不能换个盘的链用"这个场景。
    #   ⚠️ 唯一硬门槛:那个盘**现在还活着**(见 `reuse_ready`)。不查就复用
    #   会把一条打不开的链发出去 —— 那比不复用更糟(死链人点一次就走,
    #   错链让人怀疑我们发的每一条)。
    #   ⚠️ 只看"那个盘还能不能打开"(见 `reuse_ready`),**不看**能不能写:
    #   链是对方服务器上的,只要那个盘没被锁就还能打开;而"能不能写"是
    #   转存时才需要的。
    for other in sorted(find_share_anywhere(db, key), key=lambda r: r.kind):
        if other.kind == pan.kind or not (other.share_url or "").strip():
            continue
        ok, why = reuse_ready(other.kind, st, db)
        if not ok:
            logger.info("跨盘复用跳过(%s 不可用:%s):%s",
                        other.kind, why[:40], pan.origin_url[:50])
            continue
        pan.our_url = other.share_url
        pan.pwd = other.pwd or ""
        pan.status = "reused"
        pan.dead_reason = f"跨盘复用({other.kind}:{other.sample})"[:255]
        pan.checked_at = datetime.now()
        db.add(pan)
        db.commit()
        logger.info("跨盘复用:%s → %s(%s)", pan.origin_url[:50],
                    other.share_url[:50], other.kind)
        return {"status": "reused", "our_url": other.share_url, "pwd": pan.pwd,
                "dead": False,
                "message": f"{other.kind} 盘已有这条链,直接复用"}, man

    cov = already_have(db, pan.kind, man["entries"])
    if cov["total"] and cov["ratio"] >= max(0.0, float(st.pan_dup_ratio)):
        # 文件在,但**没有链** —— 不能假装能发。如实记终态,等人接建链接口
        pan.status = "duplicate"
        pan.dead_reason = (f"我盘已有 {cov['matched']}/{cov['total']} 个文件,"
                           f"但无对应分享链(建链接口未接)")[:255]
        pan.checked_at = datetime.now()
        db.add(pan)
        db.commit()
        logger.info("跳过转存(已有 %d/%d):%s", cov["matched"], cov["total"],
                    pan.origin_url[:60])
        return {"status": "duplicate", "dead": True,
                "message": pan.dead_reason}, man
    return None, man


def bridge(db: Session, pan: PanLink, st: Settings | None = None) -> dict:
    """转存一条链并生成我们自己的分享链接。

    返回 `{"status", "our_url", "pwd", "dead", "message"}`。

    ★ 2026-10-19 起**先判重再转存**(见 `pan_library` 模块 docstring):
      `reused` = 复用我建过的链(不转存);`duplicate` = 我盘已有文件但没有链
      (不转存,但不冒充可用)。只有前两层都不命中才真的去转存。
    """
    st = st or get_settings()
    k = pan.kind or kind_of(pan.origin_url)
    # ★ 尝试次数在**真正动这条链之前**那句计(见下面),这里不再提前加:
    #   上面有"缺码短路"不打算请求的分支,提前加会把重试次数白白吃掉。
    if k == "unsupported":
        pan.status = "unsupported"
        db.add(pan)
        db.commit()
        return {"status": "unsupported", "message": "三家之外的盘型,不处理"}

    reused, man = _reuse(db, pan, st)
    if reused is not None:
        return reused

    # ★ 盗版影视闸(2026-11-24)—— 资源侧**唯一一条"动作直接封号"**的路。
    #   判在后面而不是采集入库时,是因为清单(`man`)才是真相:采集标题可能
    #   被打码(`Z_战丨丨丨狼丨2`)、也可能是空;清单里的文件名是平台给的原文。
    #   为什么必须挡:夸克 #7 名下 153 条自有分享里 55 条是院线新片/剧集,
    #   11-18 一天建 20 条,随后账号被限「分享+转存」双功能(41031/41030),
    #   名下 3,400 条分享连带全废 —— 清盘救不回来,只能换号。
    #   ⚠️ 落 `skipped`(终态)而不是 `failed`:这条路重试一万次也不会变好,
    #   还会把每条链白打一次接口(第 ㉗ 条:可预知拦截不该让下游反复撞)。
    if man.get("ok"):
        _why_piracy = media_piracy_reason(
            pan.src_title or "",
            *[str(e.get("name") or "") for e in (man.get("entries") or [])[:40]])
        if _why_piracy:
            pan.status = "skipped"
            pan.dead_reason = f"{_why_piracy}｜不转存(盗版影视封号)"
            pan.checked_at = datetime.now()
            db.add(pan)
            db.commit()
            logger.warning("跳过盗版影视:%s → %s",
                           (pan.origin_url or "")[:60], _why_piracy)
            return {"status": "skipped", "dead": False,
                    "message": f"{_why_piracy}:盗版影视会把号做死"
                               f"(夸克 41030/41031 实证),这条不转存"}

    # ★ 第 4 层兜底(2026-10-31):清单读不到 → 按来源帖标题对自有盘索引,
    #   重合就直接建链去发(不转存、不占空间)。放在这里而不是配额门之后:
    #   建链不需要写配额,被配额挡住的轮次照样能把"已有同款"的链发出去。
    if reused is None and not man.get("ok"):
        hit_title = _reuse_by_title(db, pan, st)
        if hit_title is not None:
            return hit_title

    # ★ 缺码的链**不要每 30 分钟重试一次**(2026-10-19):上次已经因为缺提取码
    #   失败,而现在依然没有码 —— 再打一次请求结果只会一模一样,白白把网盘
    #   接口打到限流,还让日志全是同一条错误。等补到码(或换了新帖)再试。
    #   ★ 夸克同款(2026-10-24 夜审第 1 轮):夸克分享也能设提取码,缺码时
    #   stoken 401 走的是同一条 NEED_PWD_HINTS 分类;只堵百度不堵夸克,
    #   等于让夸克缺码链每半小时锤一次接口。
    if (k in ("baidu", "quark") and not (pan.src_pwd or "").strip()
            and (pan.dead_reason or "").startswith("缺提取码")):
        return {"status": "failed", "dead": False,
                "message": "缺提取码,补码后才会重试(本轮不打请求)"}

    # ★ cookie 门(2026-10-22 补,位置**在 `_reuse` 之后**):`bridge_pending`
    #   本来就按 `cookie_ready` 过滤盘型,但 `bridge()` **自己**没有这道门 ——
    #   谁直接调单条转存,未配 cookie 会一路走到 `_transfer_*` 返回
    #   "未配置 pan_xxx_cookie",被记成 `failed` 并吃掉一次重试;
    #   试满 `pan_retry_max` 之后链被判死,而用户配好 cookie 那一刻它
    #   已经不在队列里了(第 ㉗ 条:配置/外部条件缺失不是业务失败)。
    #   ⚠️ 为什么放在判重**之后**:`_reuse`(含跨盘复用)是**只读**的,
    #   不需要这个盘的写权限 —— 没配 cookie 时"我盘里到底有没有"照样能答,
    #   和配额门同一条道理。放前面就把这条唯一还能产出的答案也挡了。
    if k in COOKIE_KINDS and not cookie_ready(k, st, db):
        return {"status": "no_cookie", "dead": False,
                "message": f"未配置 {k} 网盘 cookie —— 本条不转存,"
                           f"也不消耗队列与重试次数"}

    # ★★★ 单包空间预判的输入要**先**算出来(2026-10-25 调整顺序):
    #   `need` 现在直接参与**挑号** —— "这个包 6.88TiB,A 号只剩 0.84TiB、
    #   B 号还有 6.04TiB"时应该一开始就选 B。以前先用 A 过配额门再在下面判
    #   `space_short`,结果整条链被标成"装不下",而池里明明有一个装得下的号。
    #   判重那一步已经读到清单(`man`),不利用它就是白读。
    need = share_required_bytes(man) if man.get("ok") else None

    # ★ 配额门 + **选号**(必须在 `tries += 1` **之前**):账号写能力被锁时
    #   转存必然被拒,这时候记一次"尝试"没有任何信息量,只会把链推向"试满判死"。
    #   判重(`_reuse`)已经在上面跑过了,所以"我盘已有"的链照样能复用出结果 ——
    #   配额只挡**真的要落盘**那一小部分,正是用户要的"已有就不要转存"。
    #   `qinfo` 仍一并带出来给下面的空间预判用(**同一次查询,别再打一次接口**),
    #   并且它带着**被选中的那个号**的 cookie(qinfo["cookie"]) —— 转存必须用同一个号。
    ok_q, why_q, qinfo = quota_state(k, st, db, need=need)
    if not ok_q:
        # ★ 节流(2026-11-04):同一原因每条链报一遍,一轮重复 N 次 → 30 分钟一条
        throttled_log(logger, logging.INFO, f"quota-gate:{k}",
                      "配额门:本轮只判重不转存(%s)", (why_q or "")[:100])
        # ★ 状态单独给 `quota_hold`,**不是 failed**:DB 里的状态一个字都不改
        #   (链还是 pending,配额恢复后能继续做),但统计里必须能和
        #   "真的失败了"分开 —— 否则界面上会显示"这批链全坏了"。
        return {"status": "quota_hold", "dead": False,
                "message": f"配额门:本轮只判重不转存({why_q})"}

    cookie = (qinfo.get("cookie") or "").strip()
    free = qinfo.get("left") if qinfo.get("ok") else None
    if space_verdict(need, free) == "short":
        pan.status = "space_short"
        pan.dead_reason = ("单包比剩余空间大(不是链的问题,清盘/续费/换账号后可搬): "
                           + describe_space(need, free))[:255]
        pan.checked_at = datetime.now()
        db.add(pan)
        db.commit()
        logger.info("转存跳过(单包太大:%s):%s", describe_space(need, free),
                    pan.origin_url[:60])
        # ★ 不增 tries:这一条**没被试过**,是环境装不下它。
        #   增一次就离"试满判死"近一步,而判死之后清出空间也不会再搬它。
        return {"status": "space_short", "dead": False,
                "message": describe_space(need, free)}

    # ★ 计数只算**真的动了这次链**的尝试:上面那条"缺码短路"没打任何请求,
    #   不能让它把重试次数吃掉(否则补到码时已经"试满",链被判死)。
    pan.tries = int(pan.tries or 0) + 1
    db.add(pan)

    # ★ 多号池换号重试(2026-10-25):首选号被平台回"空间不足"时,**换下一个再试一次**。
    #   为什么需要:配额探针有 10 分钟缓存(期间盘可能正好被搬满),`/api/quota`
    #   本身也可能与实际写能力不一致。"这条链去哪都装不下"是 `space_short`,
    #   "这个号装不下"换号就能成 —— 旧实现把两者混成一个 `failed`,而重试还是
    #   同一个号,于是永远好不了。
    #   ⚠️ 最多换 1 个号(总请求 ≤2):池里 5 个号全是满的时候,不该把一条链
    #     打成 5 次请求 —— 那是把"盘满了"变成自己锤接口。
    from app.services import pan_accounts

    # ★ 候选带着**行 id**:迅雷按 `xunlei#<row_id>` 读凭据,轮换写回也落在这一行
    #   (按指纹寻址会在轮换后失配 —— 指纹随 blob 变,行 id 永不变)。
    tries_ck: list[tuple[str, int | None]] = (
        [(cookie, qinfo.get("account_id"))] + [
            (c.cookie, c.account_id) for c, _i in pan_accounts.candidates(
                db, k, st, need=need, n=2)[0] if c.cookie != cookie][:1]
        if k in ("baidu", "quark", "xunlei") else [])
    tries_ck = [t for t in tries_ck if t[0]]

    res: dict = {}
    used = cookie
    used_acct: int | None = qinfo.get("account_id")
    for idx, (ck, ck_acct) in enumerate(tries_ck):
        used, used_acct = ck, ck_acct
        try:
            if k == "quark":
                res = _transfer_quark(pan.origin_url, st,
                                      pwd=(pan.src_pwd or ""), cookie=ck)
            elif k == "baidu":
                res = _transfer_baidu(pan.origin_url, st,
                                      pwd=(pan.src_pwd or ""), cookie=ck)
            elif k == "xunlei":
                res = _transfer_xunlei(pan.origin_url, st, cookie=ck,
                                       account_id=ck_acct)
            else:
                return _fail(pan, f"未支持的盘型:{k}", db)
        except Exception as exc:  # noqa: BLE001
            pan_accounts.credit(db, used, ok=False,
                                reason=f"{type(exc).__name__}: {exc}"[:180],
                                account_id=used_acct)
            return _fail(pan, f"{type(exc).__name__}: {exc}"[:255], db,
                         need=need, free=free, cookie=used,
                         account_id=used_acct)
        if res and (res.get("unsupported") or res.get("share_url")):
            break
        msg = (res or {}).get("message", "转存未返回链接")
        # ★ 账号级空间错(**不是**"这个包太大")且还有备选号 ⇒ 换号重试,
        #   这条链的状态一个字都不改(`tries` 已经算过一次真实尝试了)。
        account_level = (is_space_error(msg)
                         and space_verdict(need, free) != "short")
        if account_level and idx + 1 < len(tries_ck):
            logger.info("转存换号重试(%s):%s", (msg or "")[:60],
                        pan.origin_url[:50])
            _mark_quota_blocked(msg or "空间不足", ck, db, account_id=ck_acct)
            pan_accounts.credit(db, ck, ok=False,
                                reason=f"空间不足({(msg or '')[:80]})",
                                account_id=ck_acct)
            res = {}
            continue
        pan_accounts.credit(db, ck, ok=False, reason=(msg or "")[:180],
                            account_id=ck_acct)
        return _fail(pan, msg, db, need=need, free=free, cookie=ck,
                     account_id=ck_acct)

    # ★ 明确标记 unsupported 的走终态
    if res and res.get("unsupported"):
        pan.status = "unsupported"
        pan.dead_reason = (res.get("message") or "")[:255]
        pan.checked_at = datetime.now()
        db.add(pan)
        db.commit()
        return {"status": "unsupported", "message": res.get("message", "")}

    if not res or not res.get("share_url"):
        return _fail(pan, (res or {}).get("message", "转存未返回链接"), db,
                     need=need, free=free, cookie=used,
                     account_id=used_acct)

    pan.our_url = res["share_url"]
    pan.pwd = res.get("password", "") or ""
    pan.status = "done"
    pan.checked_at = datetime.now()
    db.add(pan)
    db.commit()
    # ★ 这个号搬成了一条(面板上"哪个号在干活"就靠它)
    pan_accounts.credit(db, used, ok=True, account_id=used_acct)

    # ★ 刚建出来的链进资源库(用**判重时已经读到的那份清单**,不再打一次接口)
    if man.get("ok"):
        try:
            from app.services.pan_library import remember_share

            remember_share(db, k, man["key"], pan.our_url, pan.pwd, man["entries"])
        except Exception as exc:  # noqa: BLE001 - 记账失败不许带崩转存
            logger.warning("登记分享链失败(不影响本次转存):%s", exc)
    logger.info("转存成功:%s → %s", pan.origin_url[:60], pan.our_url[:60])

    return {"status": "done", "our_url": pan.our_url, "pwd": pan.pwd, "dead": False}


#: 入队超过这么多天的待转存链,直接判"过时效"跳过(2026-11-05,用户要求)。
#: 实测依据:队列里最老的一批 pending(10-30 采的)抽 8 条**全是死链** ——
#: 它们排在队首((tries, id) 排序),每轮白耗分享页/判重请求。
_QUEUE_MAX_AGE_D = 3

#: ★ 盘"停摆"的判定窗口(2026-11-20):这么久**一条都没搬成** ⇒ 不是资源
#:   过期,是盘整体不可用(容量锁死 / 凭据砖死 / 接口全挂)。这个窗口内
#:   不做 3 天超龄清理 —— 那批链本来是好的,清掉就再也回不来。
_QUEUE_STALL_H = 24

#: ★ 硬上限(2026-11-20):盘停摆时队列可以留,但不能无限留 —— 超过这个
#:   天数无论盘好没好都清。否则一次"忘记续费"能攒出几千条僵尸队列,
#:   盘恢复后光判重就要跑一整天。
_QUEUE_HARD_AGE_D = 7


def _pan_stalled(db: Session, now: datetime,
                 kind: str | None = None) -> tuple[bool, str]:
    """这个盘(或全部盘)是不是搬不动了。返回 `(是否停摆, 说明)`。

    ★ 判据用**结果**不用状态位(2026-11-20):`pan_accounts.blocked` 只有
      百度/迅雷会置,夸克的"容量不足"是转存时才回的错误 —— 看状态位会
      把夸克停摆当成正常。
    ★ 只认 `done`(**真正写进盘**),不认 `reused`(2026-11-20 当轮修正):
      `reused` = "盘里已有,复用现成分享链",它证明的是**读**得通。实测
      11-20 上午百度三个号全被容量锁死(done 停在 04:31),但判重一直能读到
      清单 ⇒ `reused` 每轮都在刷新(最后一条 08:07)⇒ 若把 reused 也算
      "盘在工作",就永远判不出停摆,队列照样被清 —— 这正是要修的那个 bug。
      **能不能写,只有 done 能证明。**
    ★ **必须按盘型分开判**(2026-11-20 第二版):三个盘是三套账号、三套容量,
      夸克能写不代表百度能写。实测此刻正是"百度全锁、夸克正常",
      全局判据会把百度的队列一起判成"环境正常"⇒ 那 163 条照样被清。
      ⇒ 停摆是**每个盘各自的事**,不是整机的事。
    ★ 这个盘队列里没东西时不判停摆:没需求谈不上"搬不动",报了只是噪音。
    """
    cond = [PanLink.status.in_(("pending", "space_short"))]
    if kind:
        cond.append(PanLink.kind == kind)
    n_pending = int(db.scalar(
        select(func.count()).select_from(PanLink).where(*cond)) or 0)
    if n_pending == 0:
        return False, ""
    q = select(func.max(PanLink.checked_at)).where(PanLink.status == "done")
    if kind:
        q = q.where(PanLink.kind == kind)
    last_write = db.scalar(q)
    label = f"{kind} " if kind else ""
    if last_write is None:
        return True, f"{label}从未成功转存过"
    gap_h = (now - last_write).total_seconds() / 3600
    if gap_h > _QUEUE_STALL_H:
        return True, f"{label}最近一次转存成功是 {gap_h:.0f}h 前"
    return False, ""


def expire_stale_pending(db: Session) -> dict:
    """把「等了太久还没转成」的待转存链批量清出队列(每轮转存前跑一次)。

    ## 判"老"的口径
    `coalesce(checked_at, created_at)` = 这条链**最后一次被有意义地碰**的时间:
    - 老的、从没轮到的 pending:`checked_at` 为空 → 按 `created_at` 算 → 超龄 ✓
    - 补码自愈复活的:恢复时刷 `checked_at`(见 `recover_missing_codes`)→ 不误杀 ✓
    - 配额门挡下但每轮还在做判重的(quota_hold 保持 pending):bridge 每次碰它
      都刷 `checked_at` → 不误杀;真被锁死 3 天后也会自然过期(该停了)✓

    ## 顺手清队列内重复
    同一条 `origin_url` 在 pending 里出现多次时(采集端可能重复采到),
    只留最早一条,其余标 skipped —— 转存两遍同样的东西纯属浪费配额。

    ★ 只动 `pending`/`space_short`:`failed` 有自己的 tries 退避重试,
      试满会被既有逻辑转终态,不归这个闸管。

    ## ★ 盘停摆时不许清(2026-11-20 实证)
    11-18~11-20 百度三个号全被容量锁死(SVIP 过期超额)、夸克 #7 满,
    期间 `bridge_pending` 一条也搬不成 —— 但本闸照跑,**305 条本该好用的
    待转存链被按"超龄"判成 skipped**。等盘续费恢复,那批链已经不在队列里,
    等于系统自己把资源全扔了。这不是"资源过时效",是**环境不可用**。
    现在**按盘型**看 `_pan_stalled`:哪个盘停摆,就只清它超过硬上限(7 天)的,
    其余留着;别的盘正常就照常清。
    """
    now = datetime.now()
    cutoff = now - timedelta(days=_QUEUE_MAX_AGE_D)
    hard_cutoff = now - timedelta(days=_QUEUE_HARD_AGE_D)
    stat = {"expired": 0, "dup": 0}

    # ★ 按盘型分别判停摆(带缓存,同一盘只查一次)
    _stall_cache: dict[str, tuple[bool, str]] = {}

    def _stalled(kind: str) -> tuple[bool, str]:
        k = kind or ""
        if k not in _stall_cache:
            _stall_cache[k] = _pan_stalled(db, now, kind or None)
        return _stall_cache[k]

    # ★ 一个想清楚之后**刻意不做**的分支(2026-11-20):本来还想逐条问
    #   "这条链入队之后盘写成功过没有"(`last_write <= created_at` 则保留)。
    #   推了一遍发现它与"未停摆 + 超龄"**逻辑互斥**,永远不会成立:
    #       未停摆 ⇒ last_write > now-24h;超龄 ⇒ created_at < now-3d
    #       ⇒ created_at < last_write,条件恒假。
    #   留着就是个"看着像把关、实际一次不响"的假安全网(同类:`make_material`
    #   里那个两两相似度复查,第 6 轮已删)。真机制 = 按盘 24h 窗口 + 7 天硬上限。

    rows = list(db.scalars(select(PanLink).where(
        PanLink.status.in_(("pending", "space_short")))).all())
    for pan in rows:
        last = pan.checked_at or pan.created_at
        if last is None:
            continue
        if last >= hard_cutoff:
            stalled, _why = _stalled(pan.kind)
            if stalled:
                stat.setdefault("stalled_kinds", set()).add(pan.kind)
                continue          # 这个盘停摆:留(硬上限以下)
            if last >= cutoff:
                continue          # 没超龄(last 比 3 天前更晚)
        stalled, why = _stalled(pan.kind)
        pan.status = "skipped"
        # ★ 死因要写清楚是"排队太久"还是"盘一直坏":后者人要看盘,
        #   前者要看采集端。都写"入队超龄"就分不出该修哪头。
        pan.dead_reason = (
            f"盘停摆({why})且入队 >{_QUEUE_HARD_AGE_D}天未转成,过期清理"
            if stalled else
            f"入队超龄(>{_QUEUE_MAX_AGE_D}天未转成,资源已过时效)")[:255]
        db.add(pan)
        stat["expired"] += 1

    kinds = stat.pop("stalled_kinds", set())
    if kinds:
        stat["stalled"] = ";".join(sorted(kinds))
        stat["note"] = (f"盘停摆({'/'.join(sorted(kinds))})—— 这些盘的队列不清,"
                        f"只清超过 {_QUEUE_HARD_AGE_D} 天的")
        logger.warning("转存队列暂缓清龄:%s", stat["note"])

    # 队列内重复:同 origin_url 取 id 最小的留着
    seen: dict[str, int] = {}
    for pan in sorted(rows, key=lambda p: p.id):
        key = (pan.origin_url or "").strip()
        if not key:
            continue
        first = seen.setdefault(key, pan.id)
        if first != pan.id and pan.status == "pending":
            pan.status = "skipped"
            pan.dead_reason = f"队列内重复:同链待办#{first}"
            db.add(pan)
            stat["dup"] += 1
    if stat["expired"] or stat["dup"]:
        db.commit()
    return stat


def bridge_pending(db: Session, n: int = 10, kind: str | None = None,
                   st: Settings | None = None) -> dict:
    """批量转存待处理的链。返回统计(含死链率 —— 这个数字决定采集策略)。

    ★ **cookie 没配的盘型整轮跳过,不碰队列**(见 `cookie_ready`)。
      以前会把它记成 `failed`,等于用"配置缺失"把待办队列吃掉:
      填 cookie 那一刻已经没有 pending 可做了,而界面上一片"已完成/无待处理"。
    """
    st = st or get_settings()
    # ★ 超龄闸+队列内去重(2026-11-05):先把"等太久/重复排队"的死重量清出去,
    #   再捞队列 —— 否则老死链永远排在 (tries, id) 队首白耗请求配额。
    stale: dict = {}
    try:
        stale = expire_stale_pending(db) or {}
    except Exception as exc:  # noqa: BLE001 - 清不动就照旧,别挡转存
        logger.warning("expire_stale_pending 失败(忽略):%s", exc)
    # ★ 盘停摆时把结论带出去(2026-11-20):队列被冻结这件事必须在
    #   `/api/pipeline/bridge` 的返回里看得见,否则运维只看到"pending 一直在涨"
    #   而不知道该去续费网盘还是查采集端。
    frozen = ({"frozen": stale.get("stalled"),
               "note": stale.get("note", "")} if stale.get("stalled") else {})
    ready = [k for k in COOKIE_KINDS if cookie_ready(k, st, db)]
    want = [kind] if kind else list(ready)
    # 指定的盘型没 cookie / 一个可转存的盘型都没有 → 什么都不做
    want = [k for k in want if k in ready]
    if not want:
        n_pending = int(db.scalar(
            select(func.count()).select_from(PanLink)
            .where(PanLink.status == "pending")) or 0)
        return {"total": 0, "done": 0, "dead": 0, "failed": 0,
                "pending_left": n_pending,
                "skipped": f"未配置网盘 cookie,本轮不消耗队列(待处理 {n_pending} 条仍在)"}

    # ★ 配额门(2026-10-19):账号写能力被锁时**不能整轮什么都不做** ——
    #   判重层(`_reuse`)是**只读**的,不占空间、不需要写权限,它产出的
    #   `reused`/`duplicate` 正是用户最想要的答案("这条我盘里到底有没有")。
    #   所以:被挡的盘型照样捞队列,每条在 `bridge()` 里撞上配额门后返回
    #   `quota_hold`,判重结果照常产出,一条都不转存。
    #   ⚠️ 但必须**限量**:判重每条要打一次分享页请求,527 条一起打会被限流。
    #   ⚠️⚠️ 2026-10-31 修「饥饿」:**被挡盘型与可用盘型必须分开捞队列**。
    #     以前一看到 blocked 就把本轮总名额压到 _DEDUP_ONLY_MAX(6),而队列按
    #     (tries, id) 排序 —— 被锁盘型(百度)早期积压的 tries=0 大军永远排在
    #     前面,每轮撞配额门后状态一字不改(仍 pending、tries=0),下一轮还是
    #     捞同一批;于是同轮里**能正常转存的盘型(夸克)被连坐饿死**(363 条
    #     tries=0 一条都没轮到)。正确做法:可用盘型吃满 n 条名额,被挡盘型
    #     只分一小份判重名额(它们反正只产判重答案,不转存)。
    blocked: dict[str, str] = {}
    for k in want:
        ok_q, why_q = quota_ready(k, st, db)
        if not ok_q:
            blocked[k] = why_q or "空间不足"
    free_kinds = [k for k in want if k not in blocked]
    # 被挡盘型合计的判重名额:单盘型仍尊重传入 n(可能比 _DEDUP_ONLY_MAX 还小)
    held_n = min(n, _DEDUP_ONLY_MAX) if blocked else 0
    if blocked and free_kinds:
        held_n = min(_DEDUP_ONLY_MAX // max(1, len(blocked)) or 1,
                     _DEDUP_ONLY_MAX)

    # ★ 队列池(2026-10-20 起含 `space_short`):
    #   `space_short` = "这一条比剩余空间大"。它**不是失败**,清出空间/续费后
    #   很可能就搬得动了,所以不能像 skipped 那样永不回头;但也不能每条都重算 ——
    #   那会让同一批大包每 30 分钟把配额接口打一遍。折中:进池,但**刚判过的
    #   跳过**(`pan_space_recheck_h` 内不重探),和 `verify` 的 TTL 同一个思路。
    #   ⚠️ `tries < pan_retry_max` 这个条件对 space_short **天然不触发**
    #   (它从不增 tries),所以不会被"试满判死"那段逻辑顺手判死。
    recheck_h = max(1, int(getattr(st, "pan_space_recheck_h", 24) or 24))
    cutoff = datetime.now() - timedelta(hours=recheck_h)
    q = select(PanLink).where(
        PanLink.status.in_(TODO_STATUSES),
        PanLink.tries < max(1, int(st.pan_retry_max)),
        # space_short 只在"离上次判定过去够久"之后才重探;另外两个状态无条件进池
        or_(PanLink.status != "space_short",
            PanLink.checked_at.is_(None),
            PanLink.checked_at < cutoff))

    def _fetch(kinds: list[str], limit: int) -> list[PanLink]:
        if limit <= 0 or not kinds:
            return []
        qq = q.where(PanLink.kind.in_(kinds))
        return list(db.scalars(
            qq.order_by(PanLink.tries, PanLink.id).limit(limit)).all())

    # ★ 分池捞取(见上面「饥饿」注释):可用盘型吃满 n;每个被挡盘型
    #   只拿 held_n 条判重名额 —— 它们不转存,只把"我盘有没有"的答案做出来。
    rows: list[PanLink] = _fetch(free_kinds, n)
    for k in blocked:
        rows += _fetch([k], held_n)
    # ★ 试满次数还失败的,转终态 —— 否则它会一直躺在"可重试"里,
    #   每轮都占一个名额又永远做不成,把真能做的链挤在队列后面。
    #   ⚠️ 必须按 `want` 过滤:本轮没跑的盘型(比如配额被锁的百度)不许被顺手判死。
    over = list(db.scalars(select(PanLink).where(
        PanLink.status == "failed",
        PanLink.kind.in_(want),
        PanLink.tries >= max(1, int(st.pan_retry_max))).limit(50)).all())
    for p in over:
        p.status = "skipped"
        p.dead_reason = (f"试了 {p.tries} 次仍失败:" +
                         (p.dead_reason or ""))[:255]
        db.add(p)
    if over:
        db.commit()
    stat = {"total": len(rows), "done": 0, "reused": 0, "duplicate": 0,
            "dead": 0, "failed": 0, "quota_hold": 0, "space_short": 0,
            "attempted": 0}
    for pan in rows:
        r = bridge(db, pan, st)
        s = r["status"]
        if s == "done":
            stat["done"] += 1
            stat["attempted"] += 1
        elif s == "reused":
            stat["reused"] += 1
        elif s == "duplicate":
            stat["duplicate"] += 1
        elif s == "quota_hold":
            # ★ 不是失败:账号写能力被锁,这条链本身有没有问题还不知道。
            #   单独计数,既不污染 dead_rate,也不让界面显示成"全失败"。
            stat["quota_hold"] += 1
        elif s == "space_short":
            # ★ 同样不是失败(2026-10-20):是**这一条**比剩余空间大。
            #   清出空间/续费/换账号后它可能就搬得动了,所以既不进 dead_rate
            #   也不该让人以为"这批链全坏了"。
            stat["space_short"] += 1
        elif r.get("dead"):
            stat["dead"] += 1
            stat["attempted"] += 1
        else:
            stat["failed"] += 1
            stat["attempted"] += 1
    if rows:
        # ★ 死链率的分母是**真发了转存请求的条数**,不是捞出来的条数:
        #   quota_hold/space_short 一条请求都没打,把它们算进分母会把死链率
        #   冲淡(10 条里 1 死 + 9 条被配额挡 ⇒ 显示 10%,实际是 100%)。
        denom = stat["attempted"] or 1
        stat["dead_rate"] = f"{stat['dead'] / denom * 100:.0f}%"
        # ★ 判重省下的次数 = 复用 + 已有。这个数字是"三盘互通"到底有没有用的
        #   唯一证据 —— 不算出来就只能信口说"省了"。
        stat["saved_by_dedup"] = stat["reused"] + stat["duplicate"]
    if blocked:
        stat["quota_blocked"] = blocked
    if frozen:
        stat.update(frozen)
    return stat


def verify(db: Session, pan: PanLink, st: Settings | None = None,
           force: bool = False) -> tuple[bool, str]:
    """★ 发帖前二次验活。发一条死链出去 = 白烧一个号的额度。

    返回 `(通过没, 原因)`。

    ⚠️ 以前这里对迅雷**分支落空后一路 fall through 到 `return True`** ——
    "没实现"被读成了"验过了",这是标准的假绿。现在未实现的盘型一律
    `(False, "…验活未实现")`,让门禁明说"不确定",而不是假装确定。

    `force=False` 时按 `pan_verify_ttl_h` 跳过刚验过的链 —— 每条帖子发之前
    都打一次网盘接口,既慢又把接口打到限流。转存成功本身已经是一次验活,
    这里补的是"转存之后又过了一段时间"的那段窗口。

    ★ 2026-10-20 加**内容体检**(`pan_verify_content`):打得开 ≠ 装的对。
      redian 出过一次真事故 —— 转存后新建的分享里是**另一个资源**,
      被当 `our_url` 用了 69 次。所以 TTL 到期真要重探的那一刻,
      顺带比一次"我方链的顶层名 vs 原分享的顶层名";只有 `货不对版` /
      `空分享` 拦,`判不了` 一律放行(**不许拿"不知道"拦人**)。
      ⚠️ 它排在活体验判**之后**:链都打不开时没有内容可判,
         先让活体那个更硬的结论说话。
    """
    st = st or get_settings()
    if not pan.our_url:
        return False, "没有我们的分享链接"
    if not force and pan.checked_at:
        age_h = (datetime.now() - pan.checked_at).total_seconds() / 3600
        if age_h < st.pan_verify_ttl_h:
            return True, f"{age_h:.1f}h 前已验过(ttl {st.pan_verify_ttl_h}h)"

    k = pan.kind or kind_of(pan.our_url)
    ok = False
    why = ""
    try:
        if k == "quark":
            from vendor.quark_transfer import QuarkTransfer

            # ★ cookie 走账号池(2026-10-25):验活读的是**我们自己的**分享,
            #   不占空间 ⇒ 池里任意一条能用的都行(`primary_cookie`)。
            from app.services.pan_accounts import primary_cookie

            ck = primary_cookie("quark", st, db)
            if not ck:
                return False, "没有可用的夸克 cookie,无法验活"
            ok = bool(QuarkTransfer(ck)._get_stoken(*_split(pan.our_url)))
            why = "" if ok else "夸克 stoken 取不到"
        elif k in ("baidu", "xunlei"):
            # ★ 2026-11-24 修(审计 #3):原来这两个分支用 `requests.head` +
            #   `status_code < 400` 判活 —— 而同仓库 `pan_liveness.py:24-32`
            #   明写"不能只看 HTTP 200,判决在 body":百度死链页 HTTP 照样 200,
            #   标题是「百度网盘-链接不存在」。HEAD 一下 <400 就放行 = 死链发得出。
            #   改用同一个三态探针:True=没证据说它死 / False=明确死 / None=探不通。
            #   verify() 是 bool 接口:只有明确"没死"才通过,探不通按"不确定不通过"
            #   (与下面"未实现不能当通过"同纪律),原因里说清是探不通还是真死了。
            from app.infra.pan_liveness import probe as liveness_probe

            alive, why = liveness_probe(pan.our_url, timeout=15)
            if alive is True:
                ok, why = True, (why or "分享页未发现死链标记")
            elif alive is False:
                ok, why = False, (why or "分享页已失效")
            else:
                ok, why = False, f"{k} 探不通(不能当通过):{why}"
        else:
            # ★ 未实现的盘型:**不确定**,不是"通过"
            return False, f"{k} 验活未实现(不能当通过)"
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {str(exc)[:120]}"

    if ok:
        # ★ 验活成功就刷新 checked_at,让 TTL 从这一刻重新起算
        pan.checked_at = datetime.now()
        db.add(pan)
        db.commit()
    # ★ 内容体检:探活刚打过,TTL 也已过期 ⇒ 这时补一次内容对比不额外破费
    #   (同一个 TTL 窗口内不会重复探)。
    if ok and getattr(st, "pan_verify_content", True):
        try:
            from app.services.link_audit import content_verdict

            verdict, detail = content_verdict(pan, st)
            if verdict in ("货不对版", "空分享"):
                # ★ 拦,但**不刷新 checked_at**:上面刚刷过,这里再刷等于
                #   把"刚判过一次"的时间戳往后推,6 小时内不会再体检。
                #   不刷它 ⇒ 下一篇文章仍会重判(直到人处理)。
                logger.warning("链内容体检拦下发帖(%s):%s —— %s",
                               verdict, pan.our_url[:60], detail[:120])
                return False, f"{verdict}:{detail}"[:200]
            if verdict == "对齐":
                logger.info("链内容体检通过:%s(%s)", pan.our_url[:50], detail[:60])
        except Exception as exc:  # noqa: BLE001 - 体检失败不许拦下发帖
            # ★ 判不了 ≠ 有问题。这里放行,只留一行日志 ——
            #   把"我没查成"当成"查出来有问题"是最糟的一种假红。
            logger.warning("链内容体检自身失败(放行):%s", exc)
    return ok, why


def _split(url: str) -> tuple[str, str]:
    """从分享链里拆 (share_id, pwd)。"""
    from urllib.parse import parse_qs, urlparse

    q = parse_qs(urlparse(url).query)
    pwd = (q.get("pwd") or [""])[0]
    sid = urlparse(url).path.rstrip("/").split("/")[-1]
    return sid, pwd


#: 目录名里的**同行引流片段**(2026-11-09)。转存别人的包时,目录名常被对方
#: 塞进自己的公众号 —— 我们分享出去的链,夸克返回的 title 正是这个目录名,
#: 读者存下来看到的是同行的号,等于替同行分发。实测样本:
#: 「svip2026公共课【公众号：玉子学习资料】」。
_PROMO_BRACKET_RE = re.compile(
    r"[【\[（(][^】\]）)]{0,30}?"
    r"(?:公众号|微信|vx|wx|v信|威信|扣扣|qq|企鹅|群号|加群|进群|"
    r"关注|私信|更多|免费|领取|获取|资料站|主页|链接)"
    r"[^】\]）)]{0,30}?[】\]）)]",
    re.IGNORECASE,
)
#: 裸露的「公众号：xxx」/「加微信 xxx」(不带括号)
_PROMO_BARE_RE = re.compile(
    r"(?:公众号|微信|vx|wx|v信|威信|qq|扣扣)\s*[:：]?\s*[A-Za-z0-9_\-\u4e00-\u9fff]{2,24}",
    re.IGNORECASE,
)
#: 清洗后残留在首尾的分隔符
_PROMO_EDGE_RE = re.compile(r"^[\s\-_·|,，、:：~]+|[\s\-_·|,，、:：~]+$")


def clean_promo_name(name: str) -> str:
    """把目录名里的同行引流片段洗掉,**只删广告、不动资源描述**。

    设计原则(宁可少删,不可误删):
      1. 只删"括号里含引流关键词"的整段,以及裸的「公众号:xxx」;
         「【2026版】」「(无水印)」这类**信息性括号原样保留**;
      2. 洗完变空的(整个名字就是广告)→ 返回空串,调用方按"不改名"处理
         —— 没有依据的名字比脏名字更危险;
      3. 结果长度不足 2 或有异常 → 回退原名。
    """
    raw = (name or "").strip()
    if not raw:
        return ""
    out = _PROMO_BRACKET_RE.sub("", raw)
    out = _PROMO_BARE_RE.sub("", out)
    out = _PROMO_EDGE_RE.sub("", out)
    out = re.sub(r"\s{2,}", " ", out).strip()
    # 洗没了 / 洗得太短(说明原文几乎全是广告,或规则误伤) → 不动
    if len(out) < 2 or len(out) < len(raw) * 0.2:
        return raw
    return out[:120]


def _clean_dir_name_for_transfer(name: str) -> str:
    """转存时传给 vendor 的 name_filter:清洗 + 保证返回值语义安全。"""
    try:
        cleaned = clean_promo_name(name)
    except Exception as exc:  # noqa: BLE001 - 规则坏了也绝不能影响转存
        logger.warning("目录名清洗异常(保持原名):%s", str(exc)[:120])
        return name
    if cleaned and cleaned != name:
        logger.info("目录名去同行引流:%r → %r", (name or "")[:50], cleaned[:50])
    return cleaned or name


# ==================== 存量盘链体检与修复(2026-11-09) ====================
# 转存时改名只覆盖**新转的**。此前的存量链早已建好,链上的 title 是快照,
# 改目录名追溯不到 —— 只能"改名 + 重建分享 + 换库里的 our_url"。
# 分两个动作:
#   `inspect_share` 只读判定(给彩排用,彩排不许有副作用);
#   `repair_share_name` 才动手(给发布路径用,只在这条链真要发出去时调)。
LINK_OK, LINK_DEAD, LINK_DIRTY, LINK_UNKNOWN = "ok", "dead", "dirty", "unknown"

#: 判定"链接死了"的词。夸克对已取消/违规的分享回的是业务错误码,
#: 文案形如「分享不存在」「该分享已被取消」。没命中就只算"问不到",
#: 不能当死链 —— 网络抖一下就把一条好链判死,比不检查更糟。
_DEAD_HINTS = ("不存在", "失效", "已取消", "被取消", "已删除", "违规", "过期",
               # ★ 2026-11-24:夸克 41031 原文是「分享者用户封禁链接查看受限」,
               #   全句里没有一个上面的词 ⇒ 被归成 `unknown`(问不到),于是
               #   账号被封后 153 条自有链**一条都没被标记**。用完整短语而不是
               #   单字"封禁":41030 是「当前用户封禁转存功能受限」,那是我方
               #   账号的写能力,不是这条链的死因。
               "分享者用户封禁")

#: 鉴权/登录类错误要先排除,否则会把"我方 cookie 过期"判成"分享已失效"。
#: ★ 这是回归测试抓出来的真缺陷(2026-11-09):「夸克 Cookie 已失效」里带
#:   "失效"二字,cookie 一过期 → 库里**每一条链**都判 dead → 全部发布被拦。
#:   旁路检查变成单点故障,比不检查更糟。
_AUTH_HINTS = ("cookie", "Cookie", "未登录", "重新复制")


def has_promo(name: str) -> bool:
    """名字里有没有同行引流片段(**只判断,不修改**)。

    为什么不拿 `clean_promo_name(name) != name` 当判据:那个函数带
    "洗完太短就回退原名"的保护 —— 「公众号：某某资料」这种整名都是广告的,
    它会原样返回,于是"洗了等于没洗"会被误判成干净。判断和清洗是两件事。
    """
    raw = (name or "").strip()
    if not raw:
        return False
    return bool(_PROMO_BRACKET_RE.search(raw) or _PROMO_BARE_RE.search(raw))


def _looks_dead(err: str) -> bool:
    """错误串像不像"分享真的没了"。命中才算死链,没命中一律当"问不到"。

    鉴权类要先排除(见 `_AUTH_HINTS`):那是我方登录态的问题,与链接无关。
    """
    e = err or ""
    if any(h in e for h in _AUTH_HINTS):
        return False
    return any(h in e for h in _DEAD_HINTS)


def inspect_share(our_url: str, st: Settings | None = None,
                  db: Session | None = None) -> dict:
    """**只读**体检一条自有分享链 → `{"state","title","reason"}`。

    `state`: `ok` 干净 / `dirty` 带同行引流 / `dead` 已失效 /
             `unknown` 问不到(网络、鉴权、非夸克链)—— 四态必须分开,
             `unknown` 绝不能当 `dead` 处理,否则盘接口抖一次就停掉全部发布。
    """
    st = st or get_settings()
    url = (our_url or "").strip()
    if not url.startswith("http"):
        return {"state": LINK_UNKNOWN, "title": "", "reason": "没有自有链接"}
    if "quark.cn" not in url:
        # 百度/迅雷的分享页 title 不显示目录名,风险形态不同,等有实证再接
        return {"state": LINK_UNKNOWN, "title": "",
                "reason": "非夸克链,暂未接体检"}
    from app.services import pan_accounts

    ck = pan_accounts.primary_cookie("quark", st, db)
    if not ck:
        return {"state": LINK_UNKNOWN, "title": "", "reason": "夸克 cookie 不可用"}
    from vendor.quark_transfer import QuarkTransfer

    meta = QuarkTransfer(ck).share_meta(url)
    if not meta.get("ok"):
        err = str(meta.get("error") or "")
        dead = _looks_dead(err)
        return {"state": LINK_DEAD if dead else LINK_UNKNOWN,
                "title": "", "reason": err[:120]}
    title = str(meta.get("title") or "")
    if has_promo(title):
        return {"state": LINK_DIRTY, "title": title,
                "reason": f"读者保存后看到的是「{title}」"}
    return {"state": LINK_OK, "title": title, "reason": ""}


def _relink_materials(db: Session, old_url: str, new_url: str) -> int:
    """素材正文/标题里写死的旧链换成新链,返回改了几条。

    ★ 只改**未发布**的素材。已发出去的帖子正文在平台上,库里改了不会
      跟着变,反而让台账和现实不符 —— 那三篇只能人工决定要不要编辑。
    """
    if not old_url or not new_url or old_url == new_url:
        return 0
    rows = db.execute(select(Material).where(
        or_(Material.body.contains(old_url),
            Material.title.contains(old_url)))).scalars().all()
    n = 0
    for m in rows:
        if m.state == "used":
            logger.warning("素材#%s 已发布,正文里的旧链无法自动替换"
                           "(需要人工编辑平台文章)", m.id)
            continue
        m.body = (m.body or "").replace(old_url, new_url)
        m.title = (m.title or "").replace(old_url, new_url)
        db.add(m)
        n += 1
    return n


def repair_share_name(db: Session, pan: PanLink,
                      st: Settings | None = None) -> dict:
    """把一条脏链修好并回写库(改名 → 重建分享 → 换 `our_url` → 同步素材正文)。

    返回 `{"ok","changed","old_url","new_url","relinked","reason"}`。
    `ok=False` 时**库里和正文一个字都没动**,旧链照旧可用 —— 修复是增强,
    失败不许把手上的资源变成死链。
    """
    st = st or get_settings()
    old_url = (pan.our_url or "").strip()
    miss = {"ok": False, "changed": False, "old_url": old_url, "new_url": "",
            "relinked": 0, "reason": ""}
    if not old_url:
        return dict(miss, reason="没有自有链接")
    if "quark.cn" not in old_url:
        return dict(miss, reason="非夸克链,暂不支持修复")
    from app.services import pan_accounts

    ck = pan_accounts.primary_cookie("quark", st, db)
    if not ck:
        return dict(miss, reason="夸克 cookie 不可用")
    from vendor.quark_transfer import QuarkTransfer

    # ★ 这条链是否已经"出门"过:被已发布素材引用的链,**不许删旧分享**。
    #   旧分享删了,平台上那篇文章里的链接立刻变死链 —— 而文章正文我们改不动
    #   (改要触发平台复检)。所以这种情况只建新链,旧链留着继续能用。
    exposed = db.execute(select(Material.id).where(
        Material.pan_link_id == pan.id,
        Material.state == "used")).first() is not None
    if exposed:
        logger.info("链#%s 已被发布过的素材引用,本次修复保留旧分享", pan.id)

    res = QuarkTransfer(ck).retitle_share(old_url, try_rename=clean_promo_name,
                                          keep_old=exposed)
    if not res.get("ok"):
        return dict(miss, reason=str(res.get("reason") or "修复失败")[:160])

    new_url = str(res.get("share_url") or "")
    if not new_url:
        return dict(miss, reason="重建分享没返回链接")

    pan.our_url = new_url
    if res.get("password"):
        pan.pwd = str(res["password"])
    pan.checked_at = datetime.now()
    db.add(pan)
    relinked = _relink_materials(db, old_url, new_url)
    db.commit()
    logger.info("存量盘链已修正:#%s %s → %s(标题「%s」,同步素材 %s 条)",
                pan.id, old_url, new_url, res.get("title"), relinked)
    return {"ok": True, "changed": True, "old_url": old_url, "new_url": new_url,
            "relinked": relinked, "reason": ""}


def _transfer_quark(url: str, st: Settings, pwd: str = "",
                    cookie: str = "") -> dict:
    """转存一条夸克链。`cookie` = **被 `pan_accounts` 选中的那个号**
    (为空时退回 `.env`,兼容旧调用点)。"""
    from vendor.quark_transfer import QuarkTransfer

    ck = (cookie or "").strip() or (st.pan_quark_cookie or "").strip()
    if not ck:
        return {"message": "没有可用的夸克 cookie(账号池和 .env 都空着)"}
    code = (pwd or "").strip()
    if code:
        # ★ 为什么嵌 URL 而不是传 `password=`(2026-10-24 夜审第 1 轮):
        #   vendor `transfer_and_share(share_url, password=…)` **收了
        #   password 却不用它取原分享的 stoken** —— 原分享的码只从
        #   `_parse_share(share_url)` 里认(搜 URL 串里的"提取码/pwd"标记),
        #   password 只在建**我方**分享时当 passcode 用。vendor 禁改
        #   ⇒ app 侧把码按 `?pwd=` 嵌进 URL,`_parse_share` 的 PWD_RE 搜
        #   整个 URL 能认(与用户手动复制带码链等价)。
        #   不嵌的后果:带码夸克分享全部 stoken 401,报"提取码错误"
        #   反复重试 —— 而我们从来没把码传过去。
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}pwd={code}"
    return QuarkTransfer(ck).transfer_and_share(
        url, save_dir=st.pan_save_dir, name_filter=_clean_dir_name_for_transfer)


def _transfer_baidu(url: str, st: Settings, pwd: str = "",
                    cookie: str = "") -> dict:
    """转存一条百度链。`cookie` = **被 `pan_accounts` 选中的那个号**
    (为空时退回 `.env`,兼容旧调用点)。

    ⚠️ 上游签名是 `password=` / `target_dir=` / `share_pwd=`,
    **不是** `pwd=` / `save_dir=`(那是夸克侧的名字)。写错会 TypeError,
    而这个错以前会被 `_fail` 吞成 `failed` 永久重试 —— 已改为记终态。

    ★ `pwd` 是**原分享的提取码**(`PanLink.src_pwd`),从帖子正文采集来的。
      以前这里固定传 `extract_pwd("", url)` —— 空正文 = 几乎永远取不到码,
      于是所有带码的百度链都报"分享页解析失败: uk=True files=0"。
    """
    from vendor.baidupan_transfer import BaiduPanClient
    from vendor.pan_urls import extract_pwd

    ck = (cookie or "").strip() or (st.pan_baidu_cookie or "").strip()
    if not ck:
        return {"message": "没有可用的百度 cookie(账号池和 .env 都空着)"}
    code = (pwd or "").strip() or extract_pwd("", url)
    c = BaiduPanClient(ck)
    # ★ 目标目录必须先存在(2026-10-19 实测:否则 errno=2 转存路径不存在,
    #   而那个错看起来像链接问题)。建目录是幂等的,但每链打一次太浪费 ——
    #   按 (cookie, dir) 记一次性成功,进程内不再重复建。
    #   ★ 多号池之后 key 必须按**这个号**算(以前读 .env 那份,换号后会重复建目录)
    #   ★ 方法名是 vendor 的 `ensure_dir`,**不是** `mkdir`(2026-10-30 实测:
    #     旧调用 `c.mkdir(...)` 撞 AttributeError,被 bridge 判成"转存代码缺陷"
    #     直接记终态 —— 5 条本来能转的链被误判死)。`ensure_dir` 无返回值、
    #     失败会抛异常,所以成功与否只能靠"没抛"来认定,不能写成 if c.xxx(...)。
    _key = (ck[:16], st.pan_save_dir)
    if _key not in _BAIDU_DIR_OK:
        c.ensure_dir(st.pan_save_dir)
        _BAIDU_DIR_OK.add(_key)
    return c.transfer_and_share(
        url, password=code, target_dir=st.pan_save_dir,
        share_pwd=st.pan_share_pwd)


def _transfer_xunlei(url: str, st: Settings, cookie: str = "",
                     account_id: int | None = None) -> dict:
    """迅雷转存(2026-10-25 接入,协议核心在 `vendor/xunlei_transfer`)。

    ★ `cookie` 参数对迅雷是**凭据 JSON**(不是 cookie);`account_id` 优先 ——
      vendor 按 `xunlei#<row_id>` 寻址读凭据,refresh_token 轮换也写回这一行。
      没有行 id(.env 兜底)才退 `xunlei#fp:<指纹>`(轮换写不回,12h 后失效)。
    ★ 返回形状对齐 `_transfer_baidu/_quark`:`{"share_url","password"}` 或
      `{"message"}`。迅雷的提取码在返回的 `code` 里,已经拼进 share_url 的
      `?pwd=`,这里拆出来单给(password 字段与百度同语义)。
    """
    from vendor import xunlei_transfer as _xt
    from app.services import pan_accounts

    if not (cookie or "").strip() and not account_id:
        return {"message": "未配置迅雷凭据 —— 控制台「网盘账号池」加一个号,"
                           "或跑 python tools/login_capture.py "
                           "--platform xunlei_pan 扫码(它不是 cookie,没法手填)"}
    key = f"xunlei#{account_id}" if account_id else \
        f"xunlei#fp:{pan_accounts.fingerprint(cookie)}"
    res = _xt.transfer_and_share(url, settings=st, cookie_key=key)
    if res.get("status") == "ok" and res.get("share_url"):
        return {"share_url": res["share_url"],
                "password": res.get("code") or ""}
    return {"message": (res.get("message") or "迅雷转存失败")}
