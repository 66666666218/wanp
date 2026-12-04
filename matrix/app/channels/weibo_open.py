# -*- coding: utf-8 -*-
"""微博开放平台通道(`open.weibo.com`)。

## 为什么微博是第一个
四家平台里只有微博**个人实名就能入驻**,普通权限默认含基础发布 —— 公众号/B站/
小红书都要企业主体(见 `docs/官方接口版方案.md`)。所以这条是**今天就能开始排队**
的一条(应用文案审核 30 个工作日,不先排就得等)。

## 与 `adapters/weibo.py` 的区别
| | adapters(协议路) | 本模块(开放接口) |
|---|---|---|
| 鉴权 | cookie + `X-XSRF-TOKEN` | `access_token`(OAuth2) |
| 端点 | `m.weibo.cn/api/...` | `api.weibo.com/2/...` |
| 出口 | 一号一代理 | 固定出口(开放平台可配 IP 白名单) |
| 合规 | 官方公告点名禁止 | 官方支持 |

★ 微博官方公告明确:非法调用开放平台接口、**微博各端私有业务接口**,
将终止开发者资格并冻结应用。这两条路**不能混用同一个应用**。

## 会失败在哪(先说清,别被日志带偏)
1. **token 7 天过期**,且多数应用拿不到 refresh_token ⇒ 只能重新走授权页。
   所以 `token_expired` 一律 `needs_human=True` —— 这不是代码能自愈的错。
2. **接口权限是申请制**。没批下来的 Scope 会回权限错误码,不是 token 问题,
   也不是代码问题(和公众号 48001 同一种误导)。
3. **内容审核**是异步的:发布返回 `id` 只代表"收下了"。
"""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass

from app.channels.base import Channel, PublishResult, register
from vendor._compat import get_logger

logger = get_logger(__name__)

#: OpenAPI v2 根地址。注意是 `api.weibo.com/2`,不是 `m.weibo.cn`
API = "https://api.weibo.com/2"
OAUTH_AUTHORIZE = "https://api.weibo.com/oauth2/authorize"
OAUTH_TOKEN = "https://api.weibo.com/oauth2/access_token"

#: 凭据表里的 kind。token 是 JSON,存 `credentials.encrypted_blob`
TOKEN_KIND = "open_token"

#: 微博正文上限(2000 字,按 Unicode 字符计)。超了服务端直接报错,
#: 本地先截断,省一次必然失败的请求
STATUS_MAX = 2000

#: 评论上限(140 字)。顶帖话术只有十来个字,这里只是兜底防呆
COMMENT_MAX = 140

#: 提前多久算过期(秒)。留 5 分钟,避免"取出来时没过期、用的时候过期"
TOKEN_SKEW = 300

#: 错误码 → 结构化类型。
#: ⚠️ **只放能确认语义的码**,其余一律 `unknown` 并把 `error_code`/`error`
#:    原文带出去 —— 硬塞进一个猜的类型,会让排查方向整个跑偏(第 7 轮教训)。
#:    标注 `[?]` 的是社区资料里的码,**第一次跑通真号时校准一遍**。
ERROR_MAP: dict[str, str] = {
    "21332": "token_expired",   # access_token 无效
    "21315": "token_expired",   # [?] 历史版本用的过期码
    "21327": "token_expired",   # [?] token 过期
    "21314": "token_expired",   # [?] token 过期
    "10023": "rate_limited",    # [?] 请求过于频繁
    "20003": "no_such_user",    # [?] 用户不存在
    "20101": "not_found",       # [?] 微博不存在(巡检用)
}

#: 这些错误**人类才能解**:重新授权 / 申请权限。重试一百次也一样
HUMAN_ERRORS = {"token_expired", "no_token", "permission_denied"}


@dataclass
class TokenBundle:
    """一个账号的 OAuth2 凭据。"""
    access_token: str = ""
    uid: str = ""
    #: 绝对时间戳(秒)。0 = 不知道(旧数据),按"没过期"处理,
    #: 让第一次请求去撞真实结果 —— 猜一个过期时间比不猜更糟
    expires_at: float = 0.0

    def expired(self, skew: int = TOKEN_SKEW) -> bool:
        if not self.expires_at:
            return False
        return time.time() >= (self.expires_at - skew)


