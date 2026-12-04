# -*- coding: utf-8 -*-
"""★ 养号引擎(L3,自研核心)。

对标项目里只有 TiebaMecha 的 BioWarming™ 做了这件事,而它是贴吧专用。
本模块三平台通用,并把 6.7 补齐的那几块全部落地:
warm_level 积分 / 账号画像 / 停留时长 / 养号自身限流 / 冷启动 vs 复苏。
"""
from __future__ import annotations

import json
import random
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.adapters.base import WarmAction, get_adapter
from app.db.models import Account, AccountEvent, WarmLog
from app.services.bionic import (account_switch_gap, dwell_time,
                                 in_quiet_hours, page_read_time, warm_gap)
from app.infra.browser import WallBlocked
from app.infra.circuit import get_circuit
from config.settings import Settings, get_settings
from vendor._compat import get_logger

logger = get_logger(__name__)

#: ★ 积分表(见 6.7.1)。发帖成功是大分,被删是重罚
#: ★ 日上限 2026-11-10 上调(「提高养号频率」工单)。依据是实测:
#:   知乎号当天 08:10 就把 browse(10) 打满,之后再没涨过一分 —— 上限
#:   不是"安全阀",而是**发育速度的硬顶**,压在上午打完等于下午全空转。
#:   browse 10→20 与"重度用户一天读二十篇"同量级;真发请求的 page
#:   5→10;贴吧专属的 comments/profile 8→12。分数值本身不动 ——
#:   单价改了会让历史分不可比,只放额度。
SCORES = {
    "sign": (+2, 1), "browse": (+0.5, 20), "page": (+0.2, 10),
    "like": (+1, 8), "follow": (+1, 5), "comment": (+3, 3),
    # collect(2026-11-27 微博真号抓包接线):私域写操作,不产生公开内容,
    # 风险与点赞同级 —— 单价/上限照 like 一档,日上限 5 比点赞保守。
    "collect": (+1, 5),
    # comments/profile(2026-10-17 白天工单,贴吧专属):比 browse 轻一档
    # 的阅读型动作,日上限 8 —— 新增动作必须连 SCORES/停留一起接,
    # 否则 gained+=0、无日上限,就是"半假接线"(第 10 轮 page 教训)
    "comments": (+0.3, 12), "profile": (+0.3, 12),
}
PENALTY = {"post_deleted": -10, "risk": -20}

#: 行为概率(抄 TiebaMecha 实测值)
#: ★ search / page / comments / profile / pre_browse 五个键都有读取点
#:   (前四个是 pick_actions 里的概率门,pre_browse 是 2026-10-18 接的
#:   "签到前插一个 browse");**emoji 不在这里** —— 边界表情注入在改写层
#:   (`obfuscator.add_edge_emoji`,由 `obfuscate_density` 配置驱动),
#:   以前在这里放一份 0.50 是跨层重复定义,已删(单一实现,别处不再留副本)。
PROB = {"search": 0.15, "page": 0.30, "pre_browse": 0.20,
        "comments": 0.40, "profile": 0.25,
        # ★ 评论(2026-11-27,贴吧灰度):+3 分的最贵动作,但不能每轮都排 ——
        #   抽中后 35% 真评,其余退化成 browse。与 page/comments 同一范式。
        "comment": 0.35,
        # ★ 收藏(2026-11-27 微博):抽中后 25% 真收藏,其余退化成 browse。
        "collect": 0.25}

#: 高危行为解锁门槛(warm_level)
GATE = {"comment": 60, "like": 40, "follow": 40, "collect": 40}

#: ★ 换词搜索(2026-10-18 待办⑤):真人不会每次都敲同一个词 —— 同一账号
#:   长期只搜一个词,和"每次发帖间隔都一样"是同等级的机器特征。
#:   限定词后缀全部带"网盘/资源"类:适配器以"搜到内容"判成功,而裸词
#:   命中率实测 0% 的采集纪律(harvester docstring)在这里照用。
_SEARCH_SUFFIXES = ("网盘", "网盘资源", "资源分享", "合集", "无偿分享")


def keyword_variants(domain: str) -> list[str]:
    """从画像领域生成搜索词变体(纯函数,顺序确定,可单测)。

    ★ 赛道化(2026-11-06):标准赛道(tracks 注册表内的)直接用赛道
      关键词池 —— 池里的词是"影视资源 网盘"这类**成品搜索词**,比
      "领域+限定词"的机械拼接更多样也更像真人搜法;词之间再洗牌,
      避免每轮都从同一个词开始。非标准领域(注册表外的旧标签)退回
      旧的拼接逻辑。空领域 → 空列表(调用方退回默认词)。
    """
    d = (domain or "").strip()
    if not d:
        return []
    from app.services.tracks import registry

    reg = registry()                    # ★ 内置 ∪ 自定义(自定义靠 load_tracks 预热)
    if d in reg:
        out = [d] + list(reg[d].keywords)
        # 轻洗牌:确定性种子按领域,同领域内顺序跨轮可复现但起始词分散
        import random as _r
        rng = _r.Random(d)
        rng.shuffle(out)
        return out
    out = [d]
    for suf in _SEARCH_SUFFIXES:
        v = f"{d} {suf}"
        if v not in out:
            out.append(v)
    return out


def daily_count(db: Session, acc: Account) -> int:
    since = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    return int(db.scalar(select(func.count()).select_from(WarmLog).where(
        WarmLog.account_id == acc.id, WarmLog.ts >= since)) or 0)


def _allowed(acc: Account, kind: str) -> bool:
    """按 warm_level 解锁。★ 新号(w<20)高危行为概率为 0。"""
    if kind in GATE and int(acc.warm_level) < GATE[kind]:
        return False
    if int(acc.warm_level) < 20 and kind in ("like", "follow", "comment", "collect"):
        return False
    return True


def carry_score(pending: float, gained: float) -> tuple[int, float]:
    """把本轮得分与上次的小数余量合并 → (可记账的整数分, 新的余量)。

    ★ 为什么需要这个(2026-11-10 实测):`warm_level` 是整数列,而 browse
      只值 0.5 分。老代码是 `int(round(gained))`:
        · 一轮成功 1 次浏览 → 0.5 → round 成 **0**,白干;
        · 一轮成功 3 次浏览 → 1.5 → round 成 **2**,多给 0.5(方向随机但同样是错);
      而每轮的 gained 恰恰大多数是 0.5/1.5 这种"半个分",于是
      **丢掉的分数和涨到的分数是一个量级** —— 这是"每天只涨 4-8 分"
      里被忽略的一半原因(另一半是日额度上午打满)。

    余量必须跨轮持久化(存 `Account.warm_pending`),否则每轮都从 0 起算,
    等于没修。四舍五入到 3 位小数:浮点连加会攒出 0.30000000000000004
    这种尾巴,攒久了会凭空多出/少掉一分。
    """
    total = round(float(pending or 0.0) + float(gained or 0.0), 3)
    whole = int(total)
    return whole, round(total - whole, 3)


def _under_cap(db: Session, acc: Account, kind: str) -> bool:
    _, cap = SCORES.get(kind, (0, 99))
    since = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    n = int(db.scalar(select(func.count()).select_from(WarmLog).where(
        WarmLog.account_id == acc.id, WarmLog.action == kind,
        WarmLog.ts >= since)) or 0)
    return n < cap


def _tid_of(url: str) -> str:
    """从源帖 url 抽帖子 ID。贴吧 `/p/123456` → `123456`。"""
    seg = (url or "").rstrip("/").split("/")[-1].split("?")[0]
    return seg if seg.isdigit() else ""


