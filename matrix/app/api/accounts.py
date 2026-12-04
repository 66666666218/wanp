# -*- coding: utf-8 -*-
"""账号路由。"""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.database import session
from app.db.models import Account, AccountProfile

router = APIRouter(prefix="/api/accounts", tags=["accounts"])


class AccountIn(BaseModel):
    platform: str
    label: str
    domain: str = ""
    personas: str = "正常路人"
    proxy_url: str = ""
    account_tag: str = ""
    #: auto/full/draft/none。登记时就说明"这个号能不能发",见 matrix.register
    publish_right: str = "auto"


class AccountPatch(BaseModel):
    """改一个号的可管理字段。**不含凭据/状态机** —— 那些只能由养号与平台回流改。

    `publish_right`(2026-11-19)是**例外地**允许人改的:它是"资质/意愿",
    不是平台反馈回来的状态。人比系统更早知道"这个号没实名,
    先按仅草稿跑",系统自己去猜只能靠发失败来发现 —— 那是拿号试错。
    """
    enabled: bool | None = None
    label: str | None = None
    domain: str | None = None
    personas: str | None = None
    publish_right: str | None = None


class BatchAccountIn(BaseModel):
    """批量登记:一行一个 `平台,备注[,领域[,IP]]`,空行与 `#` 注释忽略。

    为什么用文本而不是 JSON 数组:人的来源是 Excel 一列、记事本一份名单,
    粘进来最省事;而且**逐行报错**(第 3 行平台写错了)比整批 400 有用得多。
    """
    text: str = ""


#: 认得的三平台。写错的平台名不许静默登记(否则养号/发帖全找不到它)
PLATFORMS = ("tieba", "zhihu", "weibo")


class CredentialIn(BaseModel):
    kind: str
    value: str


class OAuthCodeIn(BaseModel):
    """微博开放接口授权码回填。

    ★ code 是一次性、5 分钟有效的敏感值 —— 只在内存里走一趟换 token,
    绝不进日志、不落库、不回前端。token 存进加密凭据表后 code 即作废。
    """
    code: str = ""


@router.post("/{account_id}/oauth")
def oauth_exchange(account_id: int, payload: OAuthCodeIn,
                   db: Session = Depends(session)) -> dict:
    """把回调地址里的 code 换成 token 落库,闭合「去重新授权」最后一步。

    以前页面只做到"打开授权页",然后让人跑 `tools/weibo_open_auth.py --code`
    —— 客户不会跑命令行就卡死。这里复用 `app.channels.weibo_open` 的同源
    函数(不是重写一份 OAuth),换完立刻核验 token 归属,防止挂到别人名下。

    ★ 只有微博有开放接口通道;别的平台调用直接 400,不静默写空凭据。
    """
    from app.channels import weibo_open
    from app.channels.base import get_channel
    from app.db.models import Account
    from app.services.alerting import resolve_alert
    from config.settings import get_settings

    a = db.get(Account, account_id)
    if a is None:
        raise HTTPException(404, "账号不存在")
    if a.platform != "weibo":
        raise HTTPException(400, "只有微博开放接口需要 code 回填")

    code = (payload.code or "").strip()
    if not code:
        raise HTTPException(400, "code 为空 —— 从授权回调地址里复制 code= 后面的值")

    st = get_settings()
    key = (getattr(st, "weibo_open_app_key", "") or "").strip()
    secret = (getattr(st, "weibo_open_app_secret", "") or "").strip()
    redirect = (getattr(st, "weibo_open_redirect_uri", "") or "").strip()
    if not (key and secret and redirect):
        raise HTTPException(400, "未配置 WEIBO_OPEN_APP_KEY/SECRET/REDIRECT_URI")

    try:
        bundle = weibo_open.exchange_code(key, secret, redirect, code)
        weibo_open.save_token(db, a.id, bundle)
    except RuntimeError as exc:
        # exchange_code 内部已脱敏(code/secret 不会出现在文案里)
        raise HTTPException(400, f"授权码换取 token 失败:{exc}") from None

    # token 已落库,授权告警就可以摘了 —— 核验失败是"提醒核对",不是
    # "授权失败";让人以为没存上会去重新授权,而 code 是一次性的早已作废。
    resolve_alert(db, "open_auth", f"weibo:{a.id}")
    days = ((bundle.expires_at - time.time()) / 86400) if bundle.expires_at else 0

    # 核验归属:token 必须是"这个号"授权的,挂错号等于发到别人名下
    who = get_channel("weibo").whoami(a)
    warn = ""
    if not who.get("ok"):
        warn = who.get("why") or "token 核验失败"
    elif bundle.uid and str(who.get("uid") or "") != bundle.uid:
        warn = "token 归属与授权返回的 uid 不一致,请核对是否用对了微博号"
    return {"ok": True, "uid": bundle.uid, "days": round(days, 1),
            "whoami": who.get("ok"), "warn": warn}


