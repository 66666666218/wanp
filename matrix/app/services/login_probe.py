# -*- coding: utf-8 -*-
"""登录态探针 —— **唯一实现**,彩排与每日体检共用。

为什么单独抽出来(2026-11-10):
  微博号掉登录很久没人发现,根因是**两处判据都没覆盖"登录态"这个维度**:
    · 彩排 L2 查 `container/getIndex` 的 `ok` —— 那是游客也能读的公开接口,
      掉登录照样返回 ok=1 和昵称,于是判绿;
    · 每日体检只找"账号异常/已被封禁"横幅 —— 掉登录时页面直接跳登录页,
      一个横幅都不命中,返回值是 None,语义却是"没发现问题"。
  两处都"没报错",于是都等于"没问题"。而这个号**从没发出过一条微博**,
  发帖时才以 `errno=100006`(请求非法)现形,养号每天还在喂动作。

判据只有一个标准:平台**明确回答**"你这份 cookie 登录了吗"。
  · 微博 `/api/config`   → `data.login`
  · 知乎 `/api/v4/me`    → 200 且带 id
  · 贴吧                 → 没有官方只读接口,返回 unknown(不猜)

返回值三态:`ok` / `lost` / `unknown`。
★ **`unknown` 永远不等于 `lost`**:网络抖动、接口改版、代理抽风都不许把好号
  判死 —— 这是旁路检查的底线,与盘链闸的 "unknown ≠ dead" 同一条纪律。
"""
from __future__ import annotations

from vendor._compat import get_logger

logger = get_logger(__name__)

OK, LOST, UNKNOWN = "ok", "lost", "unknown"


def login_state(acc, timeout: float = 20.0) -> tuple[str, str]:
    """返回 `(state, detail)`。state ∈ ok / lost / unknown。"""
    platform = getattr(acc, "platform", "")
    fn = {"weibo": _weibo, "zhihu": _zhihu}.get(platform)
    if fn is None:
        return UNKNOWN, f"{platform} 无登录态只读接口(不猜,交给动作验证)"
    try:
        return fn(acc, timeout)
    except Exception as exc:  # noqa: BLE001 - 探测异常一律 unknown,不判死
        return UNKNOWN, f"探测异常:{type(exc).__name__}: {str(exc)[:100]}"


def _hdrs(acc, referer: str) -> tuple[dict, object]:
    """取该号的 UA 与代理(不硬编码 UA,指纹必须与发帖一致)。"""
    from app.adapters.base import get_adapter

    ctx = get_adapter(acc.platform).ctx(acc, mobile=True)
    return ({"User-Agent": ctx.ua, "Referer": referer,
             "Accept": "application/json"}, ctx.proxies)


def _weibo(acc, timeout: float) -> tuple[str, str]:
    """微博登录态 —— 必须查 **weibo.com 域**,不能查 m.weibo.cn。

    ★ 这是 2026-11-10 一整轮的教训。`m.weibo.cn/api/config` 认不出
      `weibo.com` 域导出的 cookie:扫码登录、发帖都成功之后,它照样回
      `login=false`。两个域不同步,拿移动域的判据去判桌面域的会话,
      必然得出错误结论 —— 我据此把一个好好的号判成"已掉线"两次。

    正确判据:`https://weibo.com/ajax/profile/info?uid=<uid>`
      · 未登录 → `{"ok":-100,"url":"https://weibo.com/login.php…"}`(明确)
      · 已登录 → `{"ok":1,"data":{"user":{…}}}`

    顺带解释清了 100006:旧 adapter 打的是 m.weibo.cn 的 update 接口,
    用 weibo.com 的 cookie 去调移动域接口 = 未登录发帖 = 请求非法。
    """
    import requests

    from app.infra.credentials import credential_of

    ck = credential_of(acc, "sub") or ""
    if not ck:
        return LOST, "没有 SUB cookie"
    uid = str(getattr(acc, "platform_uid", "") or "").strip()
    if not uid:
        return UNKNOWN, "没有 platform_uid,无法定位本人资料页(不判死)"
    headers, proxies = _hdrs(acc, "https://weibo.com/")
    headers["Cookie"] = ck
    r = requests.get("https://weibo.com/ajax/profile/info",
                     params={"uid": uid}, headers=headers,
                     proxies=proxies, timeout=timeout)
    try:
        d = r.json()
    except ValueError:
        return UNKNOWN, f"HTTP {r.status_code} 返回非 JSON(疑挑战页)—— 不判死"
    code = d.get("ok")
    if code == -100:
        return LOST, "平台要求重新登录(ok=-100)—— 会话已掉线"
    if code == 1:
        user = (d.get("data") or {}).get("user") or {}
        return OK, f"uid={user.get('id') or uid}"
    return UNKNOWN, f"HTTP {r.status_code} ok={code} —— 不可判定,不判死"