def pick_collect_mids(db: Session, platform: str, n: int = 8) -> list[str]:
    """收藏素材:采集库里的帖子标识(微博是 mblogid,如 `RtjrYyX6n`)。

    ★ 和 `pick_thread_ids` 的区别:后者只收**纯数字** tid(贴吧/知乎协议路
    要的),微博 origin_url 末段是字母数字混排的 mblogid,被它全滤掉了 ——
    这正是收藏/转发此前没素材的根因。收藏适配器会在内部用 `statuses/show`
    把 mblogid 换成数字 mid(见 `WeiboAdapter._resolve_mid`),这里给出原始
    mblogid 即可。去掉已收藏过的(同一条不重复收藏,与评论/关注同一纪律)。
    """
    from app.db.models import SourcePost

    rows = _recent_posts(db, platform)
    raw = [seg for r in rows
           for seg in [(r.origin_url or "").rstrip("/").split("/")[-1].split("?")[0]]
           if seg and (seg.isdigit() or (seg[:1].isalpha() and seg.isalnum()))]
    if not raw:
        return []
    random.shuffle(raw)
    return raw[:n]


def pick_thread_ids(db: Session, platform: str, n: int = 8,
                    path: str = "") -> list[str]:
    """★ 逛什么 / 赞什么的**素材来源**:刚采集到的别人家帖子。

    用采集库而不是凭空造 tid,好处有两个:
    1. 养号行为天然落在我们的目标领域里(采集本来就是按领域词采的);
    2. 真帖子才有真实停留时长,凭空造的 ID 会 404,养号全变失败。

    ★ `path`(2026-10-22):非空时只收 `origin_url` 含这段路径的帖子。
      知乎 `page` 动作必须传 `"/answer/"` —— 它的翻页接口只认回答 id,
      专栏 id 打上去必 404(每轮白丢一个动作)。判据走 **URL 路径段**,
      因为两种 id 都是 19 位数字,长度没有判别力(第 ㊱ 条)。
      形态要求由适配器的 `PAGE_TARGET_PATH` 给,这里不认平台的 URL 长相。
    """
    rows = _recent_posts(db, platform)
    ids = [t for r in rows if not path or path in (r.origin_url or "")
           for t in [_tid_of(r.origin_url)] if t]
    if not ids:
        return []
    random.shuffle(ids)
    return ids[:n]


def _pick_follow_material(db: Session, platform: str, account_id: int,
                          field: str, n: int) -> list[str]:
    """关注素材的公共实现:`source_posts.<field>` 里近期出现过的、没关注过的值。

    `field` 只允许 `author_uid`(关注**人**)或 `forum_name`(关注**吧**),
    两者都是采集时**已经落库**的列 —— 采集率实测 100%(author_uid:
    zhihu 457/457 / weibo 205/205;forum_name: tieba 4186/4186),
    以前以为"没有来源"只是没看这两列。
    """
    from app.db.models import SourcePost

    column = {"author_uid": SourcePost.author_uid,
              "forum_name": SourcePost.forum_name}[field]

    rows = db.scalars(select(SourcePost).where(
        SourcePost.platform == platform).order_by(
        SourcePost.id.desc()).limit(max(50, n * 10))).all()

    done = {str(x) for x in db.scalars(select(WarmLog.target).where(
        WarmLog.account_id == account_id,
        WarmLog.action == "follow",
        WarmLog.ok.is_(True))).all() if x}

    out: list[str] = []
    for r in rows:
        val = str(getattr(r, field, "") or "").strip()
        if not val or val in done or val in out:
            continue
        out.append(val)

    if not out:
        return []
    random.shuffle(out)
    return out[:n]


def pick_follow_uids(db: Session, platform: str, account_id: int,
                     n: int = 6) -> list[str]:
    """关注动作的素材:**采集库里那些真实作者的 uid**。

    ## 为什么现在才敢排 follow

    2026-10-22 摘掉知乎/微博的 follow,理由是"没有 uid 来源,关注一个 mid
    等于关注错对象"。那个判断在当时是错的 —— **数据其实早就在**:
    `source_posts.author_uid` 的采集率是 100%,只是 warmer 一直没读这一列。

    形状也对:
      - 微博 `author_uid` 是数字(`5997404933`)→ `friendships/create` 的 `friend_uid`
      - 知乎 `author_uid` 是 url_token(`mark-7-75-63`)→ 接口只认数字 id,**暂不接**
      - 贴吧 `author_uid` 是数字 uid → `follow_user`;但贴吧养号关注的是**吧**,
        见 `pick_follow_forums`

    ## 两条纪律

    1. **同账号不重复关注同一个人**:已成功的 follow 记在 `WarmLog.target`
       (`warm_account` 写的是 `a.url or a.target or a.forum or a.payload`),
       这里按它去重 —— 反复关注/取关同一个人是最典型的刷量形态。
    2. **只从近期采集里挑**:关注的是"我们确实在读的人",语义上成立;
       凭空造 uid 就是关注陌生账号(11-18 假 uid 命中真实用户那次教训)。
    """
    return _pick_follow_material(db, platform, account_id, "author_uid", n)


def pick_follow_forums(db: Session, platform: str, account_id: int,
                       n: int = 6) -> list[str]:
    """贴吧关注动作的素材:**我们真正在发帖的吧**(`targets` 表,按画像领域收窄)。

    ## 为什么不用 `target_pool`

    `account_profiles.target_pool` 本来是关注吧的来源,但线上两个号都是
    `'[]'`(空)—— 于是贴吧的 follow **从来没真正执行过**:`pick_actions`
    里"没素材就换 search"那道门每轮都把它换掉。空池子 + 门 = 静默失效,
    日志里连一条失败都看不到(这种"看起来没排到"最难查)。

    ## 为什么也不直接用 `source_posts.forum_name`

    那一列虽然有值(4186/4186),但**采集范围比发帖范围宽**:实测会混进
    「大地影院」「都来追剧」这类影视杂吧 —— 一个考研资料号去关注大地影院,
    比不关注更可疑。`targets` 是**已经在发帖的吧**,语义最硬:
    "我在这发帖,所以我关注它"。

    `forum_name` 只作兜底(全新库、`targets` 还没建时),且仍然过画像领域闸。
    """
    from app.db.models import Target

    acc = db.get(Account, account_id)
    domain = ((acc.profile.domain if acc and acc.profile else "") or "").strip()

    rows = db.scalars(select(Target).where(
        Target.platform == platform,
        Target.kind == "forum",
        Target.banned.is_(False))).all()

    names = [str(getattr(t, "key", "") or "").strip() for t in rows
             if not domain or (getattr(t, "domain", "") or "") == domain]
    if not names:
        # 兜底:采集过的吧(仍按领域收窄,别把影视杂吧塞进考研号)
        names = _pick_follow_material(db, platform, account_id, "forum_name",
                                      max(n * 4, 20))
        if domain:
            hints = [w for w in (domain, "考研", "资源", "资料") if w]
            names = [x for x in names if any(h in x for h in hints)]

    done = {str(x) for x in db.scalars(select(WarmLog.target).where(
        WarmLog.account_id == account_id,
        WarmLog.action == "follow",
        WarmLog.ok.is_(True))).all() if x}

    names = [x for x in dict.fromkeys(names) if x and x not in done]
    if not names:
        return []
    random.shuffle(names)
    return names[:n]


