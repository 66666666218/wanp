# -*- coding: utf-8 -*-
"""账号侧体检:平台是不是已经把这个号**停用/封禁**了(2026-11-09)。

## 为什么必须单开一道体检

11-09 排查「知乎资料填不上」时,在个人主页顶部发现横幅:

    无法使用,您的账号已被「停用」。

而本地库 `accounts.state` 还是 **healthy** —— 我们只从**发布失败的错误串**
推断状态,平台如果只是把号"停用"而不在发布接口返回明显错误串(或我们还没
排到发帖),这个判决就永远不会进库。后果是:号在库里躺着当健康号,调度器
继续排计划、继续尝试,每一次都是在给风控递证据。

## 判据纪律(宁可漏,不可误判)

- **只在页面顶部区域(< 300px)找短文本横幅**。正文里出现"停用"两个字的
  文章多得很,按全文搜会把自己的号全部误杀。
- 只认**账号级**判决词(停用/封禁/封号 + "已被"语境),限流/验证墙不在这里判
  (那是发布路径的活,`account_hub.from_error` 已经在管)。
- 探到就落 `banned`(无冷却、不自动恢复),同时报警喊人去申诉 —— 这一档
  系统侧没有自救手段,装忙就是骗自己。

## 频率

每天一次(调度作业 `acctcheck`,09:40)。每个号一次浏览器会话,四个号
约 1~2 分钟,放在 09:20 网盘自检之后,彼此不撞。
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.db.models import Account, AccountEvent
from app.services.account_hub import AccountHub
from app.infra.browser import open_session
from vendor._compat import get_logger

logger = get_logger(__name__)

#: 账号级判决词。顺序无关,命中即判 —— 但只在顶部横幅区域里算数。
_BANNED_WORDS: tuple[str, ...] = (
    "账号已被「停用」", "账号已被停用", "帐号已被停用", "账号已被「封禁」",
    "账号已被封禁", "账号被封禁", "账号被永久封禁", "账号已被「禁言」",
)

#: 顶部横幅提取:只看视口上方 300px 内、文本长度 80 以内的节点。
_BANNER_JS = """(words) => {
  const out = [];
  for (const el of document.querySelectorAll('div, span, p, section')) {
    const t = (el.textContent || '').trim();
    if (!t || t.length > 80) continue;
    if (!words.some(w => t.includes(w))) continue;
    const r = el.getBoundingClientRect();
    if (r.top > 300 || r.height === 0) continue;
    out.push(t);
  }
  return [...new Set(out)].slice(0, 3);
}"""


def _probe_zhihu(acc: Account, headless: bool) -> tuple[str | None, str]:
    with open_session(acc, platform="zhihu", headless=headless) as s:
        if not s.goto("https://www.zhihu.com/"):
            return None, "首页打不开"
        s.human_pause(1.2, 2.0)
        token, lock = s.page.evaluate("""async () => {
          try {
            const r = await fetch('/api/v4/me?include=account_status',
                                  {credentials: 'include'});
            if (!r.ok) return ['', ''];
            const d = await r.json();
            const st = Array.isArray(d.account_status) ? d.account_status : [];
            const hit = st.find(x => x && x.name);
            return [d.url_token || '',
                    hit ? (hit.name + '/' + (hit.reason || '')) : ''];
          } catch (e) { return ['', '']; }
        }""")
        if lock:
            # ★ 2026-11-12：「小陈跨考记」11-09 16:44 就被判「暂时被限制使用」，
            #   而库里连着三天是 healthy —— 因为本模块只找**页面横幅**，而这个
            #   判决根本不渲染成横幅，只出现在 `/api/v4/me` 的 `account_status`
            #   里。账面上好好的，发布侧每次都是 403，草稿建了又删。
            #   横幅判据留着（停用是另一种判决），但账号级限制必须走接口判。
            return "restricted", f"平台限制:{lock}"
        if not token:
            return "expired", "取不到 url_token(登录态可能失效)"
        s.goto(f"https://www.zhihu.com/people/{token}")
        s.human_pause(2.0, 3.0)
        hits = s.page.evaluate(_BANNER_JS, list(_BANNED_WORDS))
        if hits:
            return "banned", str(hits[0])
        return None, ""


def _probe_weibo_login(acc: Account) -> tuple[str | None, str]:
    """微博**登录态**快检(HTTP,不需要浏览器,也不依赖 platform_uid)。

    ★ 为什么单独加这一条(2026-11-10):微博号掉登录很久了,系统一直判它
      healthy —— 因为本模块的封禁体检只找「账号异常/已被封禁」这类**横幅**,
      而**掉登录时页面直接跳登录页,一个横幅都不命中**,判定于是返回 None,
      语义是"没发现问题"。同一时间它从没发出过一条微博(errno=100006
      请求非法),养号每天还在喂动作。

    ★ 归因别写错:不是"uid 为空跳过",#3 的 uid 一直是有的(9047996259)。
      是判据本身覆盖不到"登录态"这个维度 —— 封禁与掉登录是两件事,
      一个查横幅、一个查 login,缺一条都不算体检。

    判据只用 `/api/config` 的 `login`,它回答的是"这份 cookie 登录了吗",
    而不是"这份 cookie 能读公开内容吗" —— 后者不带 cookie 也是真的。
    """
    from app.services.login_probe import LOST, login_state

    state, detail = login_state(acc)
    if state == LOST:
        return "need_verify", f"{detail} —— 需人重新扫码登录"
    return None, detail


def _probe_weibo(acc: Account, headless: bool) -> tuple[str | None, str]:
    # ★ 先查登录态再查封禁:掉登录时连个人页都打不开,后面的横幅判定
    #   只会给出"个人页打不开"这种没用的结论(2026-11-10)。
    state, why = _probe_weibo_login(acc)
    if state:
        return state, why
    uid = acc.platform_uid or ""
    if not uid:
        return None, f"无 uid,跳过封禁横幅({why})"
    with open_session(acc, platform="weibo", headless=headless) as s:
        if not s.goto(f"https://weibo.com/u/{uid}"):
            return None, "个人页打不开"
        s.human_pause(2.0, 3.0)
        hits = s.page.evaluate(_BANNER_JS, [
            "账号异常", "账号已被", "帐号已被", "账号被冻结", "账号被封禁",
            "该账号无法", "用户不存在",
        ])
        if hits:
            return "banned", str(hits[0])
        return None, ""


#: 贴吧没有稳定的账号级横幅(封禁提示多在发帖/关注动作里返回),
#: 所以这里**不做**页面判定 —— 宁可不判,也不拿正文里的"封禁"字样误杀。
_PROBES = {"zhihu": _probe_zhihu, "weibo": _probe_weibo}


def probe_account(acc: Account, headless: bool = True) -> tuple[str | None, str]:
    """体检单号,返回 (新状态或 None, 证据)。异常一律降级为 (None, 原因)。"""
    fn = _PROBES.get(acc.platform)
    if fn is None:
        return None, "该平台无体检实现"
    try:
        return fn(acc, headless)
    except Exception as exc:                      # noqa: BLE001
        return None, f"{type(exc).__name__}: {exc}"


def check_all(db: Session, headless: bool = True) -> list[dict]:
    """体检全部启用账号。返回每号结论(给调度日志/CLI 用)。"""
    hub = AccountHub(db)
    out: list[dict] = []
    for acc in hub.all():
        if acc.state == "banned":
            # 已判决的不再探(探测本身也是一次风险动作);等人工申诉后走
            # `note_reinstated` 放回来再体检。
            out.append({"id": acc.id, "name": acc.nickname or acc.label,
                        "state": acc.state, "action": "skip-banned"})
            continue
        state, evidence = probe_account(acc, headless=headless)
        row = {"id": acc.id, "name": acc.nickname or acc.label,
               "state": acc.state, "evidence": evidence, "action": "ok"}
        if state == "banned":
            hub.mark_banned(acc, evidence)
            row["action"] = "banned"
            logger.warning("体检:「%s」已被平台停用(%s)",
                           acc.nickname or acc.label, evidence)
        elif state == "expired":
            # 登录态失效不该悄悄躺着:落 expired(人重新登录即可),但不喊停用
            acc.state = "expired"
            db.add(acc)
            db.add(AccountEvent(account_id=acc.id, kind="expired",
                                note=evidence[:200]))
            db.commit()
            row["action"] = "expired"
        elif state == "restricted":
            # ★ 账号级「限制使用」= 要人去过验证/申诉,系统侧无自救手段。
            #   落 need_verify 而不是 banned:平台原话是"暂时被限制使用，
            #   如需恢复，请解封账号" —— 人做得成，就不该判死。
            #   ★ 也不能落 unknown/冷却:那会让冷却到期后又放出来撞同一堵墙。
            acc.state = "need_verify"
            acc.cooldown_until = None
            db.add(acc)
            db.add(AccountEvent(account_id=acc.id, kind="restricted",
                                note=evidence[:200]))
            db.commit()
            row["action"] = "restricted"
            logger.warning("体检:「%s」被平台限制使用(%s) —— 需人工解封",
                           acc.nickname or acc.label, evidence)
        elif state == "need_verify":
            # ★ 2026-11-24 补(审计 #1):`_probe_weibo_login` 明确返回 need_verify
            #   (cookie 掉线),但本函数原来只认 banned/expired/restricted ——
            #   判据接上了、落库漏了,号继续在库里躺着当 healthy,发帖才以
            #   errno=100006 现形,养号每天照喂。这正是本探针要修的故障本身。
            #   落 need_verify:看板归"human"(要人扫码)、`note_reinstated` 是
            #   人工回归入口。不设冷却 —— 冷却到期只会又放出来撞墙。
            from app.services.alerting import raise_alert

            acc.state = "need_verify"
            acc.cooldown_until = None
            db.add(acc)
            db.add(AccountEvent(account_id=acc.id, kind="need_verify",
                                note=evidence[:200]))
            db.commit()
            row["action"] = "need_verify"
            raise_alert(db, "account_login_lost", str(acc.id),
                        f"体检:「{acc.nickname or acc.label}」登录态丢失,"
                        f"需人工重新扫码登录({evidence[:120]})",
                        level="critical")
        out.append(row)
    return out
