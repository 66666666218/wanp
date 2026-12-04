# -*- coding: utf-8 -*-
"""设备指纹(L2)。

## ★ 铁律:四者同源
UA / client hints / TLS impersonate / cookie **必须来自同一时刻的同一次登录**。
redian 定位"新号活不过一天"的那次排查,根因就是:
登录用 Edge 154(UA 带 Edg/),采集用硬编码 Chrome 138 —— 指纹与凭据不同源。

正解不是"把 138 改成 154"(下次升级又会漂),而是**登录时把真实 UA 存进凭据存档,
后续所有请求从存档取**。
"""
from __future__ import annotations

import random
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Identity
from vendor._compat import get_logger

logger = get_logger(__name__)

#: 兜底 UA 池。**登录时会用浏览器真实 UA 覆盖**,这里只是没存档时的临时值。
#: ⚠️ 池子刻意做大(9 个):只有 3 个时,3 个号就有一半概率撞 UA,
#:   而 `matrix.validate_isolation` 会把 UA 重复算作暴露点 —— 那是误报,
#:   但误报多了就没人看体检了。
_UA_POOL = tuple(
    (fam, f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          f"(KHTML, like Gecko) Chrome/{v}.0.0.0 Safari/537.36{suffix}")
    for fam, suffix, vs in (
        ("chrome", "", (128, 130, 131, 133, 135)),
        ("edge", " Edg/131.0.0.0", (128, 130, 131)),
    )
    for v in vs
) + (
    ("firefox", "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) "
                "Gecko/20100101 Firefox/133.0"),
)

#: 移动端 UA 池。**微博走 m.weibo.cn,拿桌面 UA 去请求就是自曝** ——
#:   所以移动端指纹要单独存档,与桌面端同源(同一次登录抓到)。
_UA_POOL_MOBILE = tuple(
    f"Mozilla/5.0 (iPhone; CPU iPhone OS {os} like Mac OS X) "
    f"AppleWebKit/605.1.15 (KHTML, like Gecko) Version/{ver} Mobile/15E148 Safari/604.1"
    for os, ver in (("17_0", "17.0"), ("17_4", "17.4"), ("18_0", "18.0"),
                    ("18_2", "18.2"))
) + tuple(
    f"Mozilla/5.0 (Linux; Android {a}; {m}) AppleWebKit/537.36 "
    f"(KHTML, like Gecko) Chrome/{c}.0.0.0 Mobile Safari/537.36"
    for a, m, c in (("13", "Pixel 8", "131"), ("14", "SM-S921B", "133"),
                    ("12", "M2102K1C", "130"))
)

_CHROME_VER = re.compile(r"(?:Chrome|Edg|Firefox|Version)/(\d+)\.")


def browser_family(ua: str) -> str:
    if "Edg/" in ua:
        return "edge"
    if "Firefox/" in ua:
        return "firefox"
    if "Chrome/" in ua:
        return "chrome"
    if "Safari/" in ua and "Chrome" not in ua:
        return "safari"
    return "chrome"


def chrome_major(ua: str) -> int:
    m = _CHROME_VER.search(ua or "")
    return int(m.group(1)) if m else 131


def normalize_ua(ua: str) -> str:
    """★ 无头浏览器会在 UA 里自曝 `HeadlessChrome`,必须洗掉。"""
    return (ua or "").replace("HeadlessChrome", "Chrome")


def impersonate_for(ua: str) -> str:
    """UA → curl_cffi 的 impersonate 目标。**与 UA 同族**,否则 TLS 指纹穿帮。"""
    return {"edge": "edge", "firefox": "firefox",
            "safari": "safari"}.get(browser_family(ua), "chrome")


def build_client_hints(ua: str) -> dict[str, str]:
    """由 UA 推 sec-ch-ua 三件套。★ 必须与 UA 对得上。"""
    fam = browser_family(ua)
    ver = chrome_major(ua)
    if fam == "edge":
        brand = f'"Microsoft Edge";v="{ver}"'
    elif fam == "firefox":
        return {"sec-ch-ua": '"Firefox";v="133"', "sec-ch-ua-mobile": "?0",
                "sec-ch-ua-platform": '"Windows"'}
    else:
        brand = f'"Google Chrome";v="{ver}"'
    return {"sec-ch-ua": f'{brand}, "Chromium";v="{ver}", "Not_A Brand";v="24"',
            "sec-ch-ua-mobile": "?0", "sec-ch-ua-platform": '"Windows"'}


def new_identity(mobile: bool = False) -> dict:
    """给新账号分配一套指纹。`mobile=True` 走移动端 UA 池。"""
    if mobile:
        ua = normalize_ua(random.choice(_UA_POOL_MOBILE))
    else:
        ua = normalize_ua(random.choice(_UA_POOL)[1])
    out = {"ua": ua, "impersonate": impersonate_for(ua), "cuid": _rand_cuid()}
    if not mobile:
        hints = build_client_hints(ua)
        out["sec_ch_ua"] = hints["sec-ch-ua"]
        out["sec_ch_ua_platform"] = hints["sec-ch-ua-platform"]
    return out