class SealIn(BaseModel):
    """★ 登录现场封印:把**浏览器真实 UA** 与当时出口 IP 存进存档。

    不封印的下场:登录用 Edge 154、采集用硬编码 Chrome 138 —— 指纹与凭据不同源,
    redian 那次"新号活不过一天"就是这么来的。
    """
    ua: str = ""
    ip: str = ""
    mobile: bool = False


class ProxyIn(BaseModel):
    url: str


@router.get("")
def list_accounts(db: Session = Depends(session)) -> list[dict]:
    from sqlalchemy import select as _select

    from app.db.models import Alert
    from app.infra.egress import proxy_of, redact_proxy_url
    from app.services import transport as tp
    from app.services.matrix import tier_of

    # ★ 一次性取"未恢复的授权告警",不要每个号查一次(SQLite + 11 个号
    #   就是 11 次全表扫)。key 的格式由 `publisher._alert_manual` 定:
    #   `{platform}:{id}`
    auth_keys = {
        r.key for r in db.scalars(_select(Alert).where(
            Alert.kind == "open_auth", Alert.resolved_at.is_(None))).all()
    }
    open_mode = tp.is_open()

    rows = db.scalars(select(Account)).all()
    out = []
    for a in rows:
        p = a.profile
        tier, cap = tier_of(a)
        pr = proxy_of(db, a.id)
        # 生效档要按**当前通道**算:同一个号在协议路是 full、切到开放接口
        # 可能变 draft —— 看板显示的必须是"现在真会怎么发",不是库里的原始值
        ch = tp.open_channel(a.platform) if open_mode else None
        out.append({"id": a.id, "platform": a.platform, "label": a.label,
                    # ★ 平台侧真实昵称(2026-11-09):label 是我们起的档案名
                    #   (zh1/贴吧主号),用户认的是 App 里那个名字。前端
                    #   优先显示 nickname,空则退回 label。
                    "nickname": a.nickname or "",
                    "state": a.state, "warm_level": a.warm_level,
                    "in_cooldown": a.in_cooldown, "can_post": a.can_post,
                    "domain": (p.domain if p else ""),
                    "personas": (p.personas if p else ""),
                    "consistency": (p.consistency_score if p else None),
                    # ★ 出口与启停必须出现在列表里:否则"哪个号在裸奔(共用本机 IP)"
                    #   和"哪个号已经停用"只能靠人记 —— 而这两个正是矩阵最要紧的两件事
                    "enabled": bool(a.enabled), "tier": tier, "daily_cap": cap,
                    "proxy_url": redact_proxy_url(pr.url) if pr else "",
                    # ★ 预热在号侧(`Account.warmup_until`):同一条 IP 被多个
                    #   平台共用时,各号预热互不相干
                    "proxy_warmed_up": a.proxy_warmed_up if pr else False,
                    # ★ 绑着一条"测不通"的 IP,比裸奔更难发现:出口看着有,
                    #   实际每次请求都在超时。这个信号必须跟着号一起显示
                    "proxy_healthy": bool(pr.healthy) if pr else True,
                    "platform_uid": a.platform_uid or "",
                    # ★ 2026-10-31 账号卡片改版:一个号一个板块,板上要回答
                    #   "这个号多久没动了 / 什么时候解冻" —— 这几项只读,
                    #   不给页面改的机会(状态与时间戳只由养号/发帖/平台回流写)
                    "last_warm_at": str(a.last_warm_at or ""),
                    "last_post_at": str(a.last_post_at or ""),
                    "cooldown_until": str(a.cooldown_until or ""),
                    "warmup_until": str(a.warmup_until or ""),
                    # ★ 发布权限档(2026-11-19):`publish_right` 是人设的原始值,
                    #   `right_effective` 是"现在真会怎么发"(按当前通道推)。
                    #   两个都出:只出原始值,看板会显示 auto 等于什么都没说;
                    #   只出生效值,人就没法看出自己设过没有。
                    "publish_right": (a.publish_right or tp.AUTO),
                    "right_effective": tp.publish_right_of(a, ch),
                    "right_cn": tp.RIGHT_CN.get(
                        tp.publish_right_of(a, ch), ""),
                    # ★ 开放接口要人工重新授权时,账号卡上直接亮红点 ——
                    #   告警只躺在「告警」面板里,人会以为"不发帖是号被限流了"
                    "needs_auth": f"{a.platform}:{a.id}" in auth_keys})
    return out


