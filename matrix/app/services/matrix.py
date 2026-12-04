# -*- coding: utf-8 -*-
"""★ 多账号矩阵编排(L3)。

## 矩阵的本质
不是"号多",而是**每个号在某个领域里看起来像一个真人专家**。20 个杂号不如 5 个垂直号。

## 一号一世界
profile / IP / UA / CUID 全隔离。**IP 数量就是矩阵规模的硬上限** ——
同一 IP 下的号会连坐,一个被封全灭。

## 分层调度
成熟号主力投放;**观察号当探索探针**(用便宜的号试新目标位,
试出效果好的再交成熟号放量)—— 这是 TS 探索阶段的正确用法。
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import Account, AccountProfile, Identity, Proxy
from app.infra.identity import new_identity, save_identity
from config.settings import Settings, get_settings
from vendor._compat import get_logger

logger = get_logger(__name__)

# ★ 本模块全量编成 .pyd。Cython 3 默认把 `x: dict[...] = ...` 当作 C 层
#   类型声明,生成 PyDict_CheckExact —— 只认纯 dict,defaultdict 这类子类
#   会在赋值当场 TypeError,进而让 /api/dashboard 返回 500。
#   所以这里一律用 `{}` + setdefault,别再把 defaultdict 塞回带注解的变量。

#: 分层:warm_level → (档位名, 日配额)
TIERS: tuple[tuple[int, str, int], ...] = (
    (80, "成熟号", 5), (60, "活跃号", 3), (40, "观察号", 1), (0, "潜行号", 0))


def tier_of(acc: Account) -> tuple[str, int]:
    w = int(acc.warm_level or 0)
    for gate, name, cap in TIERS:
        if w >= gate:
            return name, cap
    return "潜行号", 0


def tiers(db: Session) -> dict[str, list[Account]]:
    out: dict[str, list[Account]] = {}
    for a in db.scalars(select(Account).where(Account.enabled.is_(True))).all():
        name, _ = tier_of(a)
        out.setdefault(name, []).append(a)
    return dict(out)


# ---------------- 登记 ----------------

def register(db: Session, platform: str, label: str, domain: str = "",
             personas: str = "正常路人", proxy_url: str = "",
             account_tag: str = "",
             publish_right: str = "auto") -> Account:
    """登记一个账号:**一次性把指纹、画像、作息全部配齐**,不留裸号。

    `publish_right`:登记时就声明这个号"能怎么发"(auto/full/draft/none)。
    ★ 登记时定比事后补好:未实名的号如果按 auto 进来,第一轮排期就会
      派给它的任务必然失败 —— 拿一个真号去试错,代价比多填一个字段大得多。
    """
    import random

    acc = Account(platform=platform, label=label, state="unknown",
                  account_tag=account_tag or f"{platform}-{label}",
                  publish_right=publish_right or "auto")
    db.add(acc)
    db.flush()

    db.add(AccountProfile(account_id=acc.id, domain=domain, tags="[]",
                          target_pool="[]", consistency_score=1.0,
                          chronotype=random.choice(["day", "early", "night"]),
                          personas=personas))
    # ★ 桌面端与移动端 UA 一次性配齐:微博走 m.weibo.cn,没有移动端 UA 就是自曝
    ident = new_identity()
    ident["ua_mobile"] = new_identity(mobile=True)["ua"]
    save_identity(db, acc.id, ident)
    if proxy_url:
        from app.infra.egress import bind_proxy

        bind_proxy(db, acc.id, proxy_url)
    db.commit()
    logger.info("已登记账号 #%s %s/%s 领域=%s", acc.id, platform, label, domain or "(未设)")
    return acc


def set_targets(db: Session, account_id: int, targets: list[str]) -> int:
    """设置目标池,上限 20。低于 5 个时 Warmer 会自动从公域补充。"""
    import json

    p = db.scalars(select(AccountProfile).where(
        AccountProfile.account_id == account_id)).first()
    if not p:
        return 0
    p.target_pool = json.dumps(targets[:20], ensure_ascii=False)
    db.add(p)
    db.commit()
    return len(targets[:20])


# ---------------- 隔离校验 ----------------

def validate_isolation(db: Session) -> list[str]:
    """★ 一号一世界体检。返回问题清单(空 = 全部合规)。"""
    problems: list[str] = []
    accounts = list(db.scalars(select(Account).where(Account.enabled.is_(True))).all())

    # 1 一号一 IP
    ip_map: dict[str, list[int]] = {}
    for a in accounts:
        ident = db.scalars(select(Identity).where(
            Identity.account_id == a.id)).first()
        ip = (ident.egress_ip_at_login if ident else "") or ""
        if ip:
            ip_map.setdefault(ip, []).append(a.id)
    for ip, ids in ip_map.items():
        if len(ids) > 1:
            problems.append(f"IP {ip} 上绑了 {len(ids)} 个号(会连坐): {ids}")

    # 2 一号一 UA(同 UA 也是暴露点)
    ua_map: dict[str, list[int]] = {}
    for a in accounts:
        ident = db.scalars(select(Identity).where(
            Identity.account_id == a.id)).first()
        if ident and ident.ua:
            ua_map.setdefault(ident.ua, []).append(a.id)
    for ua, ids in ua_map.items():
        if len(ids) > 1:
            problems.append(f"UA 重复被 {len(ids)} 个号共用: {ids}")

    # 3 一号一 profile(同平台同 label 视为重复登记)
    label_map: dict[str, list[int]] = {}
    for a in accounts:
        label_map.setdefault(f"{a.platform}|{a.label}", []).append(a.id)
    for k, ids in label_map.items():
        if len(ids) > 1:
            problems.append(f"重复登记 {k}: {ids}")

    # 4 ★ 平台 uid 重复 —— **最硬的判重**。
    #    cookie 会变(换机器/重登/扫码两次都拿到新串),`account_tag` 是从
    #   cookie 猜的,所以只有平台侧 uid 能证明"这两个档案是同一个人"。
    #   2026-10-18 实测:同一部手机扫两次,两套完全不同的 cookie,
    #   隔离体检一条都不报,但 /api/v4/me 的 uid 一模一样。
    uid_map: dict[str, list[int]] = {}
    for a in accounts:
        uid = (a.platform_uid or "").strip()
        if uid:
            uid_map.setdefault(f"{a.platform}:{uid}", []).append(a.id)
    for k, ids in uid_map.items():
        if len(ids) > 1:
            problems.append(f"平台 uid 重复(同一个号登记了两遍): {k} → {ids}")

    # 5 账号标识重复(两个档案其实是同一个号)
    tag_map: dict[str, list[int]] = {}
    for a in accounts:
        if a.account_tag:
            tag_map.setdefault(a.account_tag, []).append(a.id)
    for tag, ids in tag_map.items():
        if len(ids) > 1:
            problems.append(f"账号标识重复(可能是同一个号): {tag} → {ids}")

    # 6 ★ 没绑代理的号 = 共用本机出口。IP 数量是矩阵规模的硬上限,
    #     所以"裸号 ≥2"和"两个号共用一个 IP"是**同一种**风险。
    from app.infra.egress import proxy_of

    bare = [a.id for a in accounts if proxy_of(db, a.id) is None]
    if len(bare) > 1:
        problems.append(f"{len(bare)} 个号未绑代理、共用本机出口(会连坐): {bare}")
    return problems


# ---------------- 并发 / 错峰 ----------------

def can_start_post(db: Session, st: Settings | None = None,
                   exclude_id: int | None = None) -> tuple[bool, str]:
    """同时运行的**发帖任务**数 ≤ `matrix_post_concurrent`。

    ⚠️ 以前写成 `db.scalar(...) is not None` —— 那只判断"有没有 running",
    等价于把上限当成了 1。`matrix_post_concurrent` 是个从来没生效过的参数。
    ★ 后来还发现第二层:调度器从来不把任务置成 `running`,这里永远数到 0,
    并发上限依然是句空话。现在 `_run_publish` 发之前会置 running。

    ★ `exclude_id`:当前正在发的那条任务**不能把自己算进上限** ——
    否则并发上限 1 时,每条任务过门禁时看到的都是"1 个 running(就是我自己)",
    把自己拦死,一条都发不出去。
    """
    st = st or get_settings()
    from app.db.models import PublishTask

    q = select(func.count()).select_from(PublishTask).where(
        PublishTask.status == "running")
    if exclude_id is not None:
        q = q.where(PublishTask.id != exclude_id)
    running = int(db.scalar(q) or 0)
    return ((True, "") if running < st.matrix_post_concurrent else
            (False, f"并发发帖已达上限 {running}/{st.matrix_post_concurrent}"))


def target_cooldown_ok(db: Session, target_id: int,
                       st: Settings | None = None,
                       at: datetime | None = None) -> tuple[bool, str]:
    """同一目标位相邻发帖间隔 ≥ `target_interval_min`(**不分账号**)。

    `at` = 判定时刻（彩排传任务计划时刻，真实发布传 now），统一时间基准。
    """
    from datetime import timedelta

    from app.db.models import PublishedPost

    st = st or get_settings()
    now = at or datetime.now()
    since = now - timedelta(minutes=st.target_interval_min)
    hit = db.scalars(select(PublishedPost).where(
        PublishedPost.target_id == target_id,
        PublishedPost.published_at >= since).limit(1)).first()
    return (False, "目标位间隔未到") if hit else (True, "")


def material_reuse_ok(db: Session, material_id: int,
                      st: Settings | None = None,
                      at: datetime | None = None) -> tuple[bool, str]:
    """同一素材不同号投放间隔 ≥ `material_reuse_interval_h`。

    ★ 2026-10-26 夜审第 3 轮:起算点从"建过任务"改成"**真发过**"。
      原来只按 `PublishTask.created_at` 算,pending / running / failed /
      cancelled 的任务**都占坑** —— 一条硬失败、或被退避重排的任务,能让
      同素材在间隔内被任何号投放都被拦,可实际上一条都没发出去,文案
      "素材投放间隔未到"与事实不符(把"排过"当"发过")。
      改为经 `PublishedPost.task_id` 反查真实发布记录,与
      `target_cooldown_ok` 锚 `published_at` 同一把尺:**间隔的起算点
      必须是真实发布,不是计划**。不走任务的发布追不到素材,本来也无从
      违反素材间隔,不影响判据。
    """
    from datetime import timedelta

    from app.db.models import PublishedPost, PublishTask

    st = st or get_settings()
    now = at or datetime.now()
    since = now - timedelta(hours=st.material_reuse_interval_h)
    hit = db.scalars(select(PublishedPost).join(
        PublishTask, PublishedPost.task_id == PublishTask.id).where(
        PublishTask.material_id == material_id,
        PublishedPost.published_at >= since).limit(1)).first()
    return (False, "素材投放间隔未到") if hit else (True, "")


def overview(db: Session) -> dict:
    """矩阵总览(控制台用)。"""
    t = tiers(db)
    accounts = list(db.scalars(select(Account).where(Account.enabled.is_(True))).all())
    by_platform: dict[str, int] = {}
    for a in accounts:
        by_platform[a.platform] = by_platform.get(a.platform, 0) + 1
    proxies = list(db.scalars(select(Proxy)).all())
    # ★ 预热在号侧:一条出口上所有绑它的号都过线,这条出口才算"已预热"
    warm_by_proxy: dict[int, bool] = {}
    for a in db.scalars(select(Account).where(
            Account.proxy_id.is_not(None))).all():
        warm_by_proxy[a.proxy_id] = (warm_by_proxy.get(a.proxy_id, True)
                                     and a.proxy_warmed_up)
    return {"accounts": len(accounts), "by_platform": dict(by_platform),
            "tiers": {k: len(v) for k, v in t.items()},
            "proxies": len(proxies),
            "proxies_ready": sum(1 for p in proxies
                                 if warm_by_proxy.get(p.id)),
            "problems": validate_isolation(db)}