def _read_block_kind_of(acc) -> str:
    """这个号**已知的**读侧限制类型（`imfrozen` / 空串）。零网络。

    ★ 探针是纯旁路，不该为了判一句话再打一个读请求 —— 知乎读侧被打的时候
      "每探一次就是一次负面互动"（与 `unhuman_until` 同一条纪律）。
      类型只在 `tools/zhihu_unhuman.py --get` 那种人主动跑的场景里写事件，
      这里只读台账。
    """
    try:
        from app.db.database import get_session_factory
        from app.services.account_hub import AccountHub

        aid = int(getattr(acc, "id", 0) or 0)
        if not aid:
            return ""
        db = get_session_factory()()
        try:
            return AccountHub(db).read_block_kind(aid)
        finally:
            db.close()
    except Exception:  # noqa: BLE001 - 台账读不到不许拖崩探针
        return ""


def _zhihu(acc, timeout: float) -> tuple[str, str]:
    """★ 2026-11-25：从裸 `requests` 改成 `request_via`。

    原实现用裸 requests 走该号代理打 `/api/v4/me`，实测**必然**拿到
    `ConnectionError: ConnectionResetError(10054)` —— 知乎 WAF 看 TLS 指纹，
    裸 requests 的 JA3 与存档里那个 Chrome 对不上，连接在握手后被直接 RST。
    后果不是"报错"那么轻：`login_state` 恒返回 `unknown`，而 `unknown` 按纪律
    永不等于 `lost`，于是**登录态检查整条链路形同虚设** —— 号真掉线了也发现不了，
    预检每次只多打一个被 RST 的请求。

    `request_via` 是仓库里唯一的出口收口（curl_cffi 指纹 + jar + 该号代理），
    与发帖/采集走同一条路，验出来的结论才是"这个号"的结论。
    """
    from app.infra.credentials import credential_of
    from app.infra.http import request_via

    ck = credential_of(acc, "cookie") or ""
    if not ck:
        return LOST, "没有 cookie"
    try:
        from app.adapters.zhihu import ZhihuAdapter

        ctx = ZhihuAdapter.ctx(acc, xhr=True)
        r = request_via(ctx, "GET", "https://www.zhihu.com/api/v4/me",
                        cookie=ck, timeout=timeout,
                        headers={"Referer": "https://www.zhihu.com/"})
    except Exception as exc:  # noqa: BLE001 - 网络异常不判死
        return UNKNOWN, f"探测异常:{type(exc).__name__}: {str(exc)[:80]}"
    if r.status_code in (401, 403):
        # ★ 状态码本身不够:代理/网关抽风、挑战页也会是 401/403。只有正文像
        #   知乎自己的 JSON 时,才把它当作"确定没登录"。
        try:
            j = r.json()
        except ValueError:
            return UNKNOWN, f"HTTP {r.status_code} 非 JSON(疑网关/挑战页)—— 不判死"
        if isinstance(j, dict) and (j.get("error") or j.get("id") is None):
            err = (j.get("error") or {}) if isinstance(j, dict) else {}
            # ★ unhuman 挑战也是 403 + JSON，但它说的是"读侧被拦"，
            #   不是"cookie 失效" —— 判 LOST 会把发帖一起停掉（Gate 只认 healthy
            #   之外的都不发）。这条必须留在 unknown 侧。
            if "unhuman" in str(err).lower() or "unhuman" in str(r.text or "").lower():
                return UNKNOWN, "读侧被 unhuman 挑战(cookie 未必失效)—— 不判死"
            # ★ 2026-11-30：`imfrozen`（异常流量）期间 `/api/v4/me` 回的是
            #   **401**（不是 403 unhuman），正文里也没有 unhuman 字样 ——
            #   于是同一个"读侧被冻"被认成"cookie 失效"，彩排 L2 直接 BAD。
            #   现场代价：人去重扫码换 cookie，而写侧一直好好的（实测
            #   `zhihu_unhuman.py --get` 里 captcha_appeal 仍 200，证明凭据有效）。
            #   判据用账号上已记的限制类型，零网络成本；没记过就仍按 LOST 处理
            #   —— 宁可这次判得保守，也不许把"没记类型"当成"一定是被冻"。
            if _read_block_kind_of(acc) == "imfrozen":
                return UNKNOWN, "读侧 imfrozen(异常流量),cookie 未必失效 —— 不判死"
            return LOST, f"HTTP {r.status_code} —— 未登录或 cookie 失效"
        return UNKNOWN, f"HTTP {r.status_code} 响应不可判定 —— 不判死"
    try:
        j = r.json()
    except ValueError:
        return UNKNOWN, f"HTTP {r.status_code} 返回非 JSON(可能撞验证页)"
    if j.get("id") or j.get("url_token"):
        return OK, f"uid={j.get('url_token') or j.get('id')}"
    return UNKNOWN, f"HTTP {r.status_code} 无身份字段但状态正常 —— 不判死"