def _rand_cuid() -> str:
    import uuid

    return uuid.uuid4().hex[:16].upper()


def save_identity(db: Session, account_id: int, data: dict) -> Identity:
    row = db.scalars(select(Identity).where(
        Identity.account_id == account_id)).first()
    if row is None:
        row = Identity(account_id=account_id)
    for k in ("ua", "ua_mobile", "sec_ch_ua", "sec_ch_ua_platform",
              "impersonate", "cuid", "egress_ip_at_login"):
        if k in data:
            # ★ 存档时统一洗掉 HeadlessChrome:否则下次发请求就把无头自曝出去了
            setattr(row, k, normalize_ua(data[k]) if k.startswith("ua") else data[k])
    db.add(row)
    db.commit()
    return row


def load_identity(db: Session, account_id: int, mobile: bool = False) -> Identity:
    """取(没有就建)该账号的指纹存档。**不落库的是临时指纹,会漂**。"""
    row = db.scalars(select(Identity).where(
        Identity.account_id == account_id)).first()
    field = "ua_mobile" if mobile else "ua"
    if row is None:
        return save_identity(db, account_id, new_identity(mobile=mobile))
    if not getattr(row, field):
        # 桌面端已有、移动端还没有 → 只补 ua_mobile,**绝不覆盖桌面端 ua**
        # (否则下一次桌面请求就会带着 iPhone UA 出去,同源铁律当场破)
        data = new_identity(mobile=mobile)
        if mobile:
            row = save_identity(db, account_id, {"ua_mobile": data["ua"]})
        else:
            row = save_identity(db, account_id, data)
    return row


#: ★ 浏览器**导航**请求的 Accept(打开页面/采集抓详情)
_NAV_ACCEPT = ("text/html,application/xhtml+xml,application/xml;q=0.9,"
               "image/avif,image/webp,image/apng,*/*;q=0.8,"
               "application/signed-exchange;v=b3;q=0.7")
#: ★ AJAX / 接口请求的 Accept(发帖、点赞、关注这类 XHR)
_XHR_ACCEPT = "application/json, text/plain, */*"


def load_headers(db: Session, account_id: int, mobile: bool = False,
                 xhr: bool = False, referer: str = "") -> dict[str, str]:
    """★ 取该账号的请求头 —— 全部来自存档,**不硬编码**(P0-5)。

    `mobile=True` 取移动端 UA(微博 m.weibo.cn 专用)。
    `xhr=True` 走 AJAX 头集(发帖/点赞这类接口请求),否则走导航头集。

    ⚠️ 以前这里只发 3~5 个头(User-Agent + Accept-Language + sec-ch-ua)。
    浏览器实际发 12~15 个 —— **`sec-fetch-*` / `Accept` / `Accept-Encoding`
    缺一个就是"这是脚本"的强特征**。协议模式下没人替你补,必须自己发全:
    浏览器模式里这些由浏览器统一生成,而我们自己发请求时,少发一个就是自曝。
    """
    row = load_identity(db, account_id, mobile=mobile)
    ua = (row.ua_mobile if mobile else row.ua) or ""
    if not ua:
        row = save_identity(db, account_id, new_identity(mobile=mobile))
        ua = (row.ua_mobile if mobile else row.ua) or ""
    h = {
        "User-Agent": ua,
        "Accept": _XHR_ACCEPT if xhr else _NAV_ACCEPT,
        "Accept-Language": "zh-CN,zh;q=0.9",
        # ★ 只写 gzip/br 却不用能解压的客户端会拿到乱码;curl_cffi 与
        #   requests 都自带解压,写上是**必须的**(不写 = 告诉对方我是脚本)
        "Accept-Encoding": "gzip, deflate, br",
    }
    if not mobile and row.sec_ch_ua:
        # ★ client hints 必须与 UA 同源;移动端 Safari 不发 sec-ch-ua
        h["sec-ch-ua"] = row.sec_ch_ua
        h["sec-ch-ua-mobile"] = "?0"
        h["sec-ch-ua-platform"] = row.sec_ch_ua_platform or '"Windows"'
    if xhr:
        h["X-Requested-With"] = "XMLHttpRequest"
        h["sec-fetch-dest"] = "empty"
        h["sec-fetch-mode"] = "cors"
        h["sec-fetch-site"] = "same-origin"
    else:
        h["sec-fetch-dest"] = "document"
        h["sec-fetch-mode"] = "navigate"
        h["sec-fetch-site"] = "none"
        h["sec-fetch-user"] = "?1"
        h["Upgrade-Insecure-Requests"] = "1"
    if referer:
        h["Referer"] = referer
    return h