@router.post("/batch")
def create_batch(payload: BatchAccountIn, db: Session = Depends(session)) -> dict:
    """批量登记账号。逐行报明细(成功/失败原因),不因一行写错整批失败。"""
    from app.services.matrix import register

    lines = [ln.strip() for ln in (payload.text or "").splitlines()]
    lines = [ln for ln in lines if ln and not ln.startswith("#")]
    if not lines:
        raise HTTPException(400, "没有可登记的账号(每行一个:平台,备注[,领域[,IP]])")
    created: list[dict] = []
    bad: list[dict] = []
    for ln in lines:
        # 中英文逗号都认 —— 从 Excel/微信里粘过来的经常是中文逗号
        parts = [s.strip() for s in ln.replace("，", ",").split(",")]
        platform = (parts[0] if parts else "").lower()
        label = parts[1] if len(parts) > 1 else ""
        domain = parts[2] if len(parts) > 2 else ""
        proxy_url = parts[3] if len(parts) > 3 else ""
        if platform not in PLATFORMS:
            bad.append({"line": ln, "why": f"平台只能是 {'/'.join(PLATFORMS)}"})
            continue
        if not label:
            bad.append({"line": ln, "why": "缺备注名(第二列)"})
            continue
        try:
            a = register(db, platform, label, domain, "正常路人", proxy_url)
        except ValueError as exc:          # 代理地址不合格(register→bind_proxy)
            db.rollback()                  # 该行已 flush 的号必须回滚,不能留半条
            bad.append({"line": ln, "why": str(exc)})
            continue
        except Exception as exc:            # noqa: BLE001
            # ★ 一行失败不许拖垮整批:但**必须把原因交出来**,不能静默跳过
            db.rollback()
            bad.append({"line": ln, "why": f"{type(exc).__name__}: {exc}"})
            continue
        created.append({"id": a.id, "platform": a.platform, "label": a.label})
    return {"total": len(lines), "created": created, "bad": bad,
            "n_created": len(created), "n_bad": len(bad)}


@router.patch("/{account_id}")
def patch_account(account_id: int, payload: AccountPatch,
                  db: Session = Depends(session)) -> dict:
    """启停 / 改备注 / 改领域 / 改人格。**停用 = 不参与养号和发帖,历史数据保留**。"""
    a = db.get(Account, account_id)
    if not a:
        raise HTTPException(404, "账号不存在")
    changed: list[str] = []
    if payload.enabled is not None and bool(payload.enabled) != bool(a.enabled):
        a.enabled = bool(payload.enabled)
        changed.append("enabled")
    if payload.label is not None and payload.label.strip() and payload.label != a.label:
        a.label = payload.label.strip()
        changed.append("label")
    if payload.domain is not None or payload.personas is not None:
        p = a.profile
        if p is not None:
            if payload.domain is not None and payload.domain != p.domain:
                p.domain = payload.domain.strip()
                changed.append("domain")
            if payload.personas is not None and payload.personas.strip() \
                    and payload.personas != p.personas:
                p.personas = payload.personas.strip()
                changed.append("personas")
    if payload.publish_right is not None:
        from app.services import transport as tp

        val = payload.publish_right.strip().lower()
        if val not in (tp.AUTO,) + tp.RIGHTS:
            raise HTTPException(
                400, f"publish_right 只能是 {'/'.join((tp.AUTO,) + tp.RIGHTS)}")
        if val != (a.publish_right or tp.AUTO):
            a.publish_right = val
            changed.append("publish_right")
    db.add(a)
    db.commit()
    return {"ok": True, "id": a.id, "enabled": bool(a.enabled),
            "label": a.label, "domain": (a.profile.domain if a.profile else ""),
            "changed": changed}


@router.post("")
def create_account(payload: AccountIn, db: Session = Depends(session)) -> dict:
    from app.infra.egress import ProxyConflict
    from app.services.matrix import register

    if payload.platform not in PLATFORMS:
        raise HTTPException(400, f"平台只能是 {'/'.join(PLATFORMS)}")
    if not (payload.label or "").strip():
        raise HTTPException(400, "备注名不能为空(矩阵里靠它认号)")
    try:
        a = register(db, payload.platform, payload.label.strip(), payload.domain,
                     payload.personas, payload.proxy_url, payload.account_tag,
                     payload.publish_right)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(400, str(exc)) from exc
    except ProxyConflict as exc:
        db.rollback()
        raise HTTPException(409, str(exc)) from exc
    return {"id": a.id, "platform": a.platform, "label": a.label}


