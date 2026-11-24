"""mp 登录态续期 —— switchacct（有权限时）+ 主动扫码（没权限时）。

## 2026-10-27 实盘修正（重要）

旧结论“cookie 滚动续签就能一直在线”**不成立**：
- 服务端确实会在每次已登录请求时重发 `slave_sid/data_ticket`，并把 **客户端 cookie**
  的 `Expires` 重签到 now+4d；
- 但**服务端会话本身**没有跟着延长。实测号 4/5：
  登录 10-22 22:45 → keepalive 每 4h 成功到 10-26 20:48 →
  10-27 00:00 起 `ret=200003 invalid session`。失效点正好是**登录后第 4 天**。
- 所以判断“还能活多久”不能看 `会话剩余 4.0 天`（那是客户端 jar 的 Expires），
  必须看 `last_login_time`（服务端返回的登录时间）。

## 真正能续期的两条路

1. **switchacct**：登录时手机上勾选「登录后，免扫码切换…」→ `permit=1`
   → 每天 `switch` 一次，服务端重新签发会话，`last_login_time` 会被刷新。
   有权限时全自动，无需扫码。
2. **重新扫码**：`permit=0` 时 WeChat 没有提供任何服务端续期接口，
   只能重新扫码。本模块的 `qr_renew()` 会：
   - headless 生成二维码 → 存 `outputs/mprenew_<id>.png`；
   - 在用户的桌面会话里把图片弹出来（计划任务以交互用户运行）；
   - 同时给飞书/ServerChan 发一条带本地路径的提醒；
   - 等待扫码（默认 300 秒），成功后加密落库。
   这样至少不用手工敲 `mplogin`，也不会等号死了才发现。

## 其他

- `acct_info()` 读账号列表（顺便拿 username / permit / 服务端登录时间）
- `switch_account()` 真正走 switch 续期（仅在 permit=1 时调用）
- `renew()` 编排：列表 → 必要时 switch → 首页/编辑器保活 → 汇总结果
- `qr_renew()` / `needs_qr_renew()` 主动扫码续期（permit=0 的主路径）
会话落库仍由调用方（main.py / 调度器）决定，保持存储层单一职责。
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from core.filelock import try_lock
from core.log import log as _log
from publishers import mp_session, mp_store
from publishers.mp_draft import _fingerprint
from publishers.mp_session import MP, MPAccount, _cookies_to_dict, _safe_json, cookiejar_from_dict, session_from

SWITCH_URL = MP + "/cgi-bin/switchacct"
# 201501 = 未授权使用切换账号能力（permit=0 时服务端固定返回）
RET_NO_SWITCH_PERMIT = 201501


@dataclass
class AcctInfo:
    """switchacct?action=get_acct_list 里我们关心的字段。"""

    username: str = ""
    nickname: str = ""
    bizuin: str = ""
    is_admin: bool = False
    permit: bool = False
    last_login_ts: float = 0.0
    #: get_acct_list 里可见的账号数（公众号 + 服务号 + 小程序 + 微信商品）
    #: ★ 微信侧规则：扫码微信绑定 ≥2 个账号才会出现「免扫码切换」，
    #:   否则 permit 永远是 0（易微信官方指南、号续实测都一致）。
    visible_accounts: int = 0
    visible_wxa: int = 0
    visible_service: int = 0
    visible_products: int = 0
    #: 可见的公众号/小程序名称（只用于诊断展示，不含任何密钥）
    account_names: list[str] = field(default_factory=list)
    wxa_names: list[str] = field(default_factory=list)
    #: 可见的公众号明细（username/nickname/bizuin/是否管理员/登录时间）。
    #: ★ 一次扫码后能否"顺带接管"其它号，就看这里有没有多个公众号。
    accounts: list[dict] = field(default_factory=list)
    ret: int = 0
    err_msg: str = ""

    @property
    def total_bound(self) -> int:
        return (self.visible_accounts + self.visible_wxa
                + self.visible_service + self.visible_products)

    @property
    def last_login_age_h(self) -> float | None:
        if not self.last_login_ts:
            return None
        return max(0.0, (time.time() - self.last_login_ts) / 3600.0)


@dataclass
class RenewResult:
    """一次续期的结果。字段够 CLI 打印和告警判断用，不做业务决策。"""

    ok: bool = False
    text: str = ""
    #: 结构化原因码：ok/dead/network/token/not_permitted/no_fingerprint/
    #: already_renewed_today/home_sync_failed/switch_failed/suspended/busy
    reason: str = "ok"
    changed: bool = False          # cookie/token 是否有更新（决定是否落库）
    write_ok: bool = False         # 能否打开编辑器（写权限）
    permit: bool = False           # 服务端是否允许 switchacct 续期
    switched: bool = False         # 本次是否真的做了 switch
    username: str = ""
    last_login_age_h: float | None = None
    #: 服务端 last_login_time 的原始时间戳（续期流水/寿命学习用）
    last_login_ts: float = 0.0
    #: 本次探测的服务端返回码（0/200003/201501...）
    ret: int = 0
    #: 客户端 cookie jar 里的 Expires 剩余天数（**不代表服务端会话还能活多久**）
    days_left: float | None = None
    #: 按保守寿命（观测下限）算出的真实剩余天数 —— 弹码/告警用这个
    login_days_left: float | None = None
    #: 按配置上限（MP_SESSION_DAYS，默认 4 天）算出的剩余天数 —— 仅展示
    theory_days_left: float | None = None
    notes: list[str] = field(default_factory=list)


def acct_info(acct: MPAccount, s=None, token: str = "") -> AcctInfo:
    """读该登录态下的公众号列表 + 切换权限 + 服务端最近登录时间。

    失败（会话失效/网络错误）时返回 `ret != 0` 的 AcctInfo，不抛异常 ——
    续期是定时任务，单号失败不能中断整批。
    """
    s = s or session_from(acct)
    if not token:
        token = mp_session.fetch_root_token(s) or acct.token
    info = AcctInfo()
    try:
        r = s.get(SWITCH_URL, params={
            "action": "get_acct_list",
            "fingerprint": _fingerprint(acct),
            "token": token,
            "lang": "zh_CN",
            "f": "json",
            "ajax": "1",
        }, timeout=25)
        j = _safe_json(r.text) or {}
    except Exception as e:  # noqa: BLE001 - 网络错误不抛出
        info.ret = -1
        info.err_msg = f"{type(e).__name__}: {e}"
        return info

    base = j.get("base_resp") or {}
    info.ret = int(base.get("ret") or 0)
    info.err_msg = str(base.get("err_msg") or "")
    ctx = j.get("scan_login_ctx") or {}
    info.permit = str(ctx.get("account_switch_permit") or "0") == "1"
    items = ((j.get("biz_list") or {}).get("list") or [])
    info.visible_accounts = len(items)
    info.visible_wxa = len((j.get("wxa_list") or {}).get("list") or [])
    info.visible_service = len((j.get("service_biz_list") or {}).get("list") or [])
    info.visible_products = len((j.get("wxproduct_list") or {}).get("list") or [])
    info.account_names = [str(x.get("nickname") or x.get("username") or "")
                          for x in items if (x.get("nickname") or x.get("username"))]
    info.accounts = [{
        "username": str(x.get("username") or ""),
        "nickname": str(x.get("nickname") or ""),
        "bizuin": str(x.get("bizuin") or ""),
        "is_admin": bool(x.get("is_admin")),
        "last_login_ts": float(x.get("last_login_time") or 0),
    } for x in items]
    info.wxa_names = [str(x.get("nickname") or x.get("username") or "")
                      for x in ((j.get("wxa_list") or {}).get("list") or [])
                      if (x.get("nickname") or x.get("username"))]
    # 优先挑与本条登录态 bizuin 一致的那个；只有一个时直接用。
    pick = None
    for x in items:
        if str(x.get("bizuin") or "") == str(acct.bizuin or ""):
            pick = x
            break
    if pick is None and len(items) == 1:
        pick = items[0]
    if pick:
        info.username = str(pick.get("username") or "")
        info.nickname = str(pick.get("nickname") or "")
        info.bizuin = str(pick.get("bizuin") or "")
        info.is_admin = bool(pick.get("is_admin"))
        info.last_login_ts = float(pick.get("last_login_time") or 0)
    return info


def permit_hint(info: AcctInfo) -> str:
    """解释 permit 为什么是 0，并给出唯一可执行的解法。

    ★ 依据（2026-10-27 核对）：
      - 号续 10 个在用号全部 permit=1，它的 renew-logs 里 27 次 switch 全部成功；
      - 它的账号 `wxa_list` 有 2 个小程序；本项目账号 `wxa_list=0`、permit=0；
      - 易微信官方指南写明：扫码微信必须绑定 ≥2 个公众号/服务号/小程序，
        微信确认页才会出现「登录后，免扫码切换…」；只绑 1 个则永远没有该选项。
      ⇒ permit 不是指纹、不是 cookie 格式、也不是代码问题，是**登录微信的绑定数量**。
    """
    if info.permit:
        return "permit=1：可自动 switch 续期"
    detail = (f"公众号 {info.visible_accounts} / 服务号 {info.visible_service} / "
              f"小程序 {info.visible_wxa} / 商品 {info.visible_products}")
    names = []
    if info.account_names:
        names.append("公众号: " + "、".join(info.account_names[:3]))
    if info.wxa_names:
        names.append("小程序: " + "、".join(info.wxa_names[:3]))
    if names:
        detail += f"（{'；'.join(names)}）"
    if info.total_bound <= 1:
        return (f"permit=0：该登录微信只可见 {info.total_bound} 个账号（{detail}）。"
                f"微信要求扫码微信绑定≥2 个账号（公众号/服务号/小程序任意组合）"
                f"才会出现「免扫码切换」。最便宜的解法：用这个微信扫码申请"
                f"「小程序测试号」（免费，会带 1 个小程序 + 1 个小游戏测试号），"
                f"https://developers.weixin.qq.com/miniprogram/dev/devtools/sandbox.html"
                f"，然后再扫公众号并勾选。")
    return (f"permit=0：该微信可见 {info.total_bound} 个账号（{detail}），"
            f"但登录时未勾选「免扫码切换」；请重新扫码并勾选。")


def _post_switch(s, token: str, username: str, fingerprint: str
                 ) -> tuple[int, str]:
    """底层 POST switchacct?action=switch。返回 (ret, err_msg)。"""
    if not username:
        return -1, "账号列表里没有 username"
    try:
        r = s.post(SWITCH_URL, params={"action": "switch"}, data={
            "f": "json",
            "username": username,
            "fingerprint": fingerprint,
            "token": token,
            "lang": "zh_CN",
            "ajax": "1",
        }, timeout=30)
        j = _safe_json(r.text) or {}
    except Exception as e:  # noqa: BLE001
        return -1, f"网络错误: {type(e).__name__}: {e}"
    base = j.get("base_resp") or {}
    return int(base.get("ret") or 0), str(base.get("err_msg") or "")


def _home_sync(s, token: str) -> tuple[bool, str]:
    """switch 后必须 GET home 同步会话（号续的 fetchMpHomeAfterRenew）。

    号续实测 home 返回 302 视为成功；如果落到登录页/请重新登录，
    记 `home_sync_failed`，本次续期不算成功。
    """
    try:
        r = s.get(MP + "/cgi-bin/home",
                  params={"t": "home/index", "lang": "zh_CN", "token": token},
                  timeout=20)
    except Exception as e:  # noqa: BLE001
        return False, f"网络错误: {type(e).__name__}: {e}"
    if r.status_code not in (200, 302):
        return False, f"HTTP {r.status_code}"
    body = (r.text or "")[:4000]
    if mp_session._looks_logged_out(body) or "请重新登录" in body:
        return False, "home 落到登录页"
    return True, f"home HTTP {r.status_code}"


def switch_account_ex(acct: MPAccount, info: AcctInfo, s=None, token: str = ""
                      ) -> tuple[bool, bool, str]:
    """switch + home 同步。返回 (是否已 switch, home 是否成功, 说明)。

    ★ switch 成功但 home 失败时，也返回 switched=True —— 新 cookie 必须落库，
      但本次续期按失败处理（号续的 `home_sync_failed` 口径）。
    """
    if not info.username:
        return False, False, "账号列表里没有 username，无法切换续期"
    s = s or session_from(acct)
    if not token:
        token = mp_session.fetch_root_token(s) or acct.token
    ret, err = _post_switch(s, token, info.username, _fingerprint(acct))
    if ret != 0:
        if ret == RET_NO_SWITCH_PERMIT:
            return False, False, "该号没有切换续期权限(201501)，只能到期前重新扫码"
        return False, False, f"switch 失败 ret={ret}" + (f" {err}" if err else "")

    acct.cookies = _cookies_to_dict(s)
    # ★ 关键：清掉 jar 里登录时的无域名旧 cookie，只留 switch 下发的新值。
    #   否则下一次请求会同时带新旧 slave_sid，服务端取旧的 → 200003。
    #   只对真正的 RequestsCookieJar 做；测试里的假 session 跳过。
    if hasattr(s.cookies, "set_cookie"):
        s.cookies.clear()
        s.cookies.update(cookiejar_from_dict(acct.cookies))
    acct.updated_at = time.time()
    home_ok, home_msg = _home_sync(s, token)
    if not home_ok:
        return True, False, f"home_sync_failed: {home_msg}"
    return True, True, "switch 续期成功（服务端已重签 slave 会话）"


def switch_account(acct: MPAccount, info: AcctInfo, s=None, token: str = "") -> tuple[bool, str]:
    """兼容旧调用：switch 成功且 home 同步成功才算成功。"""
    switched, home_ok, msg = switch_account_ex(acct, info, s=s, token=token)
    return (switched and home_ok, msg)


@dataclass
class AdoptResult:
    bizuin: str = ""
    nickname: str = ""
    username: str = ""
    ok: bool = False
    saved_id: int = 0
    verify: str = ""


def adopt_visible_accounts(acct: MPAccount, *, dry_run: bool = True,
                           verify: bool = True
                           ) -> tuple[bool, list[AdoptResult], str]:
    """一次 permit=1 登录后，把该登录上下文可见的公众号逐个 switch 并落库。

    ★ 这是"只允许扫一次"场景下**唯一可能覆盖多个号**的办法，前提是同一个扫码
      微信确实绑定了多个公众号（`get_acct_list` 的 `biz_list` 有多项）。
      只绑 1 个号时，这里最多只能接管 1 个，代码无法凭空变出第二个。
    ★ 实验性：跨号 switch 后服务端是否保留上一个号的会话，微信没有公开承诺。
      `verify=True` 会对每个落库的 cookie 再探测一次，失效的会明确标出来，
      未通过的号不会被视为"已接管"。
    """
    s = session_from(acct)
    token, _ = mp_session.refresh_token(acct, s)
    if not token:
        return False, [], "根目录页拿不到 token，登录态可能已失效"
    info = acct_info(acct, s=s, token=token)
    if info.ret != 0:
        return False, [], f"读取账号列表失败(ret={info.ret} {info.err_msg})"
    if not info.permit:
        return False, [], ("permit=0：该登录上下文没有切换权限，只能接管当前这一个号；"
                           "无法通过 switch 接管其它号。请换绑定≥2个账号的微信重扫。")
    if not info.accounts:
        return False, [], "账号列表为空，无法接管"

    out: list[AdoptResult] = []
    for item in info.accounts:
        r = AdoptResult(bizuin=item.get("bizuin", ""),
                        nickname=item.get("nickname", ""),
                        username=item.get("username", ""))
        if dry_run:
            r.ok = True
            r.verify = "dry-run"
            out.append(r)
            continue
        # 切到目标号（当前号不用切）
        if item.get("username") and item["username"] != info.username:
            ret, err = _post_switch(s, token, item["username"], _fingerprint(acct))
            if ret != 0:
                r.verify = f"switch ret={ret} {err}".strip()
                out.append(r)
                continue
            acct.cookies = _cookies_to_dict(s)
            nt, _ = mp_session.refresh_token(acct, s)
            if nt:
                token = nt
                acct.token = nt
        old = mp_store.by_bizuin(item.get("bizuin", ""))
        new = MPAccount(
            id=int(old.id) if old else 0,
            name=(old.name if old and old.name else
                  (item.get("nickname") or item.get("username") or "")),
            nickname=item.get("nickname", ""),
            bizuin=item.get("bizuin", ""),
            cookies=dict(acct.cookies),
            token=token,
            fingerprint=acct.fingerprint,
            updated_at=time.time(),
            note="adopt",
            enabled=True,
        )
        try:
            r.saved_id = mp_store.save(new)
        except Exception as e:  # noqa: BLE001
            r.verify = f"保存失败: {e}"
            out.append(r)
            continue
        if verify:
            info2 = acct_info(new, token=token)
            if info2.ret != 0:
                r.verify = f"保存后探测失败 ret={info2.ret} {info2.err_msg}"
                out.append(r)
                continue
            r.verify = ("ok · permit=1" if info2.permit
                        else "ok · 但这份 cookie 的 permit=0")
        r.ok = True
        out.append(r)
    return True, out, ""


def _login_days_left(info: AcctInfo, session_days: float) -> float | None:
    """按服务端 last_login_time 算真实剩余天数。

    ★ 不要用 cookie jar 的 Expires：服务端每次响应都会把它重签到 now+4d，
      但服务端会话并没有延长。号 4/5 就是在“会话剩余 4.0 天”的显示下失效的。
    """
    age = info.last_login_age_h
    if age is None:
        return None
    return float(session_days) - age / 24.0


# ---------------------------------------------------------------- 寿命学习
def observed_lifetimes_h(days: int = 90) -> list[float]:
    """从续期流水里学"登录 → 会话死掉"的真实寿命（小时）。

    口径：只有明确返回 200003/45166/412 的探测才算死亡事件，且必须有
    `last_login_ts`（否则无法计算）。过滤掉明显异常值（<1h 或 >10 天）。
    """
    from core import db

    out: list[float] = []
    try:
        rows = db.renew_attempts(days=days)
    except Exception:  # noqa: BLE001 - 流水读不到不影响续期
        return out
    for r in rows:
        if int(r["ret"] or 0) not in db.DEAD_RETS:
            continue
        login_ts = float(r["last_login_ts"] or 0)
        if login_ts <= 0:
            continue
        life = (float(r["created_at"] or 0) - login_ts) / 3600.0
        if 1.0 <= life <= 24 * 10:
            out.append(life)
    return out


def learned_session_days(account_id: int | None = None) -> float:
    """保守的会话寿命估计（天）—— 续期策略用它，而不是拍脑袋的 4 天。

    规则：**只向下学，不向上放松**。
    - 起点是 `MP_SESSION_FLOOR_DAYS`（默认 2.25 天 = 号 6 实测 54h）；
    - 流水里出现更短的死亡样本时继续下调（宁可早提醒，不可晚提醒）；
    - 不会因为最近样本都长寿就回到 4 天 —— 否则号 6 这类短寿命会被平均掉；
    - 上限始终不超过 `MP_SESSION_DAYS`（默认 4 天）。
    """
    from config.settings import settings

    cap = float(settings.mp_session_days)
    floor = min(cap, float(settings.mp_session_floor_days))
    lifes = observed_lifetimes_h()
    if lifes:
        floor = min(floor, min(lifes) / 24.0)
    return max(1.5, floor)


def _log_attempt(acct: MPAccount, action: str, res: RenewResult,
                 started: float) -> None:
    """把本次尝试追加到续期流水。失败静默 —— 流水不能影响主流程。"""
    import os

    if os.environ.get("GZH_RENEW_LOG", "1") == "0":
        return
    try:
        from core import db

        db.log_renew(
            account_id=int(acct.id or 0), account_label=acct.label,
            action=action, ok=res.ok, reason=res.reason, permit=res.permit,
            ret=res.ret, last_login_ts=res.last_login_ts,
            age_h=res.last_login_age_h, days_left=res.login_days_left,
            write_ok=res.write_ok, switched=res.switched, changed=res.changed,
            duration_ms=int((time.time() - started) * 1000), note=res.text)
    except Exception:  # noqa: BLE001
        pass


def _same_local_day(ts: float) -> bool:
    """服务端登录时间是否落在本地“今天”（号续 already_renewed_today 口径）。"""
    if not ts:
        return False
    import datetime as _dt
    return _dt.datetime.fromtimestamp(float(ts)).date() == _dt.date.today()


_TERMINAL_REASONS = ("dead", "suspended", "no_fingerprint", "not_permitted")


def _backoff_enabled() -> bool:
    return os.environ.get("GZH_RENEW_BACKOFF", "1") != "0"


def retry_due(acct: MPAccount, state: dict | None = None) -> tuple[bool, float]:
    """是否已过退避时间；返回 (可重试, next_try 时间戳)。"""
    if not _backoff_enabled():
        return True, 0.0
    st = state if state is not None else load_state()
    row = st.get(str(acct.id)) or {}
    nt = float(row.get("next_try") or 0)
    return nt <= time.time(), nt


def note_failure(acct: MPAccount, reason: str) -> None:
    """失败退避：网络类 15m→1h→4h；终端原因 24h 内不自动重试。"""
    if not _backoff_enabled():
        return
    st = load_state()
    row = st.get(str(acct.id)) or {}
    if not isinstance(row, dict):
        row = {}
    n = int(row.get("fail_count") or 0) + 1
    if reason in _TERMINAL_REASONS:
        delay = 24 * 3600
    elif n <= 1:
        delay = 15 * 60
    elif n == 2:
        delay = 3600
    else:
        delay = 4 * 3600
    row.update({"fail_count": n, "next_try": time.time() + delay,
                "reason": reason, "label": acct.label})
    st[str(acct.id)] = row
    save_state(st)


def note_success(acct: MPAccount) -> None:
    """成功后清掉退避状态（保留 last_ok 等看门狗字段）。"""
    if not _backoff_enabled():
        return
    st = load_state()
    row = st.get(str(acct.id)) or {}
    if isinstance(row, dict):
        for k in ("fail_count", "next_try", "reason"):
            row.pop(k, None)
        st[str(acct.id)] = row
        save_state(st)


def clear_retry(acct: MPAccount) -> None:
    """登录/扫码后强制清退避（新会话，旧失败不再拦）。"""
    note_success(acct)


def _renew_lock_path() -> Path:
    """跨进程锁：桌面自动续期 / CLI / Windows 计划任务共用一把。"""
    return state_path().parent / "mp_renew.lock"


def renew(acct: MPAccount, *, force_switch: bool = False,
          check_hours: float | None = None) -> RenewResult:
    """完整续期流程（带流水/退避记录 + 跨进程锁）。

    ★ 两个进程同时 switch 同一个号会互相作废 session；拿不到锁直接跳过，
      不排队（续期是周期任务，下一轮再来即可）。
    """
    lock = try_lock(_renew_lock_path())
    if lock is None:
        return RenewResult(ok=False, reason="busy",
                           text="另一个进程/线程正在续期，本次跳过")
    try:
        return _renew_locked(acct, force_switch=force_switch,
                             check_hours=check_hours)
    finally:
        lock.release()


def _renew_locked(acct: MPAccount, *, force_switch: bool = False,
                  check_hours: float | None = None) -> RenewResult:
    """完整续期流程（调用方必须已持有 `_renew_lock_path()` 的锁）。"""
    started = time.time()
    due, nt = retry_due(acct)
    if not force_switch and not due:
        import datetime as _dt
        when = _dt.datetime.fromtimestamp(nt).strftime("%m-%d %H:%M")
        res = RenewResult(ok=False, reason="backoff",
                          text=f"退避中：下次自动重试不早于 {when}")
    else:
        res = _renew_impl(acct, force_switch=force_switch, check_hours=check_hours)
    if res.ok:
        note_success(acct)
    elif res.reason and res.reason != "backoff":
        note_failure(acct, res.reason)
    _log_attempt(acct, "renew", res, started)
    return res


def _renew_impl(acct: MPAccount, *, force_switch: bool = False,
                check_hours: float | None = None) -> RenewResult:
    """完整续期流程：列账号 → 必要时 switch + home → 首页/编辑器保活。"""
    from config.settings import settings

    check_hours = (settings.mp_renew_check_hours
                   if check_hours is None else float(check_hours))
    sess_days = learned_session_days(acct.id)
    s = session_from(acct)
    token, _ = mp_session.refresh_token(acct, s)
    if not token:
        return RenewResult(ok=False, reason="token",
                           text="根目录页拿不到 token，登录态可能已失效")

    info = acct_info(acct, s=s, token=token)
    notes: list[str] = []
    same_day = (not force_switch) and _same_local_day(info.last_login_ts)

    def _mk(**kw) -> RenewResult:
        kw.setdefault("permit", info.permit)
        kw.setdefault("username", info.username)
        kw.setdefault("last_login_age_h", info.last_login_age_h)
        kw.setdefault("last_login_ts", info.last_login_ts)
        kw.setdefault("ret", info.ret)
        kw.setdefault("reason", "ok")
        kw.setdefault("login_days_left", _login_days_left(info, sess_days))
        kw.setdefault("theory_days_left", _login_days_left(info, settings.mp_session_days))
        return RenewResult(**kw)

    if info.ret != 0:
        dead = (info.ret in (200003, 45166, 412)
                or "invalid session" in (info.err_msg or "").lower())
        if dead:
            low = (info.err_msg or "").lower()
            reason = ("suspended"
                      if any(k in low for k in ("suspend", "封", "停用"))
                      else "dead")
            return _mk(
                ok=False, reason=reason,
                text=f"会话已失效(ret={info.ret} {info.err_msg})，需重新扫码/导入",
                notes=["账号列表返回 invalid session，keepalive 无法恢复"],
            )
        # 网络抖动/接口临时异常时才交给保活做最终判定。
        ok, msg, changed = mp_session.keepalive(acct, s=s, token=token)
        if not ok:
            return _mk(ok=False, reason="network",
                       text=f"会话失效({info.err_msg or info.ret}): {msg}")
        return _mk(ok=True, text=msg, changed=changed, reason="network",
                   notes=["账号列表读取失败，未做切换续期"])

    age_h = info.last_login_age_h
    switched = False
    due = False
    switch_failed = False
    if info.permit:
        due = force_switch or age_h is None or age_h >= check_hours
        if same_day:
            due = False
            notes.append("今日已续期(already_renewed_today)")
        if due:
            # 号续的 no_fingerprint：没有登录指纹时 switch 会被判异常设备，
            # 不再用 md5(bizuin) 派生值硬试。
            if not acct.fingerprint:
                return _mk(
                    ok=False, reason="no_fingerprint",
                    text="缺少登录指纹(no_fingerprint)，不能安全 switch；"
                         "请重新扫码登录或 mprefresh-profile 后重登",
                    notes=["fingerprint 为空，switch 会使用派生值，服务端可能判失效"],
                )
            sw, home_ok, msg = switch_account_ex(acct, info, s=s, token=token)
            switched = sw
            notes.append(msg)
            if sw and not home_ok:
                # switch 已成功、新 cookie 必须落库；但本次续期按失败处理。
                return _mk(ok=False, reason="home_sync_failed", text=msg,
                           changed=True, switched=True, notes=notes)
            if sw:
                nt, _ = mp_session.refresh_token(acct, s)
                if nt:
                    token = nt
                info2 = acct_info(acct, s=s, token=token)
                if info2.ret == 0 and info2.last_login_ts:
                    info = info2
                    age_h = info.last_login_age_h
            else:
                switch_failed = True
        else:
            if not same_day:
                notes.append(f"服务端登录 {age_h:.1f}h，未到续期时间")
    else:
        notes.append("无切换权限(permit=0)：keepalive 不会延长服务端会话，"
                     f"按保守寿命 {sess_days:g} 天估算到期，需扫码续期")

    ok, msg, changed = mp_session.keepalive(acct, s=s, token=token)
    if not ok and "网络错误" in msg:
        time.sleep(1.5)
        ok2, msg2, changed2 = mp_session.keepalive(acct, s=s, token=token)
        if ok2:
            ok, msg, changed = ok2, msg2, (changed or changed2)
    if not ok:
        reason = "dead" if ("失效" in msg or "200003" in msg) else "network"
        return _mk(ok=False, text=msg, changed=bool(changed or switched),
                   switched=switched, notes=notes, reason=reason)

    write_ok = "写可用" in msg
    days_left = None
    m = re.search(r"会话剩余 ([\d.]+) 天", msg)
    if m:
        days_left = float(m.group(1))
    text = msg
    if switched and "服务端下发了新 cookie" not in msg:
        text += "，switch 续期成功"

    if switch_failed:
        return _mk(ok=False, reason="switch_failed", text=text,
                   changed=bool(changed or switched), write_ok=write_ok,
                   switched=switched, days_left=days_left, notes=notes)
    if not info.permit:
        reason = "not_permitted"
    elif switched:
        reason = "ok"
    elif same_day:
        reason = "already_renewed_today"
    else:
        reason = "not_due"
    return _mk(ok=True, text=text, changed=bool(changed or switched),
               write_ok=write_ok, switched=switched, days_left=days_left,
               notes=notes, reason=reason)


def save_if_changed(acct: MPAccount, res: RenewResult) -> bool:
    """续期有更新就落库；返回是否真的写了。"""
    if not res.changed:
        return False
    mp_store.save(acct)
    return True


# ---------------------------------------------------------------- 主动扫码续期
def needs_qr_renew(res: RenewResult) -> bool:
    """这次结果是否需要走扫码续期。

    - permit=1 且本次 switch 成功 → 不需要；
    - 会话已失效 → 需要；
    - permit=0 且按登录时间算的剩余天数低于阈值 → 需要；
    - 读不到登录时间 → 不猜，交给看门狗告警。
    """
    from config.settings import settings

    if not settings.mp_renew_qr_enabled:
        return False
    if res.switched:
        return False
    if not res.ok:
        return True
    if res.permit:
        # 有 switch 权限但这次没到时间/失败：剩余不足时仍可扫码兜底
        pass
    if res.login_days_left is None:
        return False
    return res.login_days_left <= float(settings.mp_renew_qr_before_hours) / 24.0


def qr_due(acct: MPAccount, state: dict | None = None) -> bool:
    """距上次弹码是否已过冷却时间（避免每轮都弹窗）。"""
    from config.settings import settings

    st = state if state is not None else load_state()
    row = st.get(f"qr_{acct.id}") or {}
    last = float(row.get("last_try") or 0)
    cd = float(settings.mp_renew_qr_cooldown_hours) * 3600
    return (time.time() - last) >= cd


def mark_qr_attempt(acct: MPAccount, ok: bool, msg: str = "") -> None:
    st = load_state()
    st[f"qr_{acct.id}"] = {
        "last_try": time.time(), "ok": bool(ok), "label": acct.label,
        "msg": (msg or "")[:300],
    }
    save_state(st)


def _qr_path(acct: MPAccount) -> Path:
    from config.settings import settings

    safe = re.sub(r'[\\/:*?"<>|\s]+', "_", acct.name or "scan")[:24]
    return Path(settings.output_dir) / f"mprenew_{acct.id}_{safe}.png"


def _qr_notify(acct: MPAccount, qr_path: str, days_left: float | None,
               popup: bool = True) -> None:
    """弹窗 + 发提醒。计划任务以交互用户运行，os.startfile 能直接把图弹出来。"""
    from config.settings import settings

    if days_left is None:
        left = "登录态已失效或临近失效"
    elif days_left <= 0:
        left = "登录态已过期"
    else:
        left = f"保守剩余约 {days_left:.1f} 天"
    if popup and settings.mp_renew_qr_popup and os.name == "nt":
        try:
            os.startfile(qr_path)  # type: ignore[attr-defined]
            _log(f"  · 已弹出二维码: {qr_path}")
        except Exception as e:  # noqa: BLE001 - 弹窗失败不影响扫码流程
            _log(f"  ! 打开二维码失败: {e}")
    try:
        from pipeline import burst

        burst._post_webhook(
            f"【公众号登录续期】{acct.label}：{left}。\n"
            f"请用微信扫描电脑上弹出的二维码（文件：{qr_path}），"
            f"手机确认页务必勾选「登录后，免扫码切换我的公众号、服务号、小程序」。\n"
            f"勾上后 permit=1，以后可自动 switch 续期；不勾则按实测会话寿命"
            f"（最短约 2.25 天、最长约 4 天）需要重新扫码。")
    except Exception as e:  # noqa: BLE001
        _log(f"  ! 续期提醒发送失败: {e}")


def qr_renew(acct: MPAccount, timeout: float | None = None,
             popup: bool | None = None, note: str = "",
             headless: bool = True) -> RenewResult:
    """主动扫码续期（带流水记录 + 跨进程锁）。"""
    lock = try_lock(_renew_lock_path())
    if lock is None:
        return RenewResult(ok=False, reason="busy",
                           text="另一个进程/线程正在续期，本次跳过")
    try:
        return _qr_renew_locked(acct, timeout=timeout, popup=popup, note=note,
                                headless=headless)
    finally:
        lock.release()


def _qr_renew_locked(acct: MPAccount, timeout: float | None = None,
                     popup: bool | None = None, note: str = "",
                     headless: bool = True) -> RenewResult:
    """主动扫码续期（调用方必须已持有锁）。实现见 `_qr_renew_impl`。"""
    started = time.time()
    res = _qr_renew_impl(acct, timeout=timeout, popup=popup, note=note,
                         headless=headless)
    _log_attempt(acct, "qr", res, started)
    return res


def _qr_renew_impl(acct: MPAccount, timeout: float | None = None,
                   popup: bool | None = None, note: str = "",
                   headless: bool = True) -> RenewResult:
    """主动扫码续期：生成二维码 → 弹窗/提醒 → 等待扫码 → 加密落库。

    ★ 这是 permit=0 的号唯一真续期方式。`scan_login_browser` 已经在
      `mplogin` 里跑了很久，这里只是复用同一条链路，改成 headless + 弹图。
    ★ headless=False（CLI `--qr-visible`）：弹真实浏览器窗口。扫码微信管理多个
      公众号时，桌面上会出现账号列表，必须在窗口里点选目标号 —— headless 下点不了，
      这就是 2026-10-27 实测「扫成了 bizuin=3713663548」的原因。
    """
    from config.settings import settings

    timeout = float(settings.mp_renew_qr_timeout if timeout is None else timeout)
    if popup is None:
        popup = bool(settings.mp_renew_qr_popup)

    path = _qr_path(acct)
    path.parent.mkdir(parents=True, exist_ok=True)
    # 先算一次真实剩余天数，用于提醒文案（读不到就写“已失效/临近”）
    try:
        info0 = acct_info(acct)
        left0 = _login_days_left(info0, learned_session_days(acct.id))
    except Exception:  # noqa: BLE001
        left0 = None
    mark_qr_attempt(acct, False, "started")

    def _on_qr(p: str) -> None:
        _qr_notify(acct, p, left0, popup=popup)

    # 扫码续期也要保持账号自己的身份（UA/屏幕/噪声/代理），否则新会话
    # 会和之前的指纹/IP 不一致，多号容易被关联。
    prof: dict = {}
    try:
        prof = json.loads(acct.browser_profile or "{}")
    except Exception:  # noqa: BLE001
        prof = {}
    seed = acct.bizuin or acct.name or "renew"
    qr_group = acct.proxy_group or ""
    if not prof:
        prof = mp_session.browser_profile(seed, qr_group)
    qr_ua = acct.ua or prof.get("ua") or settings.mp_ua
    qr_proxy = acct.proxy or prof.get("proxy") or settings.mp_proxy
    qr_vp = prof.get("viewport") or {"width": 1280, "height": 1024}
    qr_dpr = float(prof.get("device_scale_factor") or 1.0)

    try:
        new = mp_session.scan_login_browser(
            acct.name or "renew", timeout=timeout, qr_png=str(path),
            headless=headless, log=lambda m: _log(f"  {m}"), on_qr=_on_qr,
            select_account=acct.nickname or acct.name or "",
            ua=qr_ua, proxy=qr_proxy, viewport=qr_vp,
            device_scale_factor=qr_dpr,
            timezone_id=prof.get("timezone_id", "Asia/Shanghai"),
            locale=prof.get("locale", "zh-CN"),
            init_script=mp_session.profile_init_script(seed, qr_group))
    except Exception as e:  # noqa: BLE001 - 扫码失败返回结果，不抛出

        mark_qr_attempt(acct, False, f"{type(e).__name__}: {e}")
        hint = getattr(e, "hint", "")
        return RenewResult(
            ok=False, text=f"扫码续期失败: {e}" + (f" → {hint}" if hint else ""),
            notes=["二维码已生成，若已扫码请确认是否在手机上点了确认"])

    if not new.bizuin:
        mark_qr_attempt(acct, False, "拿不到 bizuin")
        return RenewResult(
            ok=False, text="扫码成功但拿不到 bizuin，未保存（微信页面可能改版）",
            notes=["重试一次；仍失败请用 mplogin 手工登录"])

    if acct.bizuin and new.bizuin and str(acct.bizuin) != str(new.bizuin):
        mark_qr_attempt(acct, False, f"扫错号: {new.bizuin}")
        return RenewResult(
            ok=False,
            text=(f"扫码登录的是另一个号(bizuin={new.bizuin})，"
                  f"与目标 {acct.label}(bizuin={acct.bizuin}) 不一致，未保存"),
            notes=["为避免把两个号的登录态搞混，本次结果已丢弃"])

    new.id = int(acct.id or 0)
    new.name = acct.name or new.name
    new.enabled = acct.enabled
    new.ua = qr_ua
    new.proxy = qr_proxy
    new.proxy_group = qr_group
    new.browser_profile = json.dumps(prof, ensure_ascii=False)
    try:
        mp_store.save(new)
    except Exception as e:  # noqa: BLE001
        mark_qr_attempt(acct, False, f"保存失败: {e}")
        return RenewResult(ok=False, text=f"扫码成功但保存失败: {e}")

    info = acct_info(new)
    sess_days = learned_session_days(new.id)
    left = _login_days_left(info, sess_days)
    theory = _login_days_left(info, settings.mp_session_days)
    permit_note = ("已获得切换续期权限(permit=1)，以后可自动 switch"
                   if info.permit else
                   "permit=0：下次扫码请勾选「免扫码切换」才能全自动续期")
    mark_qr_attempt(new, True, "扫码续期成功")
    mark_renew_ok(new, True, "扫码续期成功")
    note_success(new)
    return RenewResult(
        ok=True, text="扫码续期成功", changed=True, write_ok=True,
        permit=info.permit, username=info.username,
        last_login_age_h=info.last_login_age_h, last_login_ts=info.last_login_ts,
        ret=info.ret, login_days_left=left, theory_days_left=theory,
        notes=([note] if note else []) + [permit_note])


def describe_permit(acct: MPAccount) -> str:
    """给人看的一句话续期能力说明（CLI 登录/探测/导入共用，避免三处各写一遍）。"""
    from config.settings import settings

    info = acct_info(acct)
    if info.ret in (200003, 45166, 412) or "invalid session" in (info.err_msg or "").lower():
        # 只读的 appmsg 列表可能仍返回 200，但会话其实已经死了 —— 这里必须说清楚。
        return f"会话已失效(ret={info.ret})，需重扫/重导"
    if info.ret != 0:
        return f"续期信息读取失败({info.err_msg or info.ret})"
    left = _login_days_left(info, learned_session_days(acct.id))
    tail = f"；保守剩余 {left:.1f} 天" if left is not None else ""
    if info.permit:
        return f"可切换续期(permit=1){tail}"
    hint = permit_hint(info)
    if settings.mp_renew_qr_enabled:
        return f"{hint}{tail}；到期前会自动弹二维码续期"
    return f"{hint}{tail}；需手工 mplogin"


# ---------------- 续期看门狗状态 ----------------
# 每次续期成功写一条时间戳；main.py 用它判断“多久没成功续期了”，
# 即使计划任务静默失败，也会在 4 天窗口耗尽前通过飞书暴露。
def state_path() -> Path:
    from config.settings import settings
    return Path(settings.db_path).parent / "mp_renew_state.json"


def load_state() -> dict:
    try:
        return json.loads(state_path().read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 状态文件损坏/首次运行都按空处理
        return {}


def save_state(state: dict) -> None:
    p = state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def mark_renew_ok(acct: MPAccount, write_ok: bool, msg: str = "") -> None:
    st = load_state()
    st[str(acct.id)] = {"last_ok": time.time(), "write_ok": bool(write_ok),
                        "label": acct.label, "msg": msg[:200]}
    save_state(st)


def last_ok_age_h(acct: MPAccount, state: dict | None = None) -> float | None:
    st = state if state is not None else load_state()
    row = st.get(str(acct.id)) or {}
    ts = float(row.get("last_ok") or 0)
    if ts <= 0:
        return None
    return max(0.0, (time.time() - ts) / 3600.0)


# ---------------------------------------------------------------- 续期复盘
def renew_stats(days: int = 14, account_id: int | None = None) -> dict:
    """把续期流水聚合成"能用来调策略"的统计。

    返回：
      {days, total, ok, deaths, lifetimes_h, accounts: {id: {...}}}
    `lifetimes_h` 是真实观测到的“登录 → 会话死掉”小时数，用来修正 4 天假设。

    ★ **`backoff` 行不算一次尝试**（2026-11-24 修）：退避期间 `_log_attempt`
      仍会写一行留痕，但它**根本没发请求**，`permit/write_ok/age_h` 全是默认
      False/None。把它算进 `attempts`/`consecutive_fail` 会让"连续失败"虚高，
      更糟的是 UI 拿 `last` 渲染 `permit=0 / 写不可用` —— 用户看到"无法续期"
      的假故障，实际只是还没到重试时间。`last` 保持最新一行用于展示原因，
      另给 `last_probe`（最近一次真正打到服务端的行）供 UI 读探测结果。
    """
    from core import db

    rows = db.renew_attempts(days=days, account_id=account_id)
    accounts: dict[int, dict] = {}
    lifetimes: list[float] = []
    for r in rows:
        aid = int(r["account_id"] or 0)
        a = accounts.setdefault(aid, {
            "account_id": aid, "label": r["account_label"] or f"#{aid}",
            "attempts": 0, "ok": 0, "switched": 0, "qr_attempts": 0,
            "qr_ok": 0, "deaths": 0, "consecutive_fail": 0,
            "lifetimes_h": [], "last": None, "last_probe": None,
        })
        # 老库/老测试可能没有 reason 列，取值必须容错（缺列 = 不是退避）
        try:
            is_backoff = str(r["reason"] or "") == "backoff"
        except (KeyError, IndexError):
            is_backoff = False
        if not is_backoff:
            a["attempts"] += 1
            if r["ok"]:
                a["ok"] += 1
                a["consecutive_fail"] = 0
            else:
                a["consecutive_fail"] += 1
        if r["switched"]:
            a["switched"] += 1
        if r["action"] == "qr":
            a["qr_attempts"] += 1
            if r["ok"]:
                a["qr_ok"] += 1
        if int(r["ret"] or 0) in db.DEAD_RETS:
            a["deaths"] += 1
            login_ts = float(r["last_login_ts"] or 0)
            if login_ts > 0:
                life = (float(r["created_at"] or 0) - login_ts) / 3600.0
                if 1.0 <= life <= 24 * 10:
                    a["lifetimes_h"].append(life)
                    lifetimes.append(life)
        a["last"] = r
        if not is_backoff:
            a["last_probe"] = r
    return {"days": int(days),
            "total": sum(a["attempts"] for a in accounts.values()),
            "ok": sum(a["ok"] for a in accounts.values()),
            "deaths": sum(1 for r in rows
                          if int(r["ret"] or 0) in db.DEAD_RETS),
            "lifetimes_h": lifetimes, "accounts": accounts}


def next_action(stat: dict) -> str:
    """根据最近一条流水给出一句话建议（报告/告警共用）。

    优先看 `last`：它可能是退避行，那种情况下"等下次重试"才是准确建议。
    没有 `last` 才看 `last_probe`；两者都没有就是真的没跑过。
    """
    last = stat.get("last") or stat.get("last_probe")
    if last is None:
        return "暂无流水，先跑一次 mpkeepalive"
    try:
        reason = str(last["reason"] or "")
    except Exception:  # noqa: BLE001
        reason = ""
    try:
        ret = int(last["ret"] or 0)
    except Exception:  # noqa: BLE001
        ret = 0
    # 老流水没有 reason 列：用 ret 兜底判死
    dead = reason in ("dead", "suspended") or (
        not reason and ret in (200003, 45166, 412))
    if dead:
        return "会话已失效：重扫(mplogin/--qr)或重新导入 permit=1 cookie"
    if reason == "no_fingerprint":
        return "缺少登录指纹：重新扫码(mplogin)刷新指纹后再续期"
    if reason == "not_permitted":
        return "permit=0：用运营微信申请小程序测试号，再扫码勾选免扫码切换"
    if reason == "home_sync_failed":
        return "switch 成功但 home 同步失败：检查网络/代理，下轮会自动重试"
    if reason == "backoff":
        # 退避行不代表探测结果，要把上一次真实结果一并说出来，否则会被读成"没事"
        probe = stat.get("last_probe")
        if probe is not None:
            try:
                p = str(probe["reason"] or "ok")
                t = str(probe["note"] or "")[:60]
            except Exception:  # noqa: BLE001
                p, t = "?", ""
            return f"退避中（上次真实结果：{p}）：{t}；到点自动重试"
        return "退避中：等待下次自动重试（终端原因需人工处理）"
    if reason in ("switch_failed", "network", "token"):
        return "续期请求失败：检查网络/代理，下轮会自动重试"
    if reason in ("already_renewed_today", "not_due"):
        return "今日/本轮未到续期时间，等待下一轮"
    if int(last["permit"] or 0):
        return "自动 switch 续期（每 20h 一次）"
    left = last["days_left"]
    if left is None:
        return "permit=0 且读不到剩余时间：尽快扫码"
    if left <= 1.0:
        return f"permit=0，保守剩余约 {left:.1f} 天：尽快扫码"
    return f"permit=0，保守剩余约 {left:.1f} 天：到期前扫码"