def pick_thread_urls(db: Session, platform: str, n: int = 8) -> list[str]:
    """★ 与 `pick_thread_ids` **同一批素材**,但给**完整 URL**。

    为什么需要两份(2026-10-18 真号养号):`browse` 要打开页面,就必须知道
    "这是回答还是专栏" —— 而两者的 id **都是 19 位数字**,裸 id 拼不出地址
    (拼错=404)。`get_posts` 那类协议接口只吃 tid,所以两个字段各管一段,
    谁也别替谁。`WarmAction.url` 就是给浏览用的。

    ⚠️ 必须与 `pick_thread_ids` 走**同一个查询**(共用 `_recent_posts`):
    以前两份逻辑各自 `select` 一遍的话,顺序/截断任一处不同就会让
    "id 指向 A 帖、url 指向 B 帖"。
    """
    rows = _recent_posts(db, platform, n=max(50, n * 3))
    # ★ 只有 URL 这条路过形状闸(2026-10-20):`get_posts` 那类协议接口只吃
    #   裸 tid,不吃 URL —— 在共同池里过滤会连 id 一起剔掉,等于替协议路
    #   决定了"哪些帖子不能赞/不能看"(不归这里管)。两个字段各管一段。
    urls = [str(r.origin_url or "").strip() for r in rows
            if str(r.origin_url or "").startswith("http")
            and url_shape_ok(platform, str(r.origin_url or ""))]
    if not urls:
        return []
    random.shuffle(urls)
    return urls[:n]


#: ★ 知乎 URL **形状闸**(2026-10-21 实测修正,之前那版是错的):
#:   只卡"路径段存在且末段是纯数字",**绝不卡 id 长度**。
#:
#:   ⚠️ 2026-10-20 我按"长度"定过一版规格:回答 5~15 位、专栏 18~20 位,
#:   依据是"19 位数字是专栏 id 拼进了 /answer/ 短链"。**这个依据是错的** ——
#:   10-21 拿真号逐条打 `api/v4/answers/{id}` 实测:19 位的 `/answer/` 全部
#:   返回 **200 + 有正文**(`/answer/2086212542125314845` 等),它们是知乎新版
#:   **雪花 id 的合法回答**;专栏侧 `/p/` 的 id 也有 8/9/11/19 位。
#:   长度规格把 **32 条合法回答**毙掉了,可用素材从 91 条砍到 31 条,
#:   而其中能走 App 快路线的回答类只剩 4 条 —— 白扔了 39 条。
#:
#:   真正权威的判据是 **URL 路径段**(`/answer/` vs `/p/`):`_web_url` 已经
#:   按 vendor 给的 type 正确映射过了。这里只防"路径都认不出来"的
#:   (people 主页、pin 动态这类没有内容本体的),那种打不开也没法读。
_URL_SHAPE: dict[str, dict[str, tuple[int, int]]] = {
    "zhihu": {"answer": (1, 25), "p": (1, 25)},
}


def url_shape_ok(platform: str, url: str) -> bool:
    """这条采集来的 URL **形状**能不能用(纯函数,可单测)。

    ★ 判据只有一条:**路径段必须是 `/answer/{纯数字}` 或 `/p/{纯数字}`**。
    `people/<token>` 主页、`pin/<id>` 动态这类**没有内容本体**的 URL 在这里
    被挡掉(点开是个主页,browse 读不到东西,等于一个必失败的动作)。

    ⚠️ **不卡 id 长度**(2026-10-21 实测):知乎回答 id 有 10 位老号和 19 位
    新版雪花 id 两种,专栏 id 也有 8/9/11/19 位 —— 长度根本不是形状判据。
    上一版按长度卡,把 32 条合法回答毙了(见 `_URL_SHAPE` 上的说明)。

    非知乎平台恒 True(别的平台的形状还没量过,不猜)。
    """
    import re

    rules = _URL_SHAPE.get(platform)
    if not rules:
        return True
    m = re.search(r"/(answer|p)/(\d+)", url or "")
    if not m:
        return False
    lo, hi = rules.get(m.group(1), (1, 10 ** 6))
    return lo <= len(m.group(2)) <= hi


def _recent_posts(db: Session, platform: str, n: int = 50):
    """最近采集到的 `n` 条源帖 —— `pick_thread_ids` / `pick_thread_urls`
    的**共同**素材池(见后者的 docstring:两份必须同源)。

    ★ 这里**不过滤**(2026-10-20 改回):共同池过滤会把脏 id 一起从
    `pick_thread_ids` 里剔掉,而那条路是给协议接口喂 tid 的 —— 该不该用
    某条帖子不是这里说了算。URL 的形状闸放在 `pick_thread_urls` 里,
    离"拼出地址"最近(第 ③ 条:保护要放离破坏点最近处)。
    """
    from app.db.models import SourcePost

    rows = db.scalars(select(SourcePost).where(
        SourcePost.platform == platform).order_by(
        SourcePost.id.desc()).limit(n * 3)).all()
    return rows[:n]


