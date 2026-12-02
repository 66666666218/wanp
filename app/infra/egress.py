# -*- coding: utf-8 -*-
"""出口治理(L2)。

★ 两条纪律(来自 redian xhs_net):
1. **会话绑 IP**:贴吧/知乎/微博的登录态都绑出口 IP,轮换代理池(3 分钟一换)
   会让会话失效 ⇒ **每个账号绑固定出口,不用轮换池**。
2. **出口门禁**:动用任何真账号之前,先发一枚**不带登录态**的游客请求确认出口干净,
   再拿号去试。反过来 = 拿好号去撞不知道干不干净的出口,新号活不过一天。

## ★ 本模块是 L1 唯一的"指纹 + 出口"来源(P0-4 / P0-5)
适配器**不允许**自己硬编码 UA,也**不允许**发不带代理的请求。
全部走 `request_context(account)` 拿 `RequestContext`。
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Account, Identity, Proxy
from app.infra.context import RequestContext
from vendor._compat import get_logger

logger = get_logger(__name__)

_IP_API = "https://myip.ipip.net"
#: 出口探测的**备用源**(2026-11-09:广州线间歇性 TLS 断连,单源探测三次里
#: 两次空 → 门禁的"出口已变"校验被跳过、监控也瞎。多源轮着试,任一成功
#: 即返回)。顺序按"带地区信息优先"排 —— ipip 的返回串含省+市,
#: `_egress_region` 靠它比地区。
_IP_APIS = ("https://myip.ipip.net",
            "http://myip.ipip.net",
            "https://ipinfo.io/ip",
            "https://ifconfig.me/ip")

#: 平台首页 —— 游客探针打这里(不带任何登录态)
# ★ tieba 用移动版 /mo/（2026-11-04 首帖实测）：网页版首页对非浏览器
#   TLS 指纹一律 403（直连/代理 alike），游客探针永远假阳性、贴吧永远
#   发不出帖。/mo/ 对系统客户端 200，同样能反映出口是否可达。
HOME_URL = {"tieba": "https://tieba.baidu.com/mo/",
            "zhihu": "https://www.zhihu.com",
            "weibo": "https://m.weibo.cn"}

#: ★ 判「这条出口 IP 有没有进目标站的反爬名单」**必须打 API，不能打首页**
#:   （2026-11-23 实测）：`www.zhihu.com` 首页对**任何**身份都回 `302 → /signin`，
#:   游客探针按 `status < 400` 判就是永远 ok —— 三条天星出口在知乎的 v4 接口上
#:   统一回 `40353 need_login / type=U4E3Z1`（IP 段进反爬名单），首页却照样 302。
#:   于是面板 `healthy=1`、`guest_ok` 放行，账号连探活都 403，排查从"号被限"
#:   绕了一大圈。首页只证明"线路通"，API 才证明"这个 IP 平台收"。
#:
#:   端点选择口径：**公开只读 + 不消耗账号凭据**，且对干净 IP 稳定 200。
TARGET_PROBE = {
    # 公开成员卡片（知乎考研大 V「Mark」，url_token 直接进路径）。
    "zhihu": ("https://www.zhihu.com/api/v4/members/mark-7-75-63",
              "https://www.zhihu.com/"),
    # 移动端热搜容器，未登录可读。
    "weibo": ("https://m.weibo.cn/api/container/getIndex"
              "?containerid=106003type%3D25%26t%3D3%26disable_hot%3D1%26filter_type%3Drealtimehot",
              "https://m.weibo.cn/"),
    # ★ 必须是 `/mo/`，不是 `/mo/q/m?kw=...`（2026-11-23 实测）：后者对**直连
    #   和代理一样**回 403（一个 `lang="en"` 的百度错误页），拿它判 IP 会把
    #   干净出口判成脏（假阳性）。`/mo/` 直连/代理都 200，是干净的基线。
    #   注意它只能证明"通路 + 读侧通"—— 贴吧的 `224011` 是**写**侧验证码墙，
    #   读侧照旧 200，这类墙由 `egress_wall_until` 管，不归这里判。
    "tieba": ("https://tieba.baidu.com/mo/", "https://tieba.baidu.com/"),
}

#: 响应体里出现这些串 = 平台明确的反爬拒绝，不是"这个接口没这个对象"。
#: 知乎：`40352`=网络环境异常要验证、`40353`=请先登录、`unhuman`=挑战重定向。
_BLOCK_MARKERS = ("unhuman", "40352", "40353", "验证", "captcha")

#: 探针结果缓存 {key: (到期时间, 结果)}。★ 门禁每轮都跑,不能每轮都发真实请求
_PROBE_CACHE: dict[str, tuple[float, tuple[bool, str]]] = {}
#: ★ P2：并发下两个作业同时发现缓存过期会各发一枚探针（出口上多一次请求
#:   = 多一次风控暴露）。锁只护 check-then-compute 那段，真正发请求的 fn()
#:   也在锁内，保证同一 key 只探一次。
_PROBE_LOCK = threading.RLock()


def _db_of(account) -> tuple[Session, bool]:
    """取账号所属 session;账号是**游离对象**时临时开一个(用完关)。"""
    from sqlalchemy.orm import object_session

    s = object_session(account)
    if s is not None:
        return s, False
    from app.db.database import get_session_factory

    return get_session_factory()(), True


def proxy_of(db: Session, account_id: int) -> Proxy | None:
    """该账号绑定的代理(绑定在号侧 `Account.proxy_id`)。没绑 → None(走本机出口)。"""
    acc = db.get(Account, account_id)
    if acc is None or acc.proxy_id is None:
        return None
    return db.get(Proxy, acc.proxy_id)


def proxy_dict(url: str) -> dict[str, str] | None:
    if not url:
        return None
    return {"http": url, "https": url}


# ============================ 出口池(IP 登记) ============================

#: 真正能用的代理 scheme。**socks5 不在里面**:环境里没装 pysocks,
#: requests 遇到 socks 会抛 "Missing dependencies for SOCKS support" ——
#: 收下一条永远连不通的配置,就是"假接线"(看着有 IP,其实每次都失败)。
PROXY_SCHEMES: tuple[str, ...] = ("http", "https")


class ProxyConflict(RuntimeError):
    """该出口在**同平台**已被另一个账号占用(一 IP 每平台一号的硬约束)。

    跨平台共用同一条出口是**允许**的:贴吧风控看不到你在知乎干什么,
    两边各绑一个号不构成连坐 —— 全局一号一 IP 会白白翻倍 IP 需求。
    """


def normalize_proxy_url(raw: str) -> str:
    """校验并规范化代理地址;不合格抛 `ValueError`(调用方翻成 400)。

    ★ 错误说法要**能指导人改**,不是"格式错误"四个字:
    "没写端口"和"scheme 不认识"是两种完全不同的手误。
    """
    from urllib.parse import urlsplit, urlunsplit

    url = (raw or "").strip()
    if not url:
        raise ValueError("代理地址为空")
    if "://" not in url:
        raise ValueError("缺少协议头:写成 http://主机:端口")
    try:
        p = urlsplit(url)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"地址解析失败: {exc}") from exc
    scheme = (p.scheme or "").lower()
    if scheme not in PROXY_SCHEMES:
        raise ValueError(
            f"不支持的协议 {scheme or '(空)'}:只接受 http/https"
            f"(socks5 需要 pysocks,当前环境没装,收下也连不通)")
    if not (p.hostname or "").strip():
        raise ValueError("缺少主机名")
    # 端口可选(http 默认 80 / https 默认 443),但写了就必须是数字 ——
    # urlsplit 对 "host:abc" 会在取 .port 时抛,提前拦下给人准话。
    try:
        _ = p.port
    except ValueError as exc:
        raise ValueError(f"端口不是数字: {exc}") from exc
    netloc = p.netloc
    return urlunsplit((scheme, netloc, p.path or "", p.query or "", ""))


def redact_proxy_url(url: str) -> str:
    """脱敏:`http://user:pass@host:8080` → `http://user:***@host:8080`。

    ★ 所有列表/看板响应都走这个。代理口令是凭据 —— `views.py` 的边界写着
    "列表返回的字段绝不包含 cookie / 密码 / 代理口令",新加的出口池
    接口同样适用(主机+端口足够区分是哪条,口令不该出库)。
    """
    from urllib.parse import urlsplit, urlunsplit

    if not url:
        return ""
    try:
        p = urlsplit(url)
        if not p.password:
            return url
        user = p.username or ""
        host = p.hostname or ""
        port = f":{p.port}" if p.port else ""
        return urlunsplit((p.scheme, f"{user}:***@{host}{port}",
                           p.path or "", p.query or "", ""))
    except Exception:  # noqa: BLE001
        return url


def request_context(account, mobile: bool = False, xhr: bool = False,
                    referer: str = "") -> RequestContext:
    """★ 取账号的请求上下文(P0-5 的唯一入口)。

    `account=None` → 匿名上下文(采集/游客探针用),**不落库、不带代理**。

    ★ `xhr=True` 走 **AJAX 头集**(发帖 / 点赞 / 关注这类接口请求)。以前不管是
    导航还是接口都用导航头(`sec-fetch-mode: navigate` 配一个 XHR),
    这也是不一致特征 —— 平台看"你说是打开页面,发的却是接口"。
    """
    from app.infra.identity import impersonate_for, load_headers

    if account is None:
        from app.infra.identity import new_identity

        data = new_identity(mobile=mobile)
        return RequestContext(ua=data["ua"], impersonate=data["impersonate"],
                              headers={"User-Agent": data["ua"],
                                       "Accept-Language": "zh-CN,zh;q=0.9"},
                              mobile=mobile)

    db, owned = _db_of(account)
    try:
        headers = load_headers(db, int(account.id), mobile=mobile,
                               xhr=xhr, referer=referer)
        row = proxy_of(db, int(account.id))
        url = row.url if row else ""
        return RequestContext(ua=headers.get("User-Agent", ""), headers=headers,
                              proxies=proxy_dict(url), proxy_url=url,
                              impersonate=impersonate_for(headers.get("User-Agent", "")),
                              mobile=mobile, xhr=xhr)
    finally:
        if owned:
            db.close()


# ============================ 出口量测 ============================

def egress_ip(timeout: int = 10, proxies: dict[str, str] | None = None) -> str:
    """量当前出口 IP。**带代理时量的是代理的出口**,不是本机。

    失败返回空串(**不抛** —— 探测失败不该拖垮链路)。

    ★ 多源重试(2026-11-09):以前只打 myip.ipip.net 一个源,隧道代理
      抖动一次就返回空。空串的后果是**静默放行** —— 同源校验(verify_
      same_origin)见到空就当"没记录"跳过,监控也看不到出口,等于最需要
      判断的时候恰好没有判断。现在按 `_IP_APIS` 轮着试,每源最多 1 次,
      任一成功即返回。
    """
    import requests

    for url in _IP_APIS:
        try:
            r = requests.get(url, timeout=timeout,
                             headers={"User-Agent": request_context(None).ua},
                             **({"proxies": proxies} if proxies else {}))
            txt = (r.text or "").strip()
            if txt:
                return txt[:64]
        except Exception as exc:  # noqa: BLE001
            logger.debug("出口 IP 探测失败(%s): %s", url, exc)
    return ""


def unbind_proxy(db: Session, account_id: int) -> int:
    """解绑该账号的出口(0 = 本来就没绑)。返回解绑条数。

    ★ 绑定在号侧,解绑 = 清 `Account.proxy_id`;预热一并清:预热期是
    "这个号在这条 IP 上的适应期",解绑后这条 IP 不再对应这个号,
    再留着"剩 48 小时"就是假状态(下次绑会重新计时)。
    """
    acc = db.get(Account, account_id)
    if acc is None or acc.proxy_id is None:
        return 0
    acc.proxy_id = None
    acc.warmup_until = None
    db.add(acc)
    db.commit()
    # ★ 换线即失效探针缓存(2026-11-24,审计 #8):`guest:{id}`/`origin:{id}`
    #   TTL 600s,绑的是**旧出口**的结论。解绑后若不清,下一条发帖门禁
    #   拿旧线结果放行 —— 换到脏出口后的 10 分钟全是无验证的写请求。
    for _k in (f"origin:{account_id}", f"guest:{account_id}"):
        _PROBE_CACHE.pop(_k, None)
    logger.info("账号#%s 已解绑出口", account_id)
    return 1


def bind_proxy(db: Session, account_id: int, proxy_url: str) -> Proxy:
    """★ 绑定代理即进入 48h 预热期:预热期内只许签到/浏览,不许发帖。

    ## 口径(2026-10-25 定准):**一 IP 每平台一号**
    冲突判据是"**同平台**已有其他号绑这条出口"→ `ProxyConflict`(409)。
    跨平台共用同一条出口**放行**:两个平台的号各绑一条 IP 的旧规矩会把
    IP 需求白白翻倍,而跨平台根本不连坐。

    ## 为什么绑定在号侧(`Account.proxy_id`)而不是 Proxy 行上
    曾经的真缺陷都出在"Proxy 行记 bound_account_id"上:
    1. **换绑不解旧**:同一个号改成新 IP 时,旧 Proxy 行仍留着绑定,
       一个号有两条出口 → `proxy_of()` 靠 `.first()` 猜,同源校验/
       预热门禁随机看错一条。绑定在号侧后,"换绑"就是改一个字段,
       旧记录**结构性不可能**残留。
    2. **一个 IP 绑两个号无声改绑**:旧号悄悄变裸号。现在按平台查冲突,
       显式 409。
    3. **预热是谁的没法定义**:同一条 IP 现在可被两个平台各绑一个号,
       各号预热互不相干 —— `warmup_until` 必须跟着号走。

    重复绑同一条 = 幂等,**不重置** 48h 预热(页面上点错一次就白等两天)。
    """
    st = _settings()
    acc = db.get(Account, account_id)
    if acc is None:
        raise ValueError(f"账号 #{account_id} 不存在")
    url = normalize_proxy_url(proxy_url)
    row = db.scalars(select(Proxy).where(Proxy.url == url)).first()
    if row is None:
        row = Proxy(url=url, kind=url.split("://", 1)[0])
        db.add(row)
        db.flush()                       # 新行拿 id(下面幂等/冲突判断都要用)
    # ★ 重复绑同一条 = 幂等:**不许把 48h 预热重新计时**
    if acc.proxy_id == row.id:
        if acc.warmup_until is None:     # 历史数据:绑着但没有预热期,补一个
            acc.warmup_until = datetime.now() + timedelta(
                hours=st.proxy_warmup_hours)
            db.add(acc)
            db.commit()
        logger.info("账号#%s 重复绑定同一出口,预热不重置", account_id)
        return row
    # ★ 冲突判据 = **同平台**:这条出口上已有同平台的其他号才拒
    rival = db.scalars(select(Account).where(
        Account.platform == acc.platform,
        Account.proxy_id == row.id,
        Account.id != account_id)).first()
    if rival is not None:
        raise ProxyConflict(
            f"这个出口在同平台({acc.platform})已绑在账号 #{rival.id}"
            f"({rival.label}) 上(一 IP 每平台一号,同平台共用会连坐)"
            f" —— 要挪号,先在那边解绑")
    acc.proxy_id = row.id
    acc.warmup_until = datetime.now() + timedelta(hours=st.proxy_warmup_hours)
    row.kind = url.split("://", 1)[0]
    row.healthy = True
    row.fail_count = 0
    db.add(acc)
    db.add(row)
    db.commit()
    # ★ 换线即失效探针缓存(2026-11-24,审计 #8):上面幂等分支(同线重复绑)
    #   不经过这里,所以不会误清;真正换线才清。TTL 600s 内旧出口的结论
    #   绝不能替新出口站岗 —— 门禁(guest_ok/origin_ok)读的就是它。
    for _k in (f"origin:{account_id}", f"guest:{account_id}"):
        _PROBE_CACHE.pop(_k, None)
    # ★ 换线即重录同源基准(2026-11-09):Identity.egress_ip_at_login 记的
    #   是**上一条线**的出口 —— 不刷新的话同源校验拿旧线 IP 比新线,
    #   跨地区判定必然误杀(贴吧#4 实证:基准还挂在旧上海线 IP 上,
    #   门禁把已在新线养号一天的号拦死)。量失败就留空(校验自动放行,
    #   下次登录再录),不能因为探测抖动把绑定搞挂。
    try:
        ip = record_login_ip(db, account_id)
        if ip:
            db.commit()
            logger.info("同源基准已随换线刷新:账号#%s → %s", account_id, ip[:40])
    except Exception as exc:  # noqa: BLE001
        logger.warning("换线重录基准失败(不阻塞绑定): %s", exc)
    logger.info("代理已绑定账号#%s(%s),预热至 %s",
                account_id, acc.platform, acc.warmup_until)
    return row


def assign_free_proxies(db: Session, platform: str = "",
                        dry_run: bool = False) -> dict:
    """★ 给「裸号」(启用但 `proxy_id` 为空)一次性分配空闲出口。

    ## 为什么要有这个
    20 条 IP + 20 个号,在页面上要点 20 次;而漏配的号不会报错,它**静默共用
    本机出口** —— 每个号看起来都正常,一封全封。批量是安全属性,不是顺手。

    ## 纪律
    1. **逐条走 `bind_proxy`**,不许在这里再写一遍赋值:`同平台冲突 409` /
       `幂等不重置 48h 预热` 这些铁律都是真缺陷修出来的,复制一份就等于
       给自己留一个"批量路径上失效"的后门。
    2. **只发「没测过或测通」的出口**:`healthy is False` 或 `fail_count > 0`
       的一律跳过。把废 IP 塞给号,是让这个号白等 48h 预热之后发不出帖 ——
       比裸奔更坏,而且同样无声。
    3. **"空闲"按平台算**:一条出口只要目标平台上没有号绑着就算空闲
       (别的平台占着不妨碍);`platform` 为空(全平台批)时保守只派
       **完全没人用**的出口,不做跨平台拼桌。

    `dry_run=True` 只算不写:48h 预热一旦开始就收不回(虽然解绑能清),先让人
    看一眼"会配成什么样"再落库。
    """
    q = select(Account).where(Account.enabled.is_(True)).order_by(Account.id)
    if platform:
        q = q.where(Account.platform == platform)
    # ★ "裸号"的判据就是 `proxy_id is None`(绑定在号侧,单一来源,不用猜)
    bare = [a for a in db.scalars(q).all() if a.proxy_id is None]
    # 每条出口被哪些平台占着 → 空闲按平台算
    occupied: dict[int, set[str]] = {}
    for pid, plat in db.execute(
            select(Account.proxy_id, Account.platform).where(
                Account.proxy_id.is_not(None))).all():
        occupied.setdefault(int(pid), set()).add(plat)
    pool = list(db.scalars(select(Proxy).order_by(Proxy.id)).all())
    if platform:
        free_pool = [p for p in pool
                     if platform not in occupied.get(p.id, set())]
    else:
        free_pool = [p for p in pool if p.id not in occupied]
    good = [p for p in free_pool
            if not (p.healthy is False or int(p.fail_count or 0) > 0)]
    bad = [p for p in pool if p.healthy is False or int(p.fail_count or 0) > 0]

    assigned: list[dict] = []
    for acc, prox in zip(bare, good):
        if not dry_run:
            prox = bind_proxy(db, int(acc.id), prox.url)   # 逐条提交(禁长事务)
        assigned.append({"account_id": acc.id, "platform": acc.platform,
                         "label": acc.label, "proxy_id": prox.id,
                         "url": redact_proxy_url(prox.url)})
    left = [{"account_id": a.id, "platform": a.platform, "label": a.label}
            for a in bare[len(assigned):]]
    return {"dry_run": bool(dry_run), "platform": platform,
            "bare": len(bare), "free": len(free_pool), "healthy_free": len(good),
            "skipped_broken": len(bad),
            "skipped_broken_urls": [redact_proxy_url(p.url) for p in bad],
            "assigned": assigned, "n_assigned": len(assigned),
            "left_accounts": left,
            "left_free": len(good) - len(assigned)}


def probe_proxy(url: str, timeout: int = 10) -> tuple[bool, str]:
    """用这条代理量一次出口 IP。返回 (通不通, IP 或失败原因)。

    ★ 判据是"**经这条代理**能不能拿到自己的 IP",不是"端口能不能连"
    —— 端口通但认证错/上游挂了,一样是废 IP。
    """
    if not url:
        return False, "代理地址为空"
    ip = egress_ip(timeout=timeout, proxies=proxy_dict(url))
    if ip:
        return True, ip
    return False, "连不通(超时 / 认证失败 / 上游不可达)"


def probe_target_block(proxy_url: str, platforms: list[str],
                       timeout: int = 12) -> tuple[bool, str]:
    """经这条出口打一次**目标站的公开 API**，判断该 IP 是否进了反爬名单。

    返回 `(可用, 原因)`。`可用=True` 包含三种情况：平台正常应答、这条出口
    上没绑该平台的号（无需判）、以及**探针自身失败**（网络抖/超时）——
    最后一种按"未知"放行，与 `guest_ok` / `login_probe` 同纪律：
    **未知不许当坏**，否则一次抖动就把好出口摘掉。

    ★ 为什么必须单独探（2026-11-23）：`probe_proxy` 只量"能不能拿到自己的
      IP"，三条天星出口**全都拿得到**（面板 healthy=1），却在知乎 v4 接口上
      统一 `40353 / type=U4E3Z1`。代理健康 = 通路 + **平台接受**，缺后一半
      就是假绿 —— 假绿比红更贵，它让人从"账号被限"开始查。
    """
    url, referer = "", ""
    for plat in platforms or []:
        if plat in TARGET_PROBE:
            url, referer = TARGET_PROBE[plat]
            break
    if not url or not proxy_url:
        return True, ""

    plat = next(p for p in platforms if p in TARGET_PROBE)
    try:
        # ★ 必须用 curl_cffi + 浏览器 TLS 指纹：贴吧/百度对 python `requests`
        #   的 JA3 一律回 403（与 IP 无关），裸 requests 判出来的"出口脏"
        #   全是自己造成的（2026-11-23 实测：同一出口 `/mo/` 用 curl_cffi
        #   是 200、用 requests 是 403）。
        from curl_cffi import requests as creq

        r = creq.get(url, timeout=timeout, impersonate="chrome131",
                     headers={"User-Agent": request_context(None).ua,
                              "Accept": "application/json, text/plain, */*",
                              "Accept-Language": "zh-CN,zh;q=0.9",
                              "Referer": referer},
                     **({"proxies": proxy_dict(proxy_url)} if proxy_url else {}))
    except Exception as exc:  # noqa: BLE001 - 探针失败不判死
        logger.info("出口×%s 目标站探针不可达(不判死): %s", plat, str(exc)[:80])
        return True, ""

    if r.status_code == 200:
        # ★ 200 也可能是挑战页：平台 302 到 `/account/unhuman?type=...`，
        #   跟着跳完拿到的是 HTTP 200 的 HTML 验证页。判据要求"HTML 开头 +
        #   带反爬标记"两个条件同时成立 —— 单看 marker 会误杀正常 JSON
        #   （比如某条数据里带"验证"二字），单看 HTML 又会误杀正经页面。
        head = (r.text or "")[:400]
        low = head.lower()
        if low.lstrip().startswith("<") and any(m in low for m in _BLOCK_MARKERS):
            logger.warning("出口 %s 在 %s 拿到验证页(HTTP 200)：%s",
                           proxy_url.split("@")[-1], plat, head[:120])
            return False, f"{plat} 返回验证页（该出口未放行）"
        return True, ""
    body = (r.text or "")[:400]
    if r.status_code in (401, 403, 412) or any(m in body for m in _BLOCK_MARKERS):
        logger.warning("出口 %s 被 %s 拒绝(HTTP %s)：%s",
                       proxy_url.split("@")[-1], plat, r.status_code, body[:120])
        return False, f"{plat} 拒绝该出口(HTTP {r.status_code})"
    # 5xx / 404 / 429 / 432(微博限流) 之类不构成"IP 被拉黑"的证据 → 未知，放行
    return True, ""


def proxy_ready(db: Session, account_id: int) -> tuple[bool, str]:
    """发帖前校验:绑了代理就必须过预热期(预热在号侧 `Account.warmup_until`)。"""
    acc = db.get(Account, account_id)
    if acc is None or acc.proxy_id is None:
        return True, ""                      # 没绑代理 = 用本机出口,不做预热要求
    row = db.get(Proxy, acc.proxy_id)
    if row is None:
        return True, ""                      # 绑的出口行已不存在 → 视为未绑
    if not row.healthy:
        return False, "代理不健康"
    if not acc.proxy_warmed_up:
        left = (acc.warmup_until or datetime.now()) - datetime.now()
        return False, f"代理预热中(剩 {left.total_seconds() / 3600:.1f}h)"
    return True, ""


# ============================ 探针(带缓存) ============================

def _cached(key: str, ttl: float, fn) -> tuple[bool, str]:
    with _PROBE_LOCK:
        hit = _PROBE_CACHE.get(key)
        now = time.time()
        if hit and hit[0] > now:
            return hit[1]
        res = fn()
        _PROBE_CACHE[key] = (now + ttl, res)
        return res


def guest_probe(url: str = "https://tieba.baidu.com", timeout: int = 10,
                ctx: RequestContext | None = None) -> str:
    """★ 出口门禁:发一枚**不带登录态**的游客请求,确认出口干净。

    `ctx` 传了就走该账号的代理 —— 因为要验的正是"这个出口"干不干净,
    不是本机出口。

    ★ 走统一 HTTP 出口(带 TLS 指纹):这枚请求就打在**目标平台**首页上,
    同一条 IP 上一会儿 Python 指纹(游客探针)一会儿 Chrome 指纹(养号/发帖),
    本身就是不一致特征。

    返回**三态**(2026-11-11 改,原来是 bool):
      - `"ok"`      干净(拿到了 < 400 的响应)
      - `"dirty"`   平台**明确拒了**(4xx/5xx)—— 这是"出口被标记"的信号
      - `"unknown"` **探不通**(连不上/超时)—— 线路抖动,不代表出口脏

    ★ 为什么必须分:以前 4xx 与"连不上"都返回 False,`guest_ok` 再统一
      报"游客探针失败,出口不干净"。11-11 贴吧出口瞬断(养号那边同时
      40s 超时),彩排据此判"出口不干净" → 任务**挂起 6h** —— 一次线路
      抖动把整条发布线停到晚上。这与盘链闸当年"『夸克 Cookie 已失效』
      含『失效』→ 全库链判死"是同一个病:**未知 ≠ 坏**,旁路检查不许
      变成单点。第一次重试 2026-11-09 就加了,但当时只是"再试一次",
      没有把结论分开 —— 重试完仍旧一律 False。
    """
    from app.infra.http import get

    if ctx is None:
        ctx = request_context(None)
    for attempt in (1, 2):
        try:
            r = get(ctx, url, timeout=timeout)
            if r.status_code < 400:
                return "ok"
            logger.warning("游客探针返回 %s,判定出口不干净", r.status_code)
            return "dirty"
        except Exception as exc:  # noqa: BLE001
            if attempt == 2:
                logger.warning("游客探针不可达(已重试;这是线路问题,"
                               "不代表出口被标记): %s", exc)
                return "unknown"
            time.sleep(1.5 + attempt)
    return "unknown"


def guest_ok(acc: Account, ctx: RequestContext) -> tuple[bool, str]:
    """带缓存的游客探针。★ 门禁每轮都跑,不能每轮都真发请求。

    ★ 三态处置(2026-11-11):
      - `ok`      → 放行
      - `dirty`   → **拦**(平台明确拒了,出口真被标记)
      - `unknown` → **放行 + 告警**。"探不通"是线路问题,不是出口问题;
        真要拦,后面真实发帖会自带准确信号。**未知不许当坏**,与
        `login_probe`(unknown 永不等于 lost)、盘链闸(unknown 放行)同纪律。
    """
    st = _settings()
    if not st.egress_probe_enabled:
        return True, ""
    url = HOME_URL.get(acc.platform, "https://tieba.baidu.com")
    state = _cached(f"guest:{acc.id}", st.egress_probe_ttl_s,
                    lambda: (guest_probe(url, st.egress_probe_timeout, ctx),
                             ""))[0]
    if state == "ok":
        return True, ""
    if state == "dirty":
        return False, "出口被平台标记(游客请求被拒)"
    logger.warning("出口探针不可达(账号#%s)—— 按『未知』放行,不当出口脏",
                   acc.id)
    return True, "出口探针不可达(线路抖动,未确认干净)"


def _egress_region(s: str) -> str:
    """从出口探测串里抠「省+市」。两种格式都兜:
    - '当前 IP：1.2.3.4  来自于：中国 上海 上海  电信' → '上海 上海'
    - '中国 广东 广州 电信' → '广东 广州'
    抠不出来返回空串(调用方退回整串严格比对)。
    ★ 为什么按地区不按 IP(2026-11-09):天星隧道代理的出口 IP 会周期
      轮换(同地区换 IP 是产品特性),静态 IP 时代的"IP 严格相等"会把
      隧道代理的号永久拦死(#39/#41 门禁预检双双撞死在这)。账号会话
      风控真正在意的是"别一会儿上海一会儿广东",同地区换 IP 不构成
      异地登录信号。
    """
    if "来自于" in s:
        s = s.split("来自于", 1)[1]
    isp = ("电信", "联通", "移动", "广电", "长城宽带", "宽带", "铁通")
    toks = [t for t in s.replace("：", " ").split() if t]
    toks = [t for t in toks if not any(t.endswith(i) for i in isp)]
    toks = [t for t in toks if t != "中国"]
    region = " ".join(toks[:2])              # 省 + 市
    if not region or any(c.isdigit() for c in region):
        return ""                            # 裸 IP/解析不出 → 退回严格比对
    return region


def verify_same_origin(db: Session, account_id: int) -> tuple[bool, str]:
    """★ 校验"当前出口 == 登录时的出口"。不一致说明换 IP 了,会话大概率已失效。

    ⚠️ 以前这里用 `egress_ip()` 不传代理 → 量到的是**本机**出口;而带代理的号
    实际流量走代理。于是"登录时本机 IP == 运行时本机 IP"永远成立 ——
    **同源校验在带代理的场景下形同虚设**(典型的假功能:看着有,其实没校验)。
    现在两边都**通过该号绑定的代理**去量。

    ★ 口径修正(2026-11-09):隧道代理(天星)出口 IP 周期轮换是产品特性,
      比对口径从「IP 严格相等」升级为「**同地区**」—— 省+市一致视为同源
      (顺手把基准刷新成当前 IP,账面不再停留在旧 IP),跨地区才算换线
      拦下。格式解析不了的老数据退回整串严格比对,行为兼容。
    """
    row = db.scalars(select(Identity).where(
        Identity.account_id == account_id)).first()
    if not row or not row.egress_ip_at_login:
        return True, ""                      # 没记录就不校验
    p = proxy_of(db, account_id)
    cur = egress_ip(proxies=proxy_dict(p.url) if p else None)
    if not cur:
        return True, ""                      # 探测失败不误判
    base = row.egress_ip_at_login
    r_base, r_cur = _egress_region(base), _egress_region(cur)
    if r_base and r_cur:
        if r_base == r_cur:
            if cur != base:                  # 同地区换 IP:刷新基准,放行
                row.egress_ip_at_login = cur
                db.add(row)
                logger.info("出口同地区轮换(%s),基准已刷新:%s → %s",
                            r_cur, base[:30], cur[:30])
            return True, ""
        return False, f"出口跨地区变更:{base} → {cur}"
    if cur != base:                          # 解析不了,退回严格比对
        return False, f"出口已变:{base} → {cur}"
    return True, ""


def origin_ok(acc: Account) -> tuple[bool, str]:
    """带缓存的同源校验。"""
    st = _settings()
    if not st.egress_probe_enabled:
        return True, ""
    db, owned = _db_of(acc)
    try:
        return _cached(f"origin:{acc.id}", st.egress_probe_ttl_s,
                       lambda: verify_same_origin(db, int(acc.id)))
    finally:
        if owned:
            db.close()


def record_login_ip(db: Session, account_id: int) -> str:
    """登录成功时调用:把当前出口记进存档,作为后续同源校验的基准。

    ★ 量的是**这个号绑定的代理**的出口(没绑代理才是本机)。与 `verify_same_origin`
    口径必须一致 —— 一个走代理一个走本机,校验就永远通过,等于没校验。

    ⚠️ 顺便说明"cookie 登录"的正确顺序:**先绑代理,再抓 cookie**。
    反过来的话,这里记下的是本机 IP,而运行时走代理 → 门禁判"出口已变"一直拦,
    人只能重新登录 + 重新 seal。
    """
    p = proxy_of(db, account_id)
    ip = egress_ip(proxies=proxy_dict(p.url) if p else None)
    if not ip:
        return ""
    row = db.scalars(select(Identity).where(
        Identity.account_id == account_id)).first()
    if row is None:
        row = Identity(account_id=account_id)
    row.egress_ip_at_login = ip
    db.add(row)
    db.commit()
    return ip


def seal_login(db: Session, account_id: int, ua: str = "", ip: str = "",
               mobile: bool = False) -> dict:
    """★ 登录现场封印:把**浏览器真实 UA** 与当时的出口 IP 一起存进存档。

    redian 那次"新号活不过一天"的根因就是登录用 Edge 154、采集用硬编码 Chrome 138。
    正解不是把版本号改对(下次升级又会漂),而是**登录时把真实值存下来**。
    """
    from app.infra.identity import (build_client_hints, impersonate_for,
                                       normalize_ua, save_identity)

    data: dict = {}
    if ua:
        ua = normalize_ua(ua)
        data["ua_mobile" if mobile else "ua"] = ua
        data["impersonate"] = impersonate_for(ua)
        if not mobile:
            hints = build_client_hints(ua)
            data["sec_ch_ua"] = hints["sec-ch-ua"]
            data["sec_ch_ua_platform"] = hints["sec-ch-ua-platform"]
    if data:
        save_identity(db, account_id, data)
    # ★ 2026-10-30 修:以前只要调用方传了 `ip`,就直接 `ip or record_login_ip(...)`
    #   把测量**跳过**了 —— 而传进来的往往是 `egress_ip()` 的人话串
    #   ("当前 IP：… 来自于：…"),既不落库、又让同源校验拿到一个
    #   永远不会被写入的假基准(Identity.egress_ip_at_login 恒为空 ⇒
    #   `verify_same_origin` 直接放行,门禁形同虚设)。
    #   现在一律**按本号代理重测并落库**:登录刚发生,重测一次换来的是
    #   与 `verify_same_origin` **同一口径**的基准,这比省一个请求重要。
    measured = record_login_ip(db, account_id)
    ip = measured or ip
    _PROBE_CACHE.pop(f"origin:{account_id}", None)
    _PROBE_CACHE.pop(f"guest:{account_id}", None)
    logger.info("账号#%s 登录现场已封印:UA=%s… IP=%s", account_id,
                (ua or "")[:40], ip or "(未取到)")
    return {"ua": ua, "ip": ip}


def _settings():
    from config.settings import get_settings

    return get_settings()