# ---------------------------------------------------------------- 凭据存取

def load_token(account) -> TokenBundle:
    """从加密凭据表读 token。读不到返回空 bundle(不是异常)。"""
    from app.infra.credentials import credential_of

    raw = credential_of(account, TOKEN_KIND)
    if not raw:
        return TokenBundle()
    try:
        return TokenBundle(**json.loads(raw))
    except (ValueError, TypeError):
        logger.warning("账号 %s 的 open_token 解析失败,按无 token 处理",
                       getattr(account, "id", "?"))
        return TokenBundle()


def save_token(db, account_id: int, bundle: TokenBundle) -> None:
    from app.infra.credentials import set_credential

    set_credential(db, account_id, TOKEN_KIND,
                   json.dumps(asdict(bundle), ensure_ascii=False))


# ---------------------------------------------------------------- OAuth2

def build_auth_url(app_key: str, redirect_uri: str) -> str:
    """浏览器里打开它,授权后跳回 `redirect_uri?code=...`。"""
    from urllib.parse import quote

    return (f"{OAUTH_AUTHORIZE}?client_id={quote(app_key)}"
            f"&redirect_uri={quote(redirect_uri, safe='')}&response_type=code")


def exchange_code(app_key: str, app_secret: str, redirect_uri: str,
                  code: str) -> TokenBundle:
    """用授权码换 token。失败抛 `RuntimeError`(带脱敏后的原文)。"""
    r = _request("POST", OAUTH_TOKEN, {
        "client_id": app_key, "client_secret": app_secret,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri, "code": code,
    }, absolute=True)
    try:
        data = r.json() or {}
    except ValueError:
        raise RuntimeError(f"换 token 响应非 JSON: {_brief(r)}") from None
    if not data.get("access_token"):
        # 这里**绝不能**把 client_secret / code 打进日志
        raise RuntimeError(f"换 token 失败: {_brief(r)}")
    uid = str(data.get("uid") or "")
    ttl = int(data.get("expires_in") or 0)
    return TokenBundle(access_token=data["access_token"], uid=uid,
                       expires_at=(time.time() + ttl) if ttl else 0.0)


# ---------------------------------------------------------------- HTTP

def _request(method: str, path: str, params: dict, timeout: int = 20,
             absolute: bool = False):
    """唯一出口。测试直接 patch 它,不用管 RequestContext。

    ★ 走 `request_via` 而不是裸 requests: 保持"所有出网都过同一层"的约定
      (重试/熔断/日志都在那儿)。官方接口不需要指纹,但需要**可观测**。
    """
    from app.infra.egress import request_context
    from app.infra.http import request_via

    ctx = request_context(None)
    url = path if absolute else (API + path)
    headers = {"Accept": "application/json"}
    if method.upper() == "POST":
        # 微博 oauth2/access_token 只认表单
        return request_via(ctx, "POST", url, cookie="", headers=headers,
                           timeout=timeout, data=params)
    return request_via(ctx, method, url, cookie="", headers=headers,
                       timeout=timeout, params=params)


def _brief(r) -> str:
    """截断响应体用于日志。**顺带抹掉凭据** —— 微博报错会把请求参数回显在
    `request` 字段里,原样记日志等于把 token 写进磁盘。

    ★ 必须按 `key=VALUE` 整段替换,不能只替换 key:只换 key 会留下
      `access_token=***=REALSECRET` 这种半截,看着像脱敏了其实没脱。
    """
    import re

    body = (getattr(r, "text", "") or "")[:200]
    # `\b` 保证不会误伤 `error_code=`(下划线是词字符,那里没有词边界)
    body = re.sub(r"\b(access_token|refresh_token|client_secret|code)=[^&\s\"']+",
                  r"\1=***", body)
    return f"HTTP {getattr(r, 'status_code', '?')} {body}"