def pick_actions(db: Session, acc: Account, st: Settings) -> list[WarmAction]:
    """一轮养号的动作序列。★ 顺序随机,不固定 browse→like→follow。"""
    p = acc.profile
    pool: list[str] = []
    try:
        forums = json.loads(p.target_pool) if p and p.target_pool else []
    except (ValueError, TypeError):
        forums = []

    # ★ 三种参数各取各的池子,别再共用一个 `target`
    tids = pick_thread_ids(db, acc.platform)
    # ★ 关注的素材(2026-11-18):贴吧关注**吧**,微博关注**作者**。
    #   两者都是采集时就落库的列,以前被误判成"没有来源"而整条线摘掉。
    #
    #   ⚠️ 贴吧的 `target_pool` 线上是 `'[]'`(空)—— 也就是说贴吧 follow
    #      **从来没执行过**,每轮都被"没素材换 search"那道门静默换掉。
    #      这里回退到 `source_posts.forum_name`(4186/4186 全有值)。
    follow_forums = (list(forums) or pick_follow_forums(db, acc.platform, acc.id)
                     ) if acc.platform == "tieba" else []
    #   ★ **知乎 2026-11-19 接入**。以前不接,理由写的是"author_uid 是
    #      url_token(`mark-7-75-63`),而关注接口只认数字 id"——两条都错了:
    #      url_token 直接进路径就通(实测 `POST members/mark-7-75-63/followers`
    #      → 200,粉丝数 26→25),而"只认数字"的结论来自把 `follower_count`
    #      当成 0/1 状态位。真因是适配器里那道 `uid.isdigit()` 闸把 token 全
    #      挡掉了,表现为"排了不执行"、日志里一条失败都没有。
    #      ⇒ 知乎与微博同样是**关注人**,共用 `pick_follow_uids`。
    follow_uids = (pick_follow_uids(db, acc.platform, acc.id)
                   if acc.platform in ("weibo", "zhihu") else [])
    #: 关注这个动作**有没有可用素材** —— 两种形态合起来判一次,
    #: 后面三道门(进池/降级/收尾)都用同一个值,别各判各的。
    follow_ready = bool(follow_forums or follow_uids)
    #: ★ 评论素材(2026-11-27):同一条帖子不重复评(哪怕是不同轮),否则
    #:   "这个号老在一条帖子底下说话"比频次本身更像机器。已评过的 tid
    #:   从池里剔掉,和 follow 的已关注去重同一条纪律。
    #:   ★ 2026-11-28 灰度实测修正:**只算成功的**(WarmLog.ok==1)。失败
    #:     的评论根本没发出去,记进去重集合等于永久废掉这条素材 —— 一次
    #:     网络抖动/验证墙就把帖子拉黑,且"这号从没评过它"却再也不会评。
    comment_done = {str(x) for x in db.scalars(select(WarmLog.target).where(
        WarmLog.account_id == acc.id, WarmLog.action == "comment",
        WarmLog.ok.is_(True))).all() if x}
    comment_tids = [t for t in tids if t not in comment_done]
    # ★ 收藏素材(2026-11-27):mblogid 池(数字 mid 在适配器内换),同一条
    #   帖子不重复收藏 —— 与评论/关注同一去重纪律。WarmLog.action="collect"。
    #   同上:失败的不算"已收藏",否则抖动一次这条素材就永久不可用。
    collect_done = {str(x) for x in db.scalars(select(WarmLog.target).where(
        WarmLog.account_id == acc.id, WarmLog.action == "collect",
        WarmLog.ok.is_(True))).all() if x}
    collect_mids = [m for m in pick_collect_mids(db, acc.platform)
                    if m not in collect_done]
    keyword = (p.domain if p else "") or "资料"
    # ★ 换词搜索(2026-10-18):search 动作的词从变体池里挑,不在这一行
    #   就还是"每轮都搜同一个词"——行为层最显眼的机器特征之一。
    variants = keyword_variants(keyword) or [keyword]

    # ★ 动作池按**平台实际支持**过滤(`warm_catalog` 的唯一读取点,第 7 轮夜审接上):
    #   以前 4 份 catalog(基类 + 三适配器)零调用,动作池是全局硬编码的 ——
    #   贴吧 catalog 广告"回帖"但适配器没有 comment 分支;知乎广告"搜索"
    #   同样没实现。排出来就是 100% 失败的动作:只产失败日志、零养号效果,
    #   还把养号失败率搅浑(真风控被埋在噪声里)。
    adapter = get_adapter(acc.platform)
    supported = adapter.warm_catalog()
    # ★ browse 素材需求**适配器自声明**(2026-11-02,修"微博 warm_level 永远 0"):
    #   通用闸原来写死 browse 要 tid+url 两份,但微博 browse 刷首页 feed、
    #   两样都不吃(见 WeiboAdapter.BROWSE_NEEDS),被通用闸误杀后微博只剩
    #   search —— 0 分动作,账号永远不发育。适配器不声明就维持老规矩。
    _browse_needs = getattr(adapter, "BROWSE_NEEDS", ("tid", "url"))

    def _browse_ready() -> bool:
        if "tid" in _browse_needs and not tids:
            return False
        if "url" in _browse_needs and not urls:
            return False
        return True
    # ★ `page` 的素材池按平台要求收窄(2026-10-22):知乎翻页只认回答 id,
    #   用通用池会把专栏 id 喂过去 ⇒ 404 ⇒ 每轮白丢一个动作。
    #   没有符合形态的素材时 `page_tids` 为空,下面就不排 page(不排必失败的动作)。
    #   ★ `like` 共用这个池(2026-10-22 夜审第 5 轮):知乎投票端点也是
    #   `api/v4/answers/{id}/voters`,同样只认回答 id —— 同一个病同一个药。
    #   没有 PAGE_TARGET_PATH 的平台(贴吧/微博)page_tids 就是 tids,
    #   like 走哪个池都一样,不受影响。
    page_path = getattr(adapter, "PAGE_TARGET_PATH", None) or ""
    page_tids = (pick_thread_ids(db, acc.platform, path=page_path)
                 if page_path else tids)
    # ★ "page"(翻页)三平台均已接通:贴吧 `get_posts(pn=2/3)`(第 10 轮夜审)、
    #   知乎/微博翻评论第 2-3 页(2026-10-17 白天工单)。三处都是"适配器分支 →
    #   catalog 条目 → 这个池 + 下面的概率门"四步齐,缺一不可 —— 少任何一步
    #   就会变成排出来必失败的死动作(第 7 轮的教训)。
    #   积分(SCORES)与停留(page_read_time 递减)一直就在。
    # ★ "comments"/"profile"(2026-10-17 白天工单)**贴吧专属**:适配器分支
    #   只在贴吧,知乎/微博的 catalog 不列这两个键(评论区=page 本身、主页缺
    #   uid),下面的 catalog 过滤自动把它们挡掉,不用为它们写平台分支。
    # ★ "search" 排 **2 份**(2026-10-18 夜修):一轮只排 1 个 search 时,
    #   下面 `used_search` 的轮内去重**永远不触发**(`fresh` 恒等于整个池),
    #   那段保护是死代码 —— 冒烟里"轮内不重复"的断言也因此恒为 0(假绿)。
    #   真人养号一轮里搜两次是很常见的(换个说法再搜一次),排 2 份既让
    #   去重逻辑真正生效,行为上也更自然。
    kinds = [k for k in (["browse"] * 4 + ["sign"] * 2 + ["page"] * 2
                         + ["comments"] * 2 + ["profile"] * 1
                         + ["like", "follow", "comment", "collect",
                            "search", "search"])
             if k in supported]

    # ★ 浏览要的是**完整 URL**(回答/专栏形状不同,裸 id 拼不出来)——
    #   提前到这里算:下面每道素材闸都要用它,而 out-loop 的
    #   `random.choice(urls)` 是这条数据的最终消费者。
    urls = pick_thread_urls(db, acc.platform)

    n = random.randint(st.warm_actions_min, st.warm_actions_max)
    for _ in range(n):
        k = random.choice(kinds) if kinds else "browse"
        if not _allowed(acc, k) or not _under_cap(db, acc, k):
            k = "browse"
        # 没有素材的动作**不排**,而不是排出一个必失败的动作
        # ★ browse 的素材是**两份**(2026-10-22 夜审第 2 轮):贴吧路吃 tid
        #   (`get_posts(int(target))`,还显式拒绝非数字 target),知乎路吃完整
        #   URL(浏览器读页,缺 url 宁可显式失败也不猜形状)。微博两样都不吃
        #   (刷首页 feed),由适配器 `BROWSE_NEEDS=()` 自声明(2026-11-02) ——
        #   以前通用闸强行要两份,微博 browse 被误杀降级成 search,而 search
        #   零分,微博账号永远不发育。
        if (k == "browse" and not _browse_ready()) or (
                k in ("like", "comment", "page", "comments", "profile")
                and not tids):
            k = "search"
        if k == "comment" and not comment_tids:
            k = "search"       # 贴子都评过了,别在同一条底下重复刷
        if k == "collect" and not collect_mids:
            k = "search"       # 收藏素材(去重后)耗尽 → 换 search
        if k == "follow" and not follow_ready:
            k = "search"
        # ★ 翻页没有**合形态**的素材 → 退化成 browse,而不是排一个必 404 的动作
        #   ★ like 同理(2026-10-22 夜审第 5 轮):它的端点也是
        #     `api/v4/answers/{id}/...`(投票),只认回答 id —— 和 page 同一个
        #     池(page_tids)。回答/专栏 id 都是 19 位数字分不出类型
        #     (第 ㊱ 条),用通用池就是把专栏 id 喂进 answers API = 每轮
        #     白丢一个动作(知乎采集 14 条里 12 条是专栏,命中率 ~86% 失败)。
        if k in ("page", "like") and not page_tids:
            k = "browse"
        if k == "search" and random.random() >= PROB["search"]:
            k = "browse"
        # 翻页同 search 的概率门:抽中 page 时 30% 真翻,否则退化成 browse
        if k == "page" and random.random() >= PROB["page"]:
            k = "browse"
        # comments/profile 同范式的概率门(贴吧专属,抽不中退化成 browse)
        if k == "comments" and random.random() >= PROB["comments"]:
            k = "browse"
        if k == "profile" and random.random() >= PROB["profile"]:
            k = "browse"
        if k == "comment" and random.random() >= PROB["comment"]:
            k = "browse"
        if k == "collect" and random.random() >= PROB["collect"]:
            k = "browse"
        # 和入口同一把尺:browse 走 _browse_ready,其余查 tids
        if (k == "browse" and not _browse_ready()) or (
                k in ("like", "comment", "page", "comments", "profile")
                and not tids):
            continue                        # 连搜索都不想搜就跳过这一轮动作
        # ★ catalog 之外的动作一律不排:上面的兜底链也可能把动作换成
        #   平台不支持的(如知乎没有 search,没 tid 时兜底会换成 search)
        if k not in supported:
            continue
        pool.append(k)

    if not pool:
        # ★ 兜底池同样查值 + 查支持(与上面降级同一条纪律):browse/sign 自己
        #   撞了日上限时,兜底排出去就是破限;search 日上限 99(外面还有
        #   warm_daily_cap=30 的总闸),放最后一个候选。三个全撞上限 ⇒ 空
        #   列表,warm_account 空转一圈即返回 —— "今天没什么可干"比破限诚实。
        #   ⚠️ 不再保留"无论如何排一个 sign"的最后一挡:sign 不在 catalog
        #   时排它 = 100% 失败动作(第 7 轮构型),空列表好过假动作。
        #   ⚠️ browse 还要查 tids+urls(第 2 轮):两份素材(贴吧 tid /
        #   知乎 url)缺任何一份,排出去就是适配器拒掉或 IndexError。
        pool = [k for k in ("sign", "browse", "search")
                if k in supported and _under_cap(db, acc, k)
                and (k != "browse" or _browse_ready())]

    random.shuffle(pool)
    # ★ 签到前浏览伪装(2026-10-18 接线,待办⑤尾巴):真人常"逛一圈再签到",
    #   号一上来就裸签是机器特征。20% 概率(PROB["pre_browse"])在**第一个
    #   sign 前**插一个 browse。四步基建里三步本来就在(catalog 有 browse、
    #   SCORES/停留 browse 档、适配器分支),缺的就是这个插入点 + 概率门。
    #   ⚠️ 插在 shuffle **之后**:语义是"紧接着签到时之前逛一下",打乱了就
    #   不一定是邻接;browse 要 tid **和**完整 URL(没素材不插)且受日上限管
    #   (和池内动作同一把尺,不搞插队特权)。
    if "sign" in pool and _browse_ready() and _under_cap(db, acc, "browse"):
        if random.random() < PROB["pre_browse"]:
            pool.insert(pool.index("sign"), "browse")

    # ★ 收尾闸(2026-10-18 夜,真号+空库实测才撞上):上面循环里有
    #   "没素材就换成 search"的检查,但**后面还有两道会把动作改回去的门**
    #   ——`PROB["search"]` 不中签 → 改回 browse;`_allowed`/`_under_cap`
    #   不过 → 也改回 browse。于是空库时照样排出一个需要 tid 的 browse,
    #   走到 `random.choice(tids)` 直接 IndexError 崩(降级路径绕过检查,
    #   正是"降级要查值"那条纪律)。**最后统一再闸一次**,一处覆盖所有路径。
    #   ⚠️ 2026-10-22 夜审第 2 轮:browse **留在**这个表里(贴吧路吃 tid),
    #   但另有一道 `not urls` 闸管它(知乎路吃完整 url)—— 两份素材各一道
    #   尺,和循环里同一把尺。
    _NEED_TID = ("like", "comment", "page", "comments", "profile")
    # ★ 同上,收尾再闸一次:循环里还有"概率门/日上限"会把动作改回 page,
    #   降级路径绕过前面那道检查(第 ④ 条:降级要查值)。
    #   ★ browse 从 _NEED_TID 挪出(2026-11-02):它吃不吃 tid 由适配器的
    #     BROWSE_NEEDS 决定,不再一刀切 —— 微博(不需要素材)在这里被换成
    #     search 正是"warm_level 永远 0"的最后一环。
    if not page_tids:
        pool = ["browse" if k in ("page", "like") else k for k in pool]
    if not tids:
        pool = ["search" if (k in _NEED_TID
                             or (k == "browse"
                                 and "tid" in _browse_needs)) else k
                for k in pool]
    if not comment_tids:
        pool = ["search" if k == "comment" else k for k in pool]
    if not collect_mids:
        pool = ["search" if k == "collect" else k for k in pool]
    if not urls:
        pool = ["search" if k == "browse" else k for k in pool]
    if not follow_ready:
        pool = ["search" if k == "follow" else k for k in pool]

    # ★ 收尾总闸(2026-10-22 夜审第 1/2 轮):**所有降级路径的汇聚点**。
    #   browse 是"撞上限/概率门不中/没素材"三道降级的共同落点,而每道门
    #   都只查自己那个条件,没有一个复查 browse 的日上限 —— 2026-10-18
    #   真号实测当天 browse 跑了 11 次(上限 10);`warm_account` 计分又只看
    #   SCORES 不看上限,第 11 次照样 +0.5 分 ⇒ 发育度按假速度涨,风控口径
    #   被降级路径绕过(第 ④ 条:降级路径要查值)。
    #   在池子定型前统一查一次,一处覆盖循环内降级、四道概率门、翻页退化和
    #   兜底池全部路径 —— 别在各道门里各补一遍(补一处漏三处,同根因半修)。
    #   第 2 轮补第二把尺:换出来的动作必须在 catalog 里 —— search 没接入的
    #   平台(现在没有,但第 7 轮的教训是"排出来必失败的动作")换不成就作废,
    #   不 fall through 成 100% 失败动作。
    pool = [k for k in pool if k in supported and _under_cap(db, acc, k)]

    out: list[WarmAction] = []
    used_search: set[str] = set()
    #: ★ 轮内已浏览过的 URL(`browse` 去重,2026-11-10 实测)。
    #:   20:01 那轮 `random.choice(urls)` 独立抽了 4 次,池子里 8 条,
    #:   结果**同一篇专栏在 3 分钟内被打开两遍**(20:02:20 / 20:02:47)。
    #:   "轮内重复"比"每轮都一样"更假:真人回头再读一篇是可能的,
    #:   但不会在几分钟内把同一页翻两遍。纪律与 search 相同 ——
    #:   池子耗尽才允许重复(宁重复也别少一个动作)。
    used_url: set[str] = set()
    #: ★ 轮内不重复评同一帖(与 browse/search 同一纪律);跨轮去重由
    #:   `comment_tids` 查 WarmLog 负责。
    used_comment_tid: set[str] = set()
    #: ★ 轮内不重复收藏同一帖(与 comment 同一纪律)。
    used_collect_mid: set[str] = set()
    for k in pool:
        payload = ""
        if k == "search":
            # ★ 优先没在本轮用过的变体:同一轮里连搜同一个词,比"每轮同一个词"
            #   更假(真人连搜两次会换个说法);池子耗尽才允许重复。
            fresh = [v for v in variants if v not in used_search]
            payload = random.choice(fresh or variants)
            used_search.add(payload)
        url = ""
        if k == "browse" and urls:
            fresh_urls = [u for u in urls if u not in used_url]
            url = random.choice(fresh_urls or urls)
            used_url.add(url)
        # ★ `page`/`like` 单独取合形态的池(见 `page_tids`):知乎这两个
        #   动作的端点都只认回答 id(2026-10-22 第 5 轮把 like 并进来)。
        #   其余用通用 tid 池。★ `random.choice([])` 会 IndexError,
        #   browse(适配器声明不吃 tid 时 tids 可能为空)要带 `tids and`
        #   守卫(2026-11-02)。
        # ★ `follow` 的目标按平台分两种形态(2026-11-18 / 11-19):
        #   微博·知乎 = 作者的 uid(`follow_uids`;知乎是 url_token,
        #   接口照样认),贴吧 = 吧名(走 `forum` 字段,`target` 留空)。
        #   这正是 10-22 摘掉 follow 的第 ① 条原因:以前把资源塞进
        #   `forum` 而适配器读 `target`,打出去的是 `api/v4//followers`。
        if k == "comment":
            fresh_tids = [t for t in comment_tids if t not in used_comment_tid]
            if not fresh_tids:
                continue
            target = random.choice(fresh_tids)
            used_comment_tid.add(target)
            # ★ 文案在排程那一刻生成并落在 `WarmAction.payload`,和
            #   search 的关键词同一条路:适配器只读参数、不现写文案。
            #   没有合规文案就**不排**这个动作(不排必失败的动作)。
            from app.services.warm_comment import make_comment

            payload = make_comment(db, acc, target, st)
            if not payload:
                continue
        elif k == "collect":
            fresh_mids = [m for m in collect_mids if m not in used_collect_mid]
            if not fresh_mids:
                continue
            target = random.choice(fresh_mids)
            used_collect_mid.add(target)
        else:
            target = (random.choice(follow_uids)
                      if (k == "follow"
                          and acc.platform in ("weibo", "zhihu") and follow_uids)
                      else random.choice(page_tids) if k in ("page", "like")
                      else random.choice(tids) if (k in (
                          "browse", "comments", "profile") and tids)
                      else "")
        out.append(WarmAction(
            kind=k,
            target=target,
            payload=payload,
            # 贴吧关注"吧";微博/知乎关注"人"(`forums` 对它们没有语义,
            # 硬塞进去就是关注错对象 —— 10-22 摘除的第 ② 条原因)。
            forum=(random.choice(follow_forums)
                   if (k == "follow" and acc.platform == "tieba" and follow_forums)
                   else ""),
            url=url,
        ))
    return out