@router.post("/{account_id}/credential")
def set_credential(account_id: int, payload: CredentialIn,
                   db: Session = Depends(session)) -> dict:
    from app.infra.credentials import set_credential

    a = db.get(Account, account_id)
    if not a:
        raise HTTPException(404, "账号不存在")
    set_credential(db, account_id, payload.kind, payload.value)
    # ★ 填凭据的这个瞬间,人刚从这个出口登录过 —— 记下来当同源校验的基准
    from app.infra.egress import record_login_ip

    ip = record_login_ip(db, account_id)
    return {"ok": True, "account": account_id, "kind": payload.kind, "ip": ip}


@router.post("/{account_id}/seal")
def seal(account_id: int, payload: SealIn, db: Session = Depends(session)) -> dict:
    """★ 封印登录现场(UA + 出口 IP)。登录工具拿到真实 UA 后调这个。"""
    from app.infra.egress import seal_login

    a = db.get(Account, account_id)
    if not a:
        raise HTTPException(404, "账号不存在")
    return seal_login(db, account_id, payload.ua, payload.ip, payload.mobile)


@router.post("/{account_id}/proxy")
def bind_proxy(account_id: int, payload: ProxyIn,
               db: Session = Depends(session)) -> dict:
    """绑定出口(**一 IP 每平台一号**:同平台已有别的号绑这条 → 409,
    跨平台共用放行)。**绑定即进入 48h 预热期**,预热期内不许发帖。

    `url` 传空串 = **解绑**(回到本机出口)。解绑做成同一个端点的空值分支,
    是因为页面上它是同一个动作("这个号的出口改成…",改成"无"也是改成)。
    """
    from app.infra.egress import ProxyConflict
    from app.infra.egress import bind_proxy as _bind
    from app.infra.egress import unbind_proxy as _unbind

    a = db.get(Account, account_id)
    if not a:
        raise HTTPException(404, "账号不存在")
    if not (payload.url or "").strip():
        return {"ok": True, "account": account_id, "unbound": _unbind(db, account_id),
                "warmup_until": None}
    try:
        row = _bind(db, account_id, payload.url)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except ProxyConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    # ★ 预热在号侧(`Account.warmup_until`),不在 Proxy 行上
    return {"ok": True, "account": account_id, "proxy_url": row.url,
            "warmup_until": str(a.warmup_until or "")}


@router.post("/{account_id}/relogin")
def note_relogin(account_id: int, db: Session = Depends(session)) -> dict:
    """★ 人把要求做的事做完了 —— 这件事本身就是清记号的时机。"""
    from app.services.account_hub import AccountHub

    a = db.get(Account, account_id)
    if not a:
        raise HTTPException(404, "账号不存在")
    AccountHub(db).note_relogin(a)
    return {"ok": True, "state": a.state}


@router.post("/{account_id}/reinstated")
def note_reinstated(account_id: int, db: Session = Depends(session)) -> dict:
    """★ 人工申诉/解封通过后放回:落 unknown,由下一轮真实动作洗白。

    为什么不是直接 healthy:解封初期常有观察期,一次"我以为好了"就满速发帖,
    等于把钱又押回同一张牌桌(2026-11-09 知乎「停用」复盘)。
    """
    from app.services.account_hub import AccountHub
    from app.services.alerting import resolve_alert

    a = db.get(Account, account_id)
    if not a:
        raise HTTPException(404, "账号不存在")
    AccountHub(db).note_reinstated(a)
    resolve_alert(db, "account_banned", str(account_id))
    return {"ok": True, "state": a.state}


@router.post("/{account_id}/targets")
def set_targets(account_id: int, targets: list[str],
                db: Session = Depends(session)) -> dict:
    from app.services.matrix import set_targets as _set

    n = _set(db, account_id, targets)
    return {"ok": True, "count": n}


@router.get("/{account_id}/profile")
def get_profile(account_id: int, db: Session = Depends(session)) -> dict:
    p = db.scalars(select(AccountProfile).where(
        AccountProfile.account_id == account_id)).first()
    if not p:
        raise HTTPException(404, "画像不存在")
    return {"domain": p.domain, "tags": p.tags, "target_pool": p.target_pool,
            "consistency_score": p.consistency_score,
            "chronotype": p.chronotype, "personas": p.personas}