def _classify(data: dict) -> str:
    code = str(data.get("error_code") or "")
    return ERROR_MAP.get(code, "unknown")


# ---------------------------------------------------------------- 通道

@register
class WeiboOpenChannel(Channel):
    platform = "weibo"

    #: 微博开放接口**没有草稿能力** —— 要么发出去,要么不发。
    #: 所以这个平台没有"降级到草稿"这条路:接口权限没批就发不了,
    #: 不存在"先生成草稿等人工点"的中间形态。
    can_publish = True
    can_draft = False
    #: 评论(顶帖)有独立接口 `comments/create.json`。普通权限里评论通常是
    #: **单独一项**,没批下来会回权限错误码 —— 那种情况按 `unknown` 带原文出去,
    #: 不许猜成"账号被限流"。
    can_comment = True

    def publish(self, account, title: str, body: str,
                url: str = "") -> PublishResult:
        tok = load_token(account)
        if not tok.access_token:
            logger.warning("账号 %s 没有微博开放接口 token —— 需走一次授权页",
                           getattr(account, "id", "?"))
            return PublishResult(ok=False, error="no_token", needs_human=True)
        if tok.expired():
            logger.warning("账号 %s 的微博 token 已过期(多数应用无 refresh)",
                           getattr(account, "id", "?"))
            return PublishResult(ok=False, error="token_expired",
                                 needs_human=True)

        text = _compose(title, body, url)
        if not text:
            return PublishResult(ok=False, error="empty_content")

        if url:
            # `statuses/share` 是**官方带链发布**接口。文档要求 `status` 与
            # `url` 都传;社区实践里"status 必须包含 url"说法不一 ——
            # 所以这里两者都满足(正文末尾附链 + 独立 url 参数),
            # 不用一种说法去赌另一种。
            path, params = "/statuses/share.json", {"status": text, "url": url}
        else:
            path, params = "/statuses/update.json", {"status": text}
        params["access_token"] = tok.access_token

        try:
            r = _request("POST", path, params)
        except Exception as exc:  # noqa: BLE001
            logger.warning("微博开放接口请求异常: %s", type(exc).__name__)
            return PublishResult(ok=False, error="network")

        data = _json_or_empty(r)
        if data.get("error_code"):
            kind = _classify(data)
            logger.warning("微博开放接口拒绝(%s/%s): %s", kind,
                           data.get("error_code"), _brief(r))
            return PublishResult(ok=False, error=kind,
                                 needs_human=kind in HUMAN_ERRORS)

        # ★ 成功判据看业务字段,不看状态码:这套接口出错也回 200
        mid = str(data.get("idstr") or data.get("id") or "")
        if not mid:
            logger.warning("微博开放接口响应无 id,判失败: %s", _brief(r))
            return PublishResult(ok=False, error="unknown")

        logger.info("微博开放接口发布成功 mid=%s 带链=%s", mid, bool(url))
        return PublishResult(ok=True, tid=mid,
                             url=f"https://m.weibo.cn/detail/{mid}")

    # ---------------- 评论(顶帖) ----------------

    def comment(self, account, post_id: str, text: str) -> PublishResult:
        """在自己发的微博下回一条。

        ★ `id` 必须是**数字 long mid**。微博开放接口的写路径不接受 `mblogid`
          (`Qyj0ifs0m` 这种短码),传了只回一个语义模糊的错,排查时最容易被
          当成"权限没批"。所以这里**发请求前就挡掉**,不浪费一次调用。
        """
        tok = load_token(account)
        if not tok.access_token:
            return PublishResult(ok=False, error="no_token", needs_human=True)
        if tok.expired():
            return PublishResult(ok=False, error="token_expired",
                                 needs_human=True)

        mid = (post_id or "").strip().rsplit("/", 1)[-1]
        if not mid.isdigit():
            # 不是账号的错,也没法靠重试变好 —— `needs_human` 让调用方
            # 放弃这条帖子的顶帖,但不动状态机
            logger.warning("微博评论拒发:目标 %r 不是数字 mid", post_id[:40])
            return PublishResult(ok=False, needs_human=True,
                                 error=f"bad_target:微博写接口只认数字 mid({mid[:24]})")

        body = (text or "").strip()
        if not body:
            return PublishResult(ok=False, error="empty_content")
        if len(body) > COMMENT_MAX:
            body = body[:COMMENT_MAX - 1] + "…"

        try:
            r = _request("POST", "/comments/create.json", {
                "id": mid, "comment": body, "access_token": tok.access_token})
        except Exception as exc:  # noqa: BLE001
            logger.warning("微博评论请求异常: %s", type(exc).__name__)
            return PublishResult(ok=False, error="network")

        data = _json_or_empty(r)
        if data.get("error_code"):
            kind = _classify(data)
            logger.warning("微博评论被拒(%s/%s): %s", kind,
                           data.get("error_code"), _brief(r))
            return PublishResult(ok=False, error=kind,
                                 needs_human=kind in HUMAN_ERRORS)
        # ★ 成功判据看业务字段:评论成功回的是**评论对象**(有 id/text),
        #   不是 `{"ok":1}`。只看状态码会把 403 的 HTML 页也记成成功
        cid = str(data.get("id") or "")
        if not cid:
            logger.warning("微博评论响应无 id,判失败: %s", _brief(r))
            return PublishResult(ok=False, error="unknown")
        logger.info("微博开放接口评论成功 mid=%s cid=%s", mid, cid)
        return PublishResult(ok=True, tid=cid,
                             url=f"https://m.weibo.cn/detail/{mid}")

    # ---------------- 巡检 ----------------

    def check_alive(self, account, post_id: str) -> tuple[bool, str]:
        tok = load_token(account)
        if not tok.access_token:
            return True, "probe_failed"
        try:
            r = _request("GET", "/statuses/show.json",
                         {"id": post_id, "access_token": tok.access_token})
        except Exception:  # noqa: BLE001
            return True, "probe_failed"

        data = _json_or_empty(r)
        if data.get("error_code"):
            kind = _classify(data)
            if kind == "not_found":
                return False, "deleted"
            # ★ 限流/token 过期**不许判死** —— 误判会触发补发,补发才真浪费额度
            return True, "probe_failed"
        if data.get("id") or data.get("idstr"):
            return True, ""
        return True, "probe_failed"

    # ---------------- 身份 ----------------

    def whoami(self, account) -> dict:
        tok = load_token(account)
        if not tok.access_token:
            return {"ok": False, "uid": "", "name": "", "why": "无 token"}
        try:
            r = _request("GET", "/account/get_uid.json",
                         {"access_token": tok.access_token})
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "uid": "", "name": "",
                    "why": f"请求异常 {type(exc).__name__}"}
        data = _json_or_empty(r)
        uid = str(data.get("uid") or "")
        if not uid:
            return {"ok": False, "uid": "", "name": "",
                    "why": f"取 uid 失败 {_brief(r)}"}
        if tok.uid and tok.uid != uid:
            # 这是真要命的场景:token 被另一个号的授权覆盖了
            return {"ok": False, "uid": uid, "name": "",
                    "why": f"token 归属 {uid} 与台账 {tok.uid} 不一致"}
        return {"ok": True, "uid": uid, "name": "", "why": ""}


# ---------------------------------------------------------------- 工具

def _json_or_empty(r) -> dict:
    try:
        data = r.json()
    except Exception:  # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


def _compose(title: str, body: str, url: str) -> str:
    """拼正文。

    ★ 链接**只加一次**:`statuses/share` 已经带了 `url` 参数,如果调用方还把
      链接拼进了 body,会出现两条一模一样的链接 —— 那是明显的机器特征,
      而且微博会把它当重复内容处理。
    """
    parts = [p.strip() for p in (title, body) if p and p.strip()]
    text = "\n\n".join(parts)
    if url and url not in text:
        text = (text + "\n" + url).strip() if text else url
    if len(text) > STATUS_MAX:
        logger.warning("正文 %d 字超微博上限 %d,已截断", len(text), STATUS_MAX)
        text = text[:STATUS_MAX - 1] + "…"
    return text