def _sign_interval_ok(db: Session, acc: Account, st: Settings) -> tuple[bool, str]:
    """★ 签到间隔硬门槛(`sign_interval_min`)。

    贴吧签到一次会**连着签 20 个吧**——这是账号级高危动作,绝不是"顺手点一下"。
    同一轮养号里连签两次,或者跨轮签得太密,都是明显的机器特征。

    ⚠️ 语义说明:真正的"一天只签一次"由 `_under_cap("sign")` 管(日上限 1);
    这里是**时间维度**的第二道闸。默认 30s 只够拦"同轮连签",
    如果哪天要调成 6h(配合日上限 2),这里会自动跟上——参数不用白定义。
    """
    row = db.scalars(select(WarmLog).where(
        WarmLog.account_id == acc.id, WarmLog.action == "sign",
        WarmLog.ok.is_(True)).order_by(WarmLog.ts.desc()).limit(1)).first()
    if row is None:
        return True, ""
    delta = (datetime.now() - row.ts).total_seconds()
    if delta < st.sign_interval_min:
        return False, f"签到间隔不足({delta:.0f}s < {st.sign_interval_min}s)"
    return True, ""


def _flush_log(db: Session, account_id: int, action: str) -> None:
    """每个动作**立刻提交**养号日志,不许攒到轮末。

    ★ 2026-10-19 实测(root cause):原来 `db.add(WarmLog(...))` 之后要到
      本轮结束才 `db.commit()`,而中间每个动作都要开浏览器跑 18-40 秒。
      SQLite 写事务**从第一条 add 起就持写锁** —— 等于养号每轮把整库
      独占好几分钟。同期转存作业写心跳,直接撞 `database is locked`,
      被 APScheduler 记成"作业异常",而业务其实跑完了。
      症状隐蔽:只在"养号与别的作业时间重叠"时出现(每 4 小时的那几分钟),
      单跑冒烟永远测不到(单线程 + 无并发)。

    记账数据本来就不需要事务性(一条日志丢了不影响账号状态),
    所以**逐条提交**是正解:持锁从"分钟级"降到"毫秒级"。
    """
    import time

    for i in range(2):
        try:
            db.commit()
            return
        except Exception as exc:  # noqa: BLE001 - 日志丢一条不许带崩养号
            if "locked" in str(exc).lower() and i == 0:
                db.rollback()
                time.sleep(0.5)
                continue
            db.rollback()
            logger.warning("养号日志写入失败 #%s %s:%s", account_id, action, exc)
            return


