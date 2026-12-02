# -*- coding: utf-8 -*-
"""数据模型(SQLAlchemy 2.0)。

表清单对应开发文档第 5 节。**去重键是这套模型的核心** ——
采集/转存全靠它们做幂等,`UniqueConstraint` 一个都不能少。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import (BigInteger, Boolean, DateTime, Float, ForeignKey,
                        Index, Integer, String, Text, UniqueConstraint, func)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


def _utcnow() -> datetime:
    return datetime.now()


# ============================ 账号层 ============================

class Account(Base):
    """账号主表。三平台共用,`platform` 区分。"""
    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    platform: Mapped[str] = mapped_column(String(16), index=True)   # tieba/zhihu/weibo
    label: Mapped[str] = mapped_column(String(64), default="")      # 备注名
    #: ★ **平台侧真实昵称**(2026-11-09 加,用户要求"以后用昵称告诉我是哪个号")。
    #   label 是我们自己起的档案名(zh1/zh2/贴吧主号),对不上人;昵称才是
    #   用户打开 App 能认出来的那个名字。来源:whoami/各平台探测,
    #   见 tools/fetch_nicknames.py。空串 = 还没取过。
    nickname: Mapped[str] = mapped_column(String(64), default="")
    #: 状态机 7 态:healthy/unknown/guest/expired/need_verify/rate_limited/restricted
    state: Mapped[str] = mapped_column(String(20), default="unknown", index=True)
    #: 冷却截止;None = 不在冷却
    cooldown_until: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    #: 发育程度 0-100,驱动养号行为权重与发帖资格
    warm_level: Mapped[int] = mapped_column(Integer, default=0)
    #: 发帖权重(weighted 调度用)
    post_weight: Mapped[float] = mapped_column(Float, default=1.0)
    #: ★ **发布权限档**(2026-11-19):`auto` / `full` / `draft` / `none`。
    #:   `auto`(默认)= 按通道能力推断,空库升级后行为完全不变。
    #:   `draft` = 只能建草稿、人点发表(未认证公众号 / 已实名未认证的号)。
    #:   `none`  = 平台不允许这个号发布(**未实名**),门禁直接拦下。
    #: 为什么必须在**账号**上:`Channel.can_publish` 是应用/平台的资质,
    #: 而"这个号实名了没有"是号的属性 —— 同一个应用下两个号,一个已实名
    #: 一个未实名,通道能力一样、能不能发不同。只按通道判,未实名的号会被
    #: 当成"能发",发一次失败一次,还顺手把状态机打脏。
    publish_right: Mapped[str] = mapped_column(String(8), default="auto")
    #: ★ 账号标识(从凭据里抽)。用来识别"两个档案其实是同一个号"
    account_tag: Mapped[str] = mapped_column(String(64), default="", index=True)
    #: ★ **平台侧真实用户 id**(登录时由 `adapter.whoami()` 核验写入)。
    #   用它而不是 account_tag 判重:tag 是从 cookie 里猜的,而同一个人在
    #   两台机器登录会拿到两份不同 cookie、tag 不同 —— 只有 uid 能证明
    #   "这两个档案其实是同一个号"(2026-10-18 实测:扫两次同一个 App
    #   得到两套 cookie,/api/v4/me 返回同一个 uid)。
    #: 空串 = 该平台还没接身份核验,或还没核验过
    platform_uid: Mapped[str] = mapped_column(String(64), default="", index=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_warm_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    #: ★ 下次最早可以养号的时间(2026-11-10)。养完一轮就抽一个随机间隔
    #:   写进来,cron 到点时若还没到点就跳过。
    #:   为什么不用「last_warm_at + 固定间隔」:固定间隔 = 每轮都在同一批
    #:   时间点活跃,是最典型的机器人作息。存一个显式时间戳还能审计
    #:   (看板上能直接看出"这个号下一次几点该动")。
    next_warm_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    #: ★ 养号分数的**小数余量**(2026-11-10)。`warm_level` 是整数,而
    #:   browse 只值 0.5 分 —— 以前 `int(round(gained))`,一轮只成功
    #:   1 次浏览时 0.5 被 round 成 0,**分直接丢掉**;成功 3 次时 1.5
    #:   再丢 1.5。实测每天丢掉的分数≈涨到的分数(见 2026-11-10 复盘)。
    #:   余量存这里,下一轮凑整。
    warm_pending: Mapped[float] = mapped_column(Float, default=0.0)
    last_post_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    #: ★ 绑定的出口(proxies.id,**纯 Integer 无 FK** —— 删代理不连带)。
    #   绑定关系在号侧(2026-10-25 起):口径是"**一 IP 每平台一号**"——
    #   同一条 IP 可被不同平台各绑一个号,同平台内仍然一号一 IP。
    proxy_id: Mapped[int | None] = mapped_column(Integer, default=None, index=True)
    #: ★ 预热期截止(**这个号**在这条 IP 上的适应期)。跟绑定一样在号侧:
    #   同一条 Proxy 行可同时服务多个平台号,各号预热互不相干,
    #   放 Proxy 行上根本没法定义"是谁的预热"。
    warmup_until: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    profile: Mapped["AccountProfile | None"] = relationship(back_populates="account",
                                                            uselist=False)

    @property
    def proxy_warmed_up(self) -> bool:
        """绑的出口是否已过预热期。没绑 = 无预热可言,按 True 处理。"""
        return not (self.warmup_until and self.warmup_until > _utcnow())

    @property
    def in_cooldown(self) -> bool:
        return bool(self.cooldown_until and self.cooldown_until > _utcnow())

    @property
    def can_post(self) -> bool:
        return self.state == "healthy" and not self.in_cooldown


class Credential(Base):
    """加密凭据。★ 明文绝不落盘。"""
    __tablename__ = "credentials"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    #: bduss / stoken / cookie / sub
    kind: Mapped[str] = mapped_column(String(24))
    encrypted_blob: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow,
                                                 onupdate=_utcnow)


class Identity(Base):
    """设备指纹。★ UA / client hints / TLS impersonate / cookie 四者必须同源。"""
    __tablename__ = "identities"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    ua: Mapped[str] = mapped_column(Text, default="")
    #: ★ 移动端 UA(微博走 m.weibo.cn,桌面 UA 是自曝)。与 `ua` 一样来自同一次登录
    ua_mobile: Mapped[str] = mapped_column(Text, default="")
    sec_ch_ua: Mapped[str] = mapped_column(String(255), default="")
    sec_ch_ua_platform: Mapped[str] = mapped_column(String(64), default="")
    #: curl_cffi 的 impersonate 目标:chrome/edge/firefox/safari
    impersonate: Mapped[str] = mapped_column(String(24), default="chrome")
    #: 贴吧设备标识
    cuid: Mapped[str] = mapped_column(String(64), default="")
    #: 登录时抓到的真实出口 IP(用于校验"登录与采集同源")
    egress_ip_at_login: Mapped[str] = mapped_column(String(64), default="")


class Proxy(Base):
    """出口池。★ 绑定关系不在这一侧(在 `Account.proxy_id`),这里只登记 IP 本身:
    地址 / 健康 / 失败计数。同一条出口可被多个平台各绑一个号。"""
    __tablename__ = "proxies"

    id: Mapped[int] = mapped_column(primary_key=True)
    url: Mapped[str] = mapped_column(String(255), unique=True)
    kind: Mapped[str] = mapped_column(String(16), default="http")
    healthy: Mapped[bool] = mapped_column(Boolean, default=True)
    fail_count: Mapped[int] = mapped_column(Integer, default=0)


class AccountProfile(Base):
    """★ 账号画像:矩阵的地基。每个号绑 1-2 个领域,行为必须同领域。"""
    __tablename__ = "account_profiles"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), unique=True,
                                            index=True)
    #: 主领域,如"考研资料"/"影视资源"/"设计素材"
    domain: Mapped[str] = mapped_column(String(64), default="", index=True)
    #: JSON 数组:细分标签
    tags: Mapped[str] = mapped_column(Text, default="[]")
    #: JSON 数组:目标池(吧名/话题/问题 ID),上限 20
    target_pool: Mapped[str] = mapped_column(Text, default="[]")
    #: ★ 近 30 天行为中属于主领域的占比。<0.7 暂停发帖
    consistency_score: Mapped[float] = mapped_column(Float, default=1.0)
    #: 作息倾向:early/night(用于矩阵行为差异化)
    chronotype: Mapped[str] = mapped_column(String(16), default="day")
    #: 绑定的 AI 人格(1-2 个,逗号分隔)
    personas: Mapped[str] = mapped_column(String(64), default="正常路人")

    account: Mapped["Account"] = relationship(back_populates="profile")


class TrackDef(Base):
    """**自定义赛道**(2026-11-17):用户自己在页面上加的赛道。

    ★ 为什么不把内置赛道也搬进来:内置 4 个(影视/小说/考研资料/设计)的
      采集词与选题种子是调研过的,随代码走才能随版本演进;挪进库表后
      版本升级就会被旧数据顶住,改不动。这里只存**用户自己造的**,
      `tracks.load_tracks()` 做 内置 ∪ 自定义 合并。

    ★ `patterns` 是**识别词**(落到 `domains.py` 的运行时规则),`keywords`
      是**采集词**(harvest 搜索用)。两者必须分开:识别词要能命中素材标题
      (「考公」),采集词要带平台限定(「考公资料 网盘」)—— 混用会两边都不准。
    """
    __tablename__ = "track_defs"

    id: Mapped[int] = mapped_column(primary_key=True)
    #: 赛道名 = `AccountProfile.domain` 的合法值(唯一)
    name: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    desc: Mapped[str] = mapped_column(String(200), default="")
    #: JSON 数组:采集搜索词(必带"网盘/资源"限定)
    keywords: Mapped[str] = mapped_column(Text, default="[]")
    #: JSON 数组:干货选题种子
    topics: Mapped[str] = mapped_column(Text, default="[]")
    #: JSON 数组:领域识别词(素材/吧名归类用)
    patterns: Mapped[str] = mapped_column(Text, default="[]")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class WarmScore(Base):
    """warm_level 变动流水。★ 留痕才能复盘"这个号为什么养不起来"。"""
    __tablename__ = "warm_scores"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    delta: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(String(128), default="")
    ts: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class AccountEvent(Base):
    """账号事件(风控/人工介入)。"""
    __tablename__ = "account_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    #: verify_banned / rate_limited / blocked / relogin_ok
    kind: Mapped[str] = mapped_column(String(32), index=True)
    until: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    note: Mapped[str] = mapped_column(Text, default="")
    ts: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


# ============================ 采集 / 物料 ============================

class SourcePost(Base):
    """采集到的原始帖。"""
    __tablename__ = "source_posts"
    __table_args__ = (UniqueConstraint("platform", "origin_url",
                                       name="uq_source_origin"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    platform: Mapped[str] = mapped_column(String(16), index=True)
    origin_url: Mapped[str] = mapped_column(String(512))
    author_uid: Mapped[str] = mapped_column(String(64), default="")
    author_name: Mapped[str] = mapped_column(String(128), default="")
    #: ★ 2026-10-18 接线:以前**零写入点**(三平台 vendor 都不发射 `title` 键,
    #   harvester 也没写)→ 仿写只能啃 255 字 snippet、控制台标题栏全空。
    #   口径见 `harvester._row_title`(平台没给就从 snippet 截前 64 字)。
    title: Mapped[str] = mapped_column(Text, default="")
    snippet: Mapped[str] = mapped_column(Text, default="")
    keyword: Mapped[str] = mapped_column(String(128), default="")
    publish_at: Mapped[int] = mapped_column(Integer, default=0)
    #: JSON:{"comment_count":..,"liked_count":..}
    metrics: Mapped[str] = mapped_column(Text, default="{}")
    #: ★ 2026-10-18 待办④:采集行所属吧名/话题(贴吧搜索行带,知乎/微博行不带
    #   → 空串)。没有它,Target.engagement/competition 的聚合查询找不到
    #   "这个吧有哪些采集帖"——字段在模型里却没有写入点=假配置(第 7 轮同款)。
    forum_name: Mapped[str] = mapped_column(String(128), default="", index=True)
    collected_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class PanLink(Base):
    """盘链。★ 去重键 origin_url —— 同一条链不重复转。"""
    __tablename__ = "pan_links"
    __table_args__ = (UniqueConstraint("origin_url", name="uq_pan_origin"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    origin_url: Mapped[str] = mapped_column(String(512))
    #: 转存后我们自己的链接
    our_url: Mapped[str] = mapped_column(String(512), default="")
    pwd: Mapped[str] = mapped_column(String(16), default="")
    #: ★ **原分享的**提取码(2026-10-19 补)。以前只存 `pwd`(我们自己的分享码),
    #:   而正文里的"提取码:ab12"根本没被采下来 —— `_transfer_baidu` 又传了
    #:   空字符串给 `extract_pwd`,于是所有需要提取码的百度链**一条都转不动**,
    #:   症状是"分享页解析失败: uk=True files=0"(看着像链接失效)。
    #:   两个码语义不同,不能共用一个字段。
    src_pwd: Mapped[str] = mapped_column(String(16), default="")
    #: quark / baidu / xunlei / unsupported
    kind: Mapped[str] = mapped_column(String(16), default="", index=True)
    #: pending / done / failed(可重试) / skipped(终态) / unsupported(终态)
    #: / reused(复用已有链) / duplicate(我盘已有文件但无链)
    #: / space_short(这一条比剩余空间大 —— **不是链的问题**,清盘/续费后可搬)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    #: ★ 已尝试次数(2026-10-19)。`failed` 号称可重试,但队列以前只捞
    #:   `pending` —— 失败一次就永远没人管,而日志写着"可重试"。
    #:   加计数才能既真的重试、又不会无限重试把接口打到限流。
    tries: Mapped[int] = mapped_column(Integer, default=0)
    dead_reason: Mapped[str] = mapped_column(String(255), default="")
    checked_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    #: ★ 存活探测(2026-11-23)。三态:`None`=没查过/查不了,`1`=活,`0`=死。
    #: 与 `checked_at` 分工:`checked_at` 是 `pan_bridge.verify` 的 TTL 账本
    #: (只在发帖前的单条验活里刷新),这里记的是**批量巡检**的判决与时间。
    #: 两个时间混用会算出"刚查过、全是活的"的假绿 —— 实测 83% 的链已死,
    #: 而库面上看着一切正常。
    alive: Mapped[int | None] = mapped_column(Integer, default=None, index=True)
    #: 死因/结论人话(「分享者被封禁(41031)」),告警与导航页直接用
    alive_reason: Mapped[str] = mapped_column(String(120), default="")
    alive_checked_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    #: ★ **原链**的读者视角存活(2026-11-24 补)。上面那组 `alive*` 说的是
    #:   `our_url`(我们转存后建的链),这组说的是 `origin_url`(别人那条)。
    #:   为什么要分开:`our_url` 全灭时(夸克 195+百度 235 条 100% 打不开),
    #:   唯一还能发的就是**还活着的原链** —— 但那是别人的链,存活与"能不能
    #:   拿出去"是两回事,混进 `alive` 会让"自有链可用数"变成假绿。
    #:   三态同 `alive`:`None` 没查过 / `1` 读者能打开 / `0` 打不开。
    src_alive: Mapped[int | None] = mapped_column(Integer, default=None)
    src_alive_reason: Mapped[str] = mapped_column(String(120), default="")
    src_checked_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    #: 原链读者可见的标题(夸克 `sharepage/token` 的 `title`)。
    #: ★ 这是**借链**的风险闸:原链标题里常有「公众号:玉子学习资料」这类
    #:   同行引流 —— 发出去等于给别人导流,还可能被判站外引流。
    #:   没有它就没法在发布前把这类链筛掉。
    src_title: Mapped[str] = mapped_column(String(255), default="")
    #: ★ 这条原链被哪个物料**借去发帖**了(2026-11-24)。`None` = 没借出。
    #:   为什么要独占:借链是"别人的盘",一条链被七八条帖同时指向,既像
    #:   批量刷同一资源,又把"链死了要逐个改帖"的成本乘八。一条只服务一条帖。
    borrow_material_id: Mapped[int | None] = mapped_column(default=None, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    #: ★ 来源帖(2026-10-31)。采集时这条盘链是从哪个帖子正文里抠出来的。
    #:   有了它,转存被挡时才能"按来源帖标题对一遍自有盘索引"——重合就直接
    #:   建链去发,一次转存都不用(见 pan_bridge._reuse_by_title)。
    #:   老数据没有这一列的值,可用 tools/backfill_link_source.py 回填。
    source_post_id: Mapped[int | None] = mapped_column(default=None, index=True)


class PanAccount(Base):
    """★ 网盘账号池(2026-10-25)—— 一个盘型可以挂多个号,盘满了换下一个。

    ## 为什么需要它
    百度 SVIP 过期后(已用 5.08TB > 免费 2TB)整账号写能力被锁:百度拒绝
    **一切**转存(`errno=-32`,连 0 字节目录都拒)。旧实现只有 `.env` 里
    一份 `pan_baidu_cookie`,后果是整条转存链停摆 —— 750 条盘链全 `quota_hold`、
    可用 0。而"再挂一个号就能接着搬"这件事,以前只能改 .env 重启。

    ## 三个不能省的字段
    - `cookie_blob`:**Fernet 密文**(与 `Credential` 同级凭据)。列表只回
      键名(`BDUSS=***`),明文永不出库、永不出接口。
    - `cookie_fp`:规范化后的指纹,**唯一键**。同一份 cookie 换个键顺序
      重新粘一遍不该变成两个号(否则同一份配额被查两次,界面上像两个号)。
      它也是"这条配额缓存是谁的"的索引(`pan_accounts._QUOTA_CACHE`)。
    - `blocked`/`checked_at`:最近一次探针结论。**只是快照** —— 真正的
      "能不能写"每轮都按 `pan_accounts.quota_for(cookie)` 现查(10 分钟缓存),
      因为盘是会被搬满的,一个上周的 True 不该永久封掉这个号。
    """
    __tablename__ = "pan_accounts"
    __table_args__ = (UniqueConstraint("kind", "cookie_fp", name="uq_panacct_fp"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    #: baidu / quark
    kind: Mapped[str] = mapped_column(String(16), index=True)
    label: Mapped[str] = mapped_column(String(64), default="")
    #: 规范化 cookie 的 sha1 前 16 位(不含明文,可以做唯一键)
    cookie_fp: Mapped[str] = mapped_column(String(32), default="", index=True)
    cookie_blob: Mapped[str] = mapped_column(Text, default="")
    #: 停用 = 不参与转存(但历史和配额快照保留,不做硬删)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    #: 最近一次探针结论(快照,不是永久判决)
    blocked: Mapped[bool] = mapped_column(Boolean, default=False)
    blocked_reason: Mapped[str] = mapped_column(String(255), default="")
    quota_total: Mapped[int] = mapped_column(BigInteger, default=0)
    quota_used: Mapped[int] = mapped_column(BigInteger, default=0)
    quota_left: Mapped[int] = mapped_column(BigInteger, default=0)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    #: 这个号搬成过多少条 / 失败过多少次(人看"哪个号在干活")
    done_count: Mapped[int] = mapped_column(Integer, default=0)
    fail_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


# ============================ 三盘互通资源库 ============================

class PanFile(Base):
    """**我盘里的**文件索引(百度 / 夸克)。

    ★ 为什么要本地存一份(2026-10-19):转存是"把别人的东西抄到我这"，
      成本是**一份存储 + 一次风控暴露**。判断"值不值得抄"必须先知道自己
      盘里有什么 —— 而每次都去列远端目录既慢又把接口打到限流。
      所以把目录树索引到本地，判重在本地一次 SQL 完成。

    去重键 `(kind, path)`：同一路径在同一个盘里只有一条。
    """
    __tablename__ = "pan_files"
    __table_args__ = (
        UniqueConstraint("kind", "path", name="uq_panfile_path"),
        Index("ix_panfile_name_size", "kind", "name", "size"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    #: baidu / quark / xunlei
    kind: Mapped[str] = mapped_column(String(16), index=True)
    #: 盘内完整路径(baidu 是 "/xxx/yyy",quark 用名字路径同样归一)
    path: Mapped[str] = mapped_column(String(512))
    name: Mapped[str] = mapped_column(String(255), index=True)
    size: Mapped[int] = mapped_column(BigInteger, default=0)
    is_dir: Mapped[bool] = mapped_column(Boolean, default=False)
    #: 有就用(百度有 md5 字段)，没有留空 —— 不能凭空算
    md5: Mapped[str] = mapped_column(String(64), default="")
    #: 远端 id(百度的 fs_id / 夸克的 fid)，建链/删除要用
    fs_id: Mapped[str] = mapped_column(String(64), default="")
    synced_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class PanShare(Base):
    """**我们自己建过的**分享链索引 —— 资源库的第二层。

    ★ 关键区分(2026-10-19):
      - `PanFile` 回答"这份资源我盘里有没有"；
      - `PanShare` 回答"我有没有一条**能发出去的链**"。
      两者不等价:having the file ≠ having a share link。只有文件没链时，
      仍然得建一次链(建链接口未接 → 这一步会显式报 `need_link`)。
      判重只查 `PanFile` 就跳转存，会得到"文件在、但发不出去"的死结。

    `resource_key` = 资源指纹(顶层 (名,大小) 集合的稳定哈希)，
    三盘之间同一份资源应当算出**同一个 key** —— 这就是"互通"的锚点。
    """
    __tablename__ = "pan_shares"
    __table_args__ = (
        UniqueConstraint("resource_key", "kind", name="uq_panshare_key"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    resource_key: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(16), index=True)
    share_url: Mapped[str] = mapped_column(String(512), default="")
    pwd: Mapped[str] = mapped_column(String(16), default="")
    #: 文件名样本(人看的，排查时不用再去拖资源树)
    sample: Mapped[str] = mapped_column(String(255), default="")
    n_files: Mapped[int] = mapped_column(Integer, default=0)
    total_size: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)


class Material(Base):
    """物料池:改写后的可发布内容。"""
    __tablename__ = "materials"

    id: Mapped[int] = mapped_column(primary_key=True)
    pan_link_id: Mapped[int | None] = mapped_column(ForeignKey("pan_links.id"))
    source_post_id: Mapped[int | None] = mapped_column(ForeignKey("source_posts.id"))
    title: Mapped[str] = mapped_column(Text, default="")
    body: Mapped[str] = mapped_column(Text, default="")
    #: 领域(决定能投给哪些号)
    domain: Mapped[str] = mapped_column(String(64), default="", index=True)
    #: ★ 平台归属(2026-11-06 策略层补洞):正文是**按平台文体**生成的
    #:   (知乎 800-1500 字回答体 / 微博 140-300 字 / 贴吧口语短帖,CTA 与
    #:   封口也随平台分发) —— 但以前不记录是给哪个平台写的,plan() 可以
    #:   把知乎长文派给微博账号发。空串 = 通用(老数据/无平台规格的素材)。
    platform_hint: Mapped[str] = mapped_column(String(16), default="")
    persona: Mapped[str] = mapped_column(String(32), default="正常路人")
    #: pending / used / discarded
    state: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    #: 已投放次数(用于 dup_penalty)
    used_count: Mapped[int] = mapped_column(Integer, default=0)
    #: ★ 外部来源引用(2026-11-23):`redu:art:4954` / `redu:sug:1683`。
    #:   跨系统去重的**唯一凭据** —— 同一条外部内容重复同步时,靠它判断
    #:   "这条已经生成过了"。不靠标题去重:标题会被改写,改写完就认不出来了。
    external_ref: Mapped[str] = mapped_column(String(64), default="", index=True)
    #: ★ LLM-as-judge 评分(2026-11-27)。None = 还没评过,不是 0 分 ——
    #:   0 分是"模型判它很差",两者在选题排序里含义完全不同。
    llm_score: Mapped[int | None] = mapped_column(Integer, default=None)
    #: 扣分理由 JSON 数组(给看板 hover 看,不参与计算)
    llm_reasons: Mapped[str] = mapped_column(Text, default="")
    llm_judged_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class Target(Base):
    """目标位库(吧 / 话题 / 问题)。★ Agent 的决策对象之一。"""
    __tablename__ = "targets"
    __table_args__ = (UniqueConstraint("platform", "key", name="uq_target_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    platform: Mapped[str] = mapped_column(String(16), index=True)
    #: forum / topic / question
    kind: Mapped[str] = mapped_column(String(16), default="forum")
    key: Mapped[str] = mapped_column(String(255))
    domain: Mapped[str] = mapped_column(String(64), default="", index=True)
    #: 近 30 天存活率 0-1
    survival_rate: Mapped[float] = mapped_column(Float, default=-1.0)
    #: 平均回复数(0-10 量纲)。★ -1 = **从未采集**,不是"回复数为 0"——
    #:   0 是测出来的最差,两者在 `score_target` 里待遇不同(后者落中性 50)。
    engagement: Mapped[float] = mapped_column(Float, default=-1.0)
    #: 同领域帖子密度(0-10 量纲,越挤越高)。★ -1 = 从未采集,同上。
    competition: Mapped[float] = mapped_column(Float, default=-1.0)
    #: ★ 本土作战:被吧务打过就关停,恢复需人工确认
    banned: Mapped[bool] = mapped_column(Boolean, default=False)
    last_post_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)


# ============================ 发布 / 效果 ============================

class PublishTask(Base):
    __tablename__ = "publish_tasks"

    id: Mapped[int] = mapped_column(primary_key=True)
    material_id: Mapped[int] = mapped_column(ForeignKey("materials.id"), index=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    target_id: Mapped[int | None] = mapped_column(ForeignKey("targets.id"))
    scheduled_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, index=True)
    #: pending / running / done / failed / cancelled
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    fail_reason: Mapped[str] = mapped_column(String(255), default="")
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class PublishedPost(Base):
    __tablename__ = "published_posts"

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int | None] = mapped_column(ForeignKey("publish_tasks.id"))
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    platform: Mapped[str] = mapped_column(String(16), index=True)
    target_id: Mapped[int | None] = mapped_column(ForeignKey("targets.id"))
    #: ★ 内容形态(2026-11-27):`answer`=知乎回答 / `article`=知乎文章 /
    #:   `post`=其他平台主题帖。答题和文章**同池**占 24h 名额(不另开额度),
    #:   这里只做区分与看板可见,绝不能变成"回答不算发帖"的后门。
    kind: Mapped[str] = mapped_column(String(16), default="post")
    url: Mapped[str] = mapped_column(String(512), default="")
    tid: Mapped[str] = mapped_column(String(64), default="")
    alive: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    #: forum_mod / system_shield / user_report / unknown
    death_reason: Mapped[str] = mapped_column(String(32), default="")
    #: ★ 上次探测的**未知**结论(2026-11-20)。`probe_failed` / `unhuman` 以前
    #:   直接写进 `death_reason`,于是**活得好好**的帖子也带着一个"死因" ——
    #:   任何按 `death_reason != ""` 统计存活的报表都会把它们算成死的
    #:   (实测 #16/#19/#20/#23 四条知乎回答全是 `alive=1 + death_reason=probe_failed`)。
    #:   口径分开:`death_reason` 只记**真的死了**,探测未知记这里。
    probe_state: Mapped[str] = mapped_column(String(16), default="")
    bump_count: Mapped[int] = mapped_column(Integer, default=0)
    #: ★ 我们**真的**往这条帖的评论区塞了几条(2026-11-23)。必与 `bump_count`
    #:   分开:后者有 3 处失败分支会直接置 5(`bad_target:` / `needs_human` /
    #:   `banned:`),那时一条评论都没发出去。拿 bump_count 去扣自评,会把
    #:   真实读者互动一起扣成 0 —— 状态位混用,统计全塌。
    #:   实测:微博 11 条帖的 `comments_count` 恒等于 `bump_count`(5),
    #:   而 `_has_engagement` 只认 `replies + likes > 0` ⇒ 老虎机**每条都
    #:   收到"有互动"的假成功**,回流学习一直在吃空气。
    own_comments: Mapped[int] = mapped_column(Integer, default=0)
    #: ★ 上次顶帖时间(2026-11-10)。没有它就只剩一个计数,`bump_interval_min`
    #:   无从判断 —— 旧行为是"20 分钟一轮、5 次封顶",等于 100 分钟内连顶 5 次,
    #:   平台侧看到的形态是刷量而不是作者回访。迁移由 `_ensure_columns` 自动补列。
    last_bump_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    published_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    #: ★ 结果回流的时间。**非空 = 已回流过**,非空就绝不重复回流 ——
    #:   巡检每 20 分钟跑一轮,不记这个标记的话老虎机会被同一条帖子反复喂(P1)
    feedback_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)


class PostMetric(Base):
    """帖子效果快照(多时间点)。"""
    __tablename__ = "post_metrics"

    id: Mapped[int] = mapped_column(primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("published_posts.id"), index=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    views: Mapped[int] = mapped_column(Integer, default=0)
    replies: Mapped[int] = mapped_column(Integer, default=0)
    likes: Mapped[int] = mapped_column(Integer, default=0)
    alive: Mapped[bool] = mapped_column(Boolean, default=True)


class WarmLog(Base):
    __tablename__ = "warm_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    #: browse / sign / like / follow / comment / search
    action: Mapped[str] = mapped_column(String(24), index=True)
    target: Mapped[str] = mapped_column(String(255), default="")
    #: ★ 动作附带的**文本**(2026-11-27):目前只有 `comment` 用 —— 存真正
    #:   发出去的评论,既能回溯"这条评论当时写了什么",也是跨账号文案去重
    #:   的依据。`target` 仍然是 tid,别拿它塞文案(两种语义混用会毁掉素材去重)。
    payload: Mapped[str] = mapped_column(Text, default="")
    domain: Mapped[str] = mapped_column(String(64), default="")
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


# ============================ 决策 Agent ============================

class Decision(Base):
    """Agent 决策记录。★ 没有它,Agent 就是个黑盒,跑偏了没法查。"""
    __tablename__ = "decisions"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    material_id: Mapped[int | None] = mapped_column(Integer)
    account_id: Mapped[int | None] = mapped_column(Integer)
    target_id: Mapped[int | None] = mapped_column(Integer)
    #: 0-23 时段格
    slot: Mapped[int] = mapped_column(Integer, default=-1)
    score: Mapped[float] = mapped_column(Float, default=0.0)
    #: Thompson Sampling 的采样值(复盘用:它是"碰巧"还是"真优")
    theta: Mapped[float] = mapped_column(Float, default=0.0)
    #: 冷启动期走启发式而非 TS
    heuristic: Mapped[bool] = mapped_column(Boolean, default=False)
    #: LLM 归因建议(JSON 原文),**不自动执行**
    suggestion: Mapped[str] = mapped_column(Text, default="")


class ArmStat(Base):
    """老虎机臂:领域 × 目标位 × 时段 → Beta(α, β)。"""
    __tablename__ = "arm_stats"
    __table_args__ = (UniqueConstraint("arm_key", name="uq_arm"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    arm_key: Mapped[str] = mapped_column(String(255), index=True)
    alpha: Mapped[float] = mapped_column(Float, default=1.0)
    beta: Mapped[float] = mapped_column(Float, default=1.0)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow,
                                                 onupdate=_utcnow)


class RestSlot(Base):
    """每周"休息日"分配表（2026-11-20 落库）。

    ★ 为什么要落库：分配算法原来每次都按**当前启用账号集合**现算，
      并且"撞位顺延"依赖前一个号占掉了哪个 weekday。于是任何一个号
      启用/禁用/封禁，后面所有号的休息日**整周重排** —— 已经排好的
      任务瞬间落在新的休息日上。

      实证：任务 #74 在 11-19 21:00 排到 11-20 19:17 时，#5 的休息日
      算出来是周六；到 11-20 当天，启用集合变化让 #5 的休息日变成周五，
      这条任务白白撞了一次彩排红灯、当天知乎一条没发。

      `week_key` 形如 `2026-W47`，与 `_is_rest_day` 的取值口径一致。
      一旦某周某号的 slot 写下就不再改；新加入该周的号只会去占空位。
    """
    __tablename__ = "rest_slots"
    __table_args__ = (UniqueConstraint("week_key", "account_id",
                                       name="uq_rest_slot"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    week_key: Mapped[str] = mapped_column(String(16), index=True)
    account_id: Mapped[int] = mapped_column(Integer, index=True)
    slot: Mapped[int] = mapped_column(Integer)          # 0=周一 … 6=周日
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class JobHeartbeat(Base):
    """★ 作业心跳。"该来没来"本身就是信号。"""
    __tablename__ = "job_heartbeats"

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    last_run_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    @property
    def stalled(self) -> bool:
        return _utcnow() - self.last_run_at > timedelta(minutes=30)


# ============================ 告警 ============================

class Alert(Base):
    """★ 告警事件。`kind`+`key` 是去重键 —— 同一个问题只报一次,
    恢复时记 `resolved_at`(**恢复确认**:不能只报坏不报好)。

    裸 `logger.warning` 的问题:写进日志没人看、没有去重(同一问题每轮刷屏)、
    没有"恢复了"的概念。这张表 + `alerting` 服务把三件事一次闭合。
    """
    __tablename__ = "alerts"

    id: Mapped[int] = mapped_column(primary_key=True)
    #: 告警类别:job_stalled / death_cluster / circuit / publish_fail ...
    kind: Mapped[str] = mapped_column(String(32), index=True)
    #: 去重键(同一类别的具体对象,如 job_id / target_id / account_id)
    key: Mapped[str] = mapped_column(String(128), default="")
    message: Mapped[str] = mapped_column(String(500), default="")
    #: info / warning / critical
    level: Mapped[str] = mapped_column(String(16), default="warning")
    #: 重复次数(冷却期内同一问题又出现就 +1,不再新开一条)
    count: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    last_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    #: 恢复确认的时间;None = 仍在持续
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    @property
    def active(self) -> bool:
        return self.resolved_at is None
