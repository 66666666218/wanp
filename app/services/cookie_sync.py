# -*- coding: utf-8 -*-
"""cookie 漂移自愈:把浏览器会话里的现行 cookie 回写凭据库(2026-11-09)。

## 病根(实测,不是推测)

凭据库里的 cookie 是"某天抓的那一份";浏览器档案(`data/browser_state/`)
每次打开都会被平台下发新 cookie —— 两边**越走越远**。
微博「用户9047996259」实测:

    库里   SUB=…qDVV25LCNf3q  (90 字)
    会话   SUB=…g8FHwrn85XA0  (94 字)   ← 平台认的是这一份
    ⇒ 采集接口 ok=-100,302 到 passport,连续失败 35 轮

而同一个号在浏览器里搜得好好的(16 张 card)。**所以这不是登录失效,
是"我们拿了一份过期凭据"** —— 错误文案里的"重新登录"是误导,真正的修法
是"把浏览器那份抄回来"。

## 口径

- 浏览器会话 = 事实来源
- 每个平台只回写它对应的那一种凭据(weibo/sub、zhihu/cookie、tieba/bduss)
- 采集/发布撞到鉴权类失败时调用 `sync_one()` 一次,再重试一次;
  **只自愈一次**,重试仍失败就照实报警(不许无限重试烧号)
"""
from __future__ import annotations

from sqlalchemy import select

from app.db.models import Account
from app.infra.browser import open_session
from app.infra.credentials import credential_of, set_credential
from vendor._compat import get_logger

logger = get_logger(__name__)

#: 平台 → (凭据 kind, 打开哪个页拿 cookie)
PLAT_SPEC: dict[str, tuple[str, str]] = {
    "weibo": ("sub", "https://m.weibo.cn/"),
    "zhihu": ("cookie", "https://www.zhihu.com/"),
    "tieba": ("bduss", "https://tieba.baidu.com/"),
}


def _cookie_string(ctx, url: str) -> str:
    try:
        cs = ctx.cookies(url)
    except Exception:                    # noqa: BLE001
        cs = ctx.cookies()
    return "; ".join(f"{c['name']}={c['value']}" for c in cs if c.get("value"))


def sync_one(acc: Account, dry: bool = False, headless: bool = True) -> str:
    """把该号浏览器会话里的 cookie 抄回凭据库。返回人话结论。"""
    spec = PLAT_SPEC.get(acc.platform)
    if not spec:
        return "无导出实现"
    kind, url = spec
    with open_session(acc, platform=acc.platform, headless=headless) as s:
        if not s.goto(url):
            return "页面打不开"
        s.human_pause(1.2, 2.2)
        if acc.platform == "tieba":
            bduss = next((c["value"] for c in s.page.context.cookies(url)
                          if c["name"] == "BDUSS"), "")
            new = bduss
            if not new:
                return "会话里没有 BDUSS"
        else:
            new = _cookie_string(s.page.context, url)
            if not new:
                return "会话里没有 cookie"
    old = credential_of(acc, kind) or ""
    if old.strip() == new.strip():
        return f"{kind}: 与库一致,无需回写"
    if dry:
        return (f"{kind}: 库 {len(old)} 字 / 会话 {len(new)} 字,**不一致**")
    from app.db.database import get_session_factory

    with get_session_factory()() as db:
        set_credential(db, acc.id, kind, new)
    logger.info("cookie 回写:账号#%s %s %s→%s 字", acc.id, kind, len(old), len(new))
    return f"{kind}: 已回写({len(old)} → {len(new)} 字)"


def looks_like_auth_failure(exc: BaseException) -> bool:
    """这个异常像不像"我们凭据过期了"?(可自愈的那类)"""
    kind = getattr(exc, "kind", "")
    if kind in ("login_expired", "expired"):
        return True
    s = str(exc)
    return any(k in s for k in ("登录态", "302", "passport", "432",
                                "403", "未登录", "login"))


def all_accounts() -> list[Account]:
    from app.db.database import get_session_factory

    with get_session_factory()() as db:
        return list(db.scalars(select(Account).where(
            Account.enabled.is_(True)).order_by(Account.id)).all())