def _read_rest_until(db: Session, acc: Account,
                     st: Settings | None = None) -> datetime | None:
    """读侧退避窗口内不许养号（2026-12-01）。

    养号动作（browse/search/page/follow/comments/profile/like/collect）
    **全是读请求**。采集侧 `scheduler._run_collect` 早有 `unhuman_until`
    闸，养号侧漏了 —— #5 实测 12-01 02:01 被标 unhuman 至 14:01，
    而 `next_warm_at=10:02`，窗口内照常上号 = 每刷一次页面都是一次
    负面互动，等于替限制续期（与"读侧受限零读请求"纪律正面冲突）。

    ★ 只挡**读侧**：unhuman 说的是"这个号的读被盯上"，不是"号废了"。
      不罚号、不告警、不改 state —— 写侧发帖照常（由 Gate 另判）。
    ★ 判据与采集侧同源（`AccountHub.unhuman_until`），不许另起一套关键词。
    """
    from app.services.account_hub import AccountHub

    return AccountHub(db, st).unhuman_until(acc.id)


def warm_account(db: Session, acc: Account, st: Settings | None = None) -> dict:
    """跑一个号的一轮养号。返回统计。"""
    st = st or get_settings()
    circuit = get_circuit(st, db)      # ★ 单例,不能用 Circuit(st)
    # ★ `unknown` **必须允许养号** —— 新登记的号就是 unknown,而养号正是
    #   把它养成 healthy 的唯一途径。以前这里写 `!= "healthy"`,
    #   结果是:unknown 永远不被养 → warm_level 永远 0 → 永远过不了
    #   发帖门禁的 40 分线 → **整个闭环从第一天就是断的**。
    #   反过来,guest/expired/need_verify/风控态不能养:那些要先人介入。
    if acc.state not in ("healthy", "unknown") or acc.in_cooldown:
        return {"account": acc.id, "skipped": f"账号状态={acc.state}"}
    # ★ 账号级随机间隔(2026-11-10):cron 每小时来看一眼,**不是**每小时
    #   都养这个号。真节奏由上一轮抽的 `next_warm_at` 决定 —— 固定周期
    #   才是最像机器的作息,随机间隔把"上号时间点"变成不可预测。
    if acc.next_warm_at is not None and datetime.now() < acc.next_warm_at:
        return {"account": acc.id, "skipped": "未到下次养号时间"}
    # ★ 读侧退避窗口内整轮跳过(2026-12-01):养号全是读请求,窗口内每打
    #   一次都是给限制续期。注意**不推进 next_warm_at** —— 这里只是跳过,
    #   窗口到期后下一轮立即可养;若照常抽一个 0.7~2.6h 的新间隔,
    #   等于把 14:01 的窗口白白拖到 16:00 以后。
    rest_until = _read_rest_until(db, acc, st)
    if rest_until is not None:
        logger.info("养号 #%s 读侧退避至 %s,整轮跳过(不罚号不告警)",
                    acc.id, rest_until.strftime("%m-%d %H:%M"))
        return {"account": acc.id,
                "skipped": f"读侧退避至 {rest_until:%m-%d %H:%M}"}
    if circuit.is_open("account", str(acc.id)):
        return {"account": acc.id, "skipped": "熔断中"}
    if daily_count(db, acc) >= st.warm_daily_cap:
        return {"account": acc.id, "skipped": "已达日上限"}

    p = acc.profile
    adapter = get_adapter(acc.platform)
    actions = pick_actions(db, acc, st)
    done = failed = 0
    gained = 0.0
    # ★ 本轮失败的**真实原因**(第 8 轮夜审):适配器现在把服务端原文
    #   抛出来(贴吧见 TiebaAdapter._unwrap),这里接住,全挂时原样带给
    #   hub.report —— 以前写死"养号全部动作失败",ERROR_MAP 一个关键词
    #   都匹配不上,号被限流也只判 unknown(5 分钟),rate_limited 的
    #   3 小时冷却形同虚设。
    errs: list[str] = []
    #: 本轮有没有动作是**被验证墙挡住**的（环境级，不是账号的病）。
    #: ★ 2026-11-24：验证墙/出口级拦截不能进 `hub.report(False)` —— 那条路
    #:   会把 err 交给 `from_error`，匹配不上任何关键词就判 `unknown`，
    #:   而 Gate 只认 `healthy` ⇒ **养号被墙挡一次就把发帖停摆**。
    #:   记下来，末尾只跳过状态机，不罚账号。
    env_blocked = False

    for a in actions:
        if daily_count(db, acc) >= st.warm_daily_cap:
            break
        # ★ 逐动作复查该类日额度(2026-11-10 实测缺口):`pick_actions`
        #   只在**排程那一刻**按计数判一次,而一轮里排了 4 个 browse
        #   (`["browse"] * 4`),4 个都过闸,执行时必然超 —— 实测 #6 当天
        #   browse 跑到 15 次、上限 10。保护要放**离破坏点最近处**:
        #   真发请求之前再判一次,超了就跳过(不记失败,这不是账号问题)。
        if not _under_cap(db, acc, a.kind):
            logger.info("账号#%s 跳过 %s:该类动作今日额度已满", acc.id, a.kind)
            continue
        if a.kind == "sign":
            # ★ 签到是高危动作,间隔不够就**跳过**,不记失败(不是号出问题)
            ok, why = _sign_interval_ok(db, acc, st)
            if not ok:
                logger.info("账号#%s 跳过签到:%s", acc.id, why)
                continue
        ok = False
        try:
            ok = adapter.warm(acc, a)
        except WallBlocked as exc:
            # ★ 验证墙是**环境级**：出口/会话被要求过人机验证，不代表这个号
            #   有问题（换个会话可能就是好的）。所以：不喂 `errs`、记账、只记日志。
            #   以前这里会落到下面的 `except Exception`，err 变成
            #   "browse:跳转验证墙…" → from_error 匹配不上 → unknown → 挡发布。
            env_blocked = True
            logger.info("养号 #%s %s 被验证墙挡(环境级，不计账号): %s",
                        acc.id, a.kind, str(exc)[:60])
        except NotImplementedError:
            # 能力未接入 = 代码问题,不是账号问题:不喂 errs(别让
            # "未接入"文案污染账号状态映射),上层按失败记数
            ok = False
        except Exception as exc:  # noqa: BLE001
            errs.append(f"{a.kind}:{exc}")
            logger.warning("养号失败 #%s %s: %s", acc.id, a.kind, exc)
        # ★ `url` 优先:浏览动作记的是**打开的页面地址**(点得开、可回溯),
        #   而 `target` 是裸 id —— 光看 id 分不出这是回答还是专栏。
        db.add(WarmLog(
            account_id=acc.id, action=a.kind,
            target=(a.url or a.target or a.forum or a.payload)[:255],
            # ★ 评论原文单独落 `payload`(2026-11-27):`target` 必须是裸 tid
            #   才能做"同帖不重评"去重,文案则给跨账号撞车检测用。
            payload=(a.payload if a.kind == "comment" else "")[:255],
            domain=(p.domain if p else ""), ok=ok))
        _flush_log(db, acc.id, a.kind)
        if ok:
            done += 1
            gained += SCORES.get(a.kind, (0, 0))[0]
        else:
            failed += 1

        # 停留/间隔:★ 浏览型走 `dwell_time`(2026-11-11):以前直接
        #   `page_read_time(1)` 不传正文,`len("")/30 = 0` 被 clamp 到下限
        #   8 秒 —— 五个动作连刷间隔 5-6 秒,是"秒刷"不是阅读。
        if a.kind in ("browse", "comments", "profile"):
            _nap(dwell_time(a.kind, 1))
        elif a.kind == "page":
            _nap(page_read_time(random.randint(2, 3), "x" * 1200))
        else:
            _nap(warm_gap(st))

    now = datetime.now()
    acc.last_warm_at = now
    # ★ 抽下一次养号时间:随机间隔 + **不落在静默时段**(2026-11-11)。
    acc.next_warm_at = next_warm_at(now, st)
    db.add(acc)
    db.commit()

    from app.services.account_hub import AccountHub

    hub = AccountHub(db, st)
    # ★ 小数余量累积(2026-11-10):见 `carry_score` 的说明。
    #   一天十几轮、每轮零点几分,不累积就是持续丢分。
    whole, acc.warm_pending = carry_score(acc.warm_pending, gained)
    db.add(acc)
    if whole:
        hub.add_warm(acc, whole, "养号行为")
    else:
        # 没有整分也要提交,否则 pending 余量丢失(下轮又从 0 起算)
        db.commit()
    # ★ 状态机接线:一轮全挂说明账号/网络有问题,不能只记失败就完事
    if failed > 0 and done == 0 and not env_blocked:
        # ★ 真实原因上送(第 8 轮夜审):多个动作都挂时拼接,`from_error`
        #   是子串匹配 —— 任何一个动作撞了限流墙,joined 里就含"频率过快"
        #   (贴吧真实文案,ERROR_MAP 同轮补的关键词),状态机就能判
        #   rate_limited。拼接近 200 字符(report 里 note 也是 200 截断),
        #   不会无限长。
        hub.report(acc, False, "; ".join(errs)[:200] or "养号全部动作失败")
    elif done > 0:
        hub.report(acc, True)
    elif env_blocked:
        # ★ 全部动作都被验证墙挡住（一个都没做成）：既不判成功也不判失败 ——
        #   账号状态**保持原样**。判失败会走 `report(False)` → unknown → 挡发布，
        #   而号本身没问题，是出口/会话被要求验证。等出口轮换或人过验证即可。
        logger.info("账号#%s 本轮养号全部被验证墙挡住，状态不动", acc.id)
    _refresh_consistency(db, acc)
    return {"account": acc.id, "done": done, "failed": failed,
            "warm_level": acc.warm_level}


def warm_round(db: Session, st: Settings | None = None) -> dict:
    """★ 全局一轮:**最久没养的号优先**(`last_warm_at` 升序,没养过的排最前),
    并发上限 `warm_global_concurrent`。

    ⚠️ 以前直接 `hub.pick(n=concurrent)` —— pick 按**状态**排序,
    状态 Rank 相同的号之间顺序稳定,结果是排在前面的号永远先被养:
    10 个号、concurrent=3 时,#4-#10 **永远排不上**,矩阵里只有前几个号
    能发育。docstring 说的"按 last_warm_at 升序"根本没实现。
    养号是长跑,挑选必须轮转。
    """
    st = st or get_settings()
    # ★ 静默时段整轮不上号(2026-11-11):`quiet_from_hour~quiet_to_hour`
    #   以前只挡发布。`next_warm_at` 已经会避开静默段,这里是**兜底**——
    #   手工触发、改配置、跨零点残留都可能在凌晨调进来。
    if in_quiet_hours(None, st):
        return {"picked": 0, "ok": 0, "skipped": 0, "quiet": True}
    from app.services.account_hub import AccountHub

    hub = AccountHub(db, st)
    # ★ 高危状态冷却到期的号先降级回池(2026-11-04 补:原设计冷却结束后
    #   state 永远卡在 restricted/rate_limited,账号永久停摆)
    recovered = hub.recover_expired()
    if recovered:
        logger.info("冷却到期恢复:%d 个号降级 unknown,重新参与养号", recovered)
    # 多取候选(状态/冷却过滤照旧走 pick),再按"最久没养"截断到并发上限
    # ★ 取 4 倍并发(2026-11-10):下面要滤掉"未到 next_warm_at"的号,
    #   只取 3 倍时可能整批都被滤掉,而第 10 个号其实早该养了 —— 名额
    #   白白空转。滤完再截断才是对的。
    cands = hub.pick(n=max(st.warm_global_concurrent * 4, 15))
    now = datetime.now()
    # ★ 未到点的号**不占名额**(2026-11-10):只在 `warm_account` 里拦的话,
    #   3 个名额可能被 3 个"还没到点"的号占满,它们各自 skip,而真正
    #   该养的号连候选都没进 —— 频率提高后这种空转会被放大。
    # ★ 同时排掉**根本养不了的号**(2026-11-10 实测):`hub.pick` 只排序
    #   不过滤,而「荷花世界」从 11-05 起就是 need_verify、`last_warm_at`
    #   永远最旧 ⇒ **每轮都排第一、每轮都在 `warm_account` 里被 skip**,
    #   长期白占 1/3 的并发名额。用户说"频率不够",真正丢掉的频次有一半
    #   在这里。判据必须与 `warm_account` 里那道闸**逐字一致**,否则两处
    #   漂移:一处放进来、一处挡出去,名额照样空转。
    # ★ 读侧退避中的号**不占名额**(2026-12-01):与 warm_account 入口同一
    #   判据(`_read_rest_until`)。不挡的话,3 个并发名额里 #5 每轮都排第一
    #   （它读侧受限、last_warm_at 最旧）却被 skip,真正该养的号进不来 ——
    #   与 11-10 修的 need_verify 号空转是同一个病。
    cands = [a for a in cands
             if (a.next_warm_at is None or a.next_warm_at <= now)
             and a.state in ("healthy", "unknown") and not a.in_cooldown
             and _read_rest_until(db, a, st) is None]
    cands.sort(key=lambda a: (a.last_warm_at is not None,
                              a.last_warm_at or datetime.min))
    cands = cands[:st.warm_global_concurrent]
    stat = {"picked": len(cands), "ok": 0, "skipped": 0}
    for i, a in enumerate(cands):
        if i:
            # ★ 账号切换间隔(2026-10-18 接线):一个号养完换下一个,中间留
            #   间隔,不背靠背。`account_switch_min/max` 两个配置以前只有
            #   零调用的 `account_switch_gap` 在读 = 假配置;接在这里之后
            #   它们才是真参数。间隔上限 120s,远小于停滞判据的容差
            #   (间隔×2.5+5 分钟),不会误报 job_stalled。
            _nap(account_switch_gap(st))
        r = warm_account(db, a, st)
        if r.get("skipped"):
            stat["skipped"] += 1
        else:
            stat["ok"] += 1
    return stat


def _refresh_consistency(db: Session, acc: Account) -> float:
    """★ 画像一致性:近 30 天行为中属于主领域的占比。<0.7 会暂停发帖。

    ★ 时间基线 = 最近一次赛道分派(2026-11-06):WarmLog.domain 记的是
      **当时的**主领域,换赛道后旧日志全算"不属于新领域",占比必然崩到
      ≈0 → 发帖门禁把号拉黑 30 天,换赛道等于自杀。分派事件
      (`AccountEvent.kind='track_assign'`)之后的行为才算数 —— 换赛道是
      显式决策,新基线从决策开始积累。
    """
    p = acc.profile
    if not p or not p.domain:
        return 1.0
    since = datetime.now() - timedelta(days=30)
    # 赛道分派之后的行为才计入(没分派过 = 老口径,近 30 天全算)
    ev = db.scalars(select(AccountEvent).where(
        AccountEvent.account_id == acc.id,
        AccountEvent.kind == "track_assign").order_by(
        AccountEvent.ts.desc()).limit(1)).first()
    if ev is not None:
        since = max(since, ev.ts)
    rows = db.scalars(select(WarmLog).where(WarmLog.account_id == acc.id,
                                            WarmLog.ts >= since)).all()
    if not rows:
        return p.consistency_score
    hit = sum(1 for r in rows if (r.domain or "") == p.domain)
    p.consistency_score = round(hit / len(rows), 3)
    db.add(p)
    db.commit()
    return p.consistency_score


def next_warm_at(now: datetime, st: Settings | None = None) -> datetime:
    """下一次养号时间:随机间隔,**且必须落在清醒时段**。

    ★ 静默时段以前只挡发布,不挡养号(2026-11-11 查数据才发现):
      `quiet_from_hour=1 / quiet_to_hour=7` 只被 `publisher` 和昼夜系数读,
      `warmer` 完全不看。11-11 凌晨的日志:01:02、02:00、04:01、05:04、
      06:01 各上一轮号 —— 一个"每天凌晨 2 点、4 点、5 点、6 点各刷一次
      知乎"的账号,作息本身就是机器指纹。真人凌晨是睡着的。

    顺延用**递增步进**而不是"设到 quiet_to 整点":后者会让所有被顺延的号
    都精准落在 07:00,比凌晨活动更假(一堆号 07:00 同时醒)。
    """
    st = st or get_settings()
    t = now + timedelta(hours=random.uniform(
        st.warm_next_gap_min, st.warm_next_gap_max))
    if not in_quiet_hours(t, st):
        return t
    # 落在静默段 → 步进到清醒时段
    for _ in range(48):
        t += timedelta(minutes=17 + random.uniform(0, 26))
        if not in_quiet_hours(t, st):
            break
    else:
        return t
    # ★ 顺延过的号还要再抖一次(2026-11-11):步进只能把号送到静默段出口,
    #   而夜里上不了号的号**全部**会落在 07:00-07:30 —— 深夜确实安静了,
    #   却变成"一群号早上七点集体上线",同 IP 段的活动还是扎堆。
    #   再散 0-3 小时,让它们自然分布在上午。
    t2 = t + timedelta(minutes=random.uniform(0, 180))
    return t2 if not in_quiet_hours(t2, st) else t


def _nap(sec: float) -> None:
    import time

    time.sleep(min(sec, 150.0))
