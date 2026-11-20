"""草稿投放的唯一入口 —— 把「投到草稿箱」和「走哪条技术路线」解耦。

## 为什么需要这一层（2026-10-22 架构审查的结论）

项目里有两条**完全独立**的投放实现, 各自成体系, 连返回类型都不一样:

    ① publishers/wechat_draft.py  官方 API (draft/add)
       需要 AppSecret —— 管理员实名 + 扫码才能启用, 每个号各配一套
       失败用**异常**(DraftError / NotConfigured)表达
       有链接审计、封面自动上传、草稿箱容量预检

    ② publishers/mp_draft.py      自研 mp 后台 (operate_appmsg)
       需要 cookie 登录态 —— 扫码即可, 运营者身份就够, 不需要管理员
       失败用 DraftResult.ok=False 表达
       无链接审计、封面要 CDN URL

**但 6 个自动投放点(CLI / runner / scheduler / nurture / Web)全都写死走 ①。**
实测库里的状态: `accounts` 表 **0 行**(个人号未实名根本拿不到 AppSecret),
`mp_accounts` 表 **2 行**(两个号 cookie 都在)。
⇒ 所有自动投放必然抛 NotConfigured, 而唯一能用的 ② 只有手工命令 `main.py mpdraft` 有入口。

这一层就是补上缺失的**能力路由**: 谁有能力用谁, 都没能力才报错, 并把两边的
返回类型/错误约定统一成 ① 的口径 —— 这样调用方一行都不用改。

## 用法

    from publishers import dispatch
    res = dispatch.push_draft(title=..., html=..., digest=..., my_links=..., account_id=...)
    # res.media_id / res.account_name / res.message 都有; 失败抛 DraftError

## 已落实的约束

* **链接审计在路由之上做一次**, 不论文档最终走哪条路。稿子里只允许出现我们自己的
  网盘链接, 这是变现入口, 不能因为"走了另一条实现"就绕过。
* **指定了号就不许改投**: `account_id=2` 而 2 号没有登录态时, 直接报错,
  绝不悄悄退回默认号 —— 那会把稿子投到错的账号里。
"""
from __future__ import annotations

import re
from pathlib import Path

from core import accounts as _accounts
from core.log import log as _log
from publishers import mp_draft, mp_store, wechat_draft
from publishers.wechat_draft import DraftError, DraftResult, NotConfigured

#: 强制指定路线(排障用): "official" / "cookie" / None(自动)
ROUTE_OFFICIAL = "official"
ROUTE_COOKIE = "cookie"


def _official_account(account_id: int | None):
    """能走官方 API 的号, 没有就 None。

    ★ 这里不用 accounts.resolve() —— 它会把"不存在的 id"退回默认账号,
      于是 account_id=7(不存在) 会被静默投到默认号里。投放不能有这种模糊。
    """
    if account_id is None:
        a = _accounts.default_account()
    else:
        a = _accounts.get(int(account_id))
    return a if (a and a.configured) else None


def _cookie_account(account_id: int | None):
    """有 mp 后台登录态的号, 没有就 None。同样不许退回默认号。

    ★ 必须查 configured(cookies 与 bizuin 都齐): mp_accounts 里可能存在
      "登录到一半就中断"的空记录, 只看有没有这行会把空壳当可用。
    ★ account_id=0 归一成 None(默认号): 0 是 CLI 的"没指定"默认值
      (`cron`/`decide` 的 `--account default=0`), 不是任何真实号的 id。
      两套账号表(accounts 的 env 虚拟号 / mp_accounts)里 0 都不是可投的 mp 号,
      不归一就会全员挂在"影子号 0"上: 出稿记 0、投放报 NotConfigured、
      mark_pushed 登记 0 而防重投按真实号反查 → 同一篇反复投进同一个号。
      5 号矩阵下这是必须堵住的口子。
    """
    if account_id in (None, 0):
        a = mp_store.default()
    else:
        a = mp_store.get(int(account_id))
    return a if (a and a.configured) else None


def route_of(account_id: int | None = None) -> str:
    """这个号会走哪条路。给 CLI/Web 展示用, 也方便诊断。"""
    if _official_account(account_id):
        return ROUTE_OFFICIAL
    if _cookie_account(account_id):
        return ROUTE_COOKIE
    return ""


def _target_id(account_id: int | None) -> int:
    """这个 account_id 最终会落到哪个号的 id 上(两条路取其一)。

    ★ account_id=0 会经 _cookie_account 归一成默认 mp 号 —— 所以这里传 0
      拿到的是默认号的真实 id(如 1), 不是 0。防重复投按这个值反查
      pushed_accounts, 两边必须都是真实号 id 才对得上。
    """
    a = _official_account(account_id) or _cookie_account(account_id)
    return int(getattr(a, "id", 0) or 0) if a else 0


def _pushed_to(source: str) -> set[int]:
    """这篇 HTML 已经投过哪些号 —— 从 rewrite_tasks.pushed_accounts 反查。

    ★ 为什么按 html_path 反查而不是让调用方传 article_id: html_path 在库里是唯一的
      (实测无重复), 而且调用方手上本来就有它。传 article_id 会让每个调用点多一层查询。
    """
    try:
        from core import db

        with db.session() as c:
            row = c.execute(
                "SELECT pushed_accounts FROM rewrite_tasks WHERE html_path=? LIMIT 1",
                (source,)).fetchone()
    except Exception:  # noqa: BLE001 - 查不到就当没投过, 不能因为这个挡住投放
        return set()
    if not row:
        return set()
    # ★ 必须走 db.pushed_ids 统一解析: 库里同时存在 "1" 和 "1:100000051" 两种写法,
    #   这里以前自己写了个 isdigit() 判断, 带冒号的历史记录直接被漏掉,
    #   等于那两条的"已投过"事实不存在 —— 防重复对它们完全失效。
    return db.pushed_ids(str(row[0] or ""))


def _no_route_hint(account_id: int | None) -> str:
    """两条路都走不通时, 告诉用户具体该补什么。"""
    who = f"账号 id={account_id}" if account_id is not None else "默认账号"
    return (
        f"{who} 两条投放路线都不可用:\n"
        f"  ① 官方 API —— 缺 AppSecret。需要管理员实名后在\n"
        f"     https://developers.weixin.qq.com/platform/ → 我的业务与服务 → 公众号\n"
        f"     → 基础信息 → 开发密钥 启用(只显示一次), 再 `python main.py account add`\n"
        f"  ② mp 后台 —— 缺 cookie 登录态。扫码即可, 不需要管理员:\n"
        f"     `python main.py mplogin --name 号A`\n"
        f"二选一补上就能投。只想手工投单篇可以用 `python main.py mpdraft <html>`。"
    )


# ---------------------------------------------------------------- 封面
def _cover_url(acct, cover: str) -> str:
    """本地封面 → 微信 CDN URL; 已经是 http(s) 就原样用。

    ★ mp 后台那条路的 cover 是 cdn_url0, 必须是外链, 传本地路径没用。
      上传失败不阻断投放 —— 草稿没封面能发, 没正文不能发。
    """
    cover = (cover or "").strip()
    if not cover:
        return ""
    if cover.startswith(("http://", "https://")):
        # ★ resolve_cover() 是从 HTML 里抠出来的, 常带 HTML 转义(&amp;)。
        #   原样丢给微信等于给了个坏 URL, 封面直接失效, 而且报错完全看不出是转义问题。
        return cover.replace("&amp;", "&")
    p = Path(cover)
    if not p.is_file():
        return ""
    try:
        # ★ 必须用 upload_cdn_image(new `uploadimg2cdn`): 老的 upload_image
        #   走 `uploadimg2img`, 微信已 404。用错端点 → 本地生成封面全部传不上去
        #   → 旧兜底去草稿箱随便借一张 → 封面和文章对不上(实测 100000063)。
        r = mp_draft.upload_cdn_image(acct, p.read_bytes(), p.name)
    except Exception as e:  # noqa: BLE001 - 封面失败不许拖垮投放
        _log(f"  ! 封面上传异常(草稿将无封面): {e}")
        return ""
    if not r.ok or not str(r.media_id).startswith(("http://", "https://")):
        _log(f"  ! 封面上传失败(草稿将无封面): {r.step} {r.error}")
        return ""
    return r.media_id


# ---------------------------------------------------------------- 正文图
_IMG_TAG = re.compile(r'<img\b[^>]*\bsrc=["\']([^"\']+)["\'][^>]*/?>', re.IGNORECASE)
# 已是网络地址的不用传: mmbiz 是微信自家 CDN, 其它外链微信会自己抓
_NET_SRC = re.compile(r"^(?:https?:)?//|^data:", re.IGNORECASE)


def _upload_body_images(acct, html: str) -> tuple[str, int, int]:
    """把正文里的**本地**图片传到微信图床, 换成本地→CDN 链接。

    为什么必须做: 原文 0 图时 pipeline 会生成一张"内容速览卡"(本地 jpg),
    `mp_draft` 只会把 HTML 原样塞进 content0 —— 本地路径在手机上就是裂图。
    只处理本地文件, 外链一律不碰(原图本来就是 mmbiz, 传一遍纯属浪费)。

    ★ **传不上去的图必须从正文里删掉, 不能留着**。留着的后果是草稿里一个裂图
      图标, 比没有图更难看, 而且用户不知道是接口问题还是自己网络问题。
      删掉只是"回到无图", 和改造前的老行为一致, 不算退步。

    返回 (新 html, 成功数, 失败数)。
    """
    srcs = [m.group(1) for m in _IMG_TAG.finditer(html)]
    local = [u for u in dict.fromkeys(srcs) if not _NET_SRC.match(u)]
    if not local:
        return html, 0, 0
    ok = fail = 0
    for u in local:
        p = Path(u)
        try:
            if not p.is_file():
                raise FileNotFoundError(f"文件不存在: {u[:80]}")
            r = mp_draft.upload_image(acct, p.read_bytes(), p.name)
            if not r.ok or not r.media_id:
                raise RuntimeError(f"{r.step}: {r.error}")
            if not r.media_id.startswith(("http://", "https://")):
                # 拿到 fileid 之类的非地址说明接口变过了, 塞进 src 一样是裂图
                raise RuntimeError(f"返回值不是网址: {r.media_id[:40]}")
        except Exception as e:  # noqa: BLE001 - 单张失败不许拖垮整篇
            fail += 1
            _log(f"  ! 正文图上传失败, 已从正文移除该图({e}): {u[:70]}")
            html = _IMG_TAG.sub(
                lambda m: "" if m.group(1) == u else m.group(0), html)
            continue
        html = html.replace(u, r.media_id)
        ok += 1
    if fail and not ok:
        _log("  ! 本篇所有本地配图都没能上传 —— 草稿将是无图版。"
             "mp 后台的正文图接口(/cgi-bin/uploadimg2img)已下线, "
             "要带图只能走官方 API 路线(需 AppSecret)。")
    return html, ok, fail


def _fallback_cover(acct, title: str, digest: str = "") -> str:
    """封面缺失时按**标题**生成一张并上传 CDN。

    ★ 绝不再"借同号草稿箱里任意一张封面"。旧实现 `pick_account_cover` 按
      `len(title)` 取下标, 实测把「汽水音乐下载」的封面配给了「手机调成灰度
      模式」的稿子、把某设计号的关注横幅配给了 Win11 稿 —— 封面和文章毫无关系,
      比没有封面更糟。按标题生成的封面上写的就是本文标题, 不可能配错。
    生成或上传失败返回空串：宁可无封面, 也不要错封面。
    """
    from pipeline import cover_pick

    cp = cover_pick.make_cover_file(title, digest)
    if not cp:
        return ""
    try:
        data = Path(cp).read_bytes()
    except Exception as e:  # noqa: BLE001
        _log(f"  ! 标题封面读取失败(草稿将无封面): {e}")
        return ""
    try:
        r = mp_draft.upload_cdn_image(acct, data, Path(cp).name)
    except Exception as e:  # noqa: BLE001 - 兜底失败也不阻断投放
        _log(f"  ! 标题封面生成后上传异常(草稿将无封面): {e}")
        return ""
    if not r.ok or not str(r.media_id).startswith(("http://", "https://")):
        _log(f"  ! 标题封面生成后上传失败(草稿将无封面): {r.step} {r.error}")
        return ""
    _log("  · 封面兜底: 按标题生成")
    return r.media_id


# ---------------------------------------------------------------- 投放
def _via_cookie(acct, title: str, html: str, digest: str, author: str,
                cover: str) -> DraftResult:
    """走 mp 后台。把 DraftResult(ok/step/error) 翻译成上层认的异常口径。"""
    html, n_ok, n_fail = _upload_body_images(acct, html)
    if n_ok or n_fail:
        _log(f"  · 正文图: {n_ok} 张已转微信 CDN"
             + (f", {n_fail} 张失败" if n_fail else ""))
    r = mp_draft.create_draft(
        acct, title, html, digest=digest, author=author,
        cover_url=_cover_url(acct, cover) or _fallback_cover(acct, title, digest),
    )
    if not r.ok:
        raise DraftError(f"[mp后台] {r.step}: {r.error}"
                         + (f"\n  → {r.hint}" if r.hint else ""))
    return DraftResult(
        media_id=r.media_id,
        title=title,
        verified=True,          # 能拿到 media_id 就是后台真建成功了
        message=f"草稿已创建(经 mp 后台/{r.via or 'http'})",
        account_id=int(acct.id or 0),
        account_name=acct.name,
    )


def push_draft(
    title: str,
    html: str,
    digest: str = "",
    author: str = "",
    cover: str = "",
    source_url: str = "",
    my_links: list[str] | None = None,
    account_id: int | None = None,
    dry_run: bool = False,
    prefer: str | None = None,
    source: str = "",
    force: bool = False,
    article_id: int = 0,
) -> DraftResult:
    """投放草稿箱。**只建草稿, 绝不群发。**

    参数含义与 wechat_draft.push_draft 完全一致, 可以直接替换调用。
    prefer: 强制路线("official"/"cookie"), 只在排障时用, 正常留空走自动路由。
    source: 稿件的 HTML 路径。给了就自动查库防重复投(推荐所有调用方都传)。
    force:  确实要在同一个号里再建一份时传 True。
    """
    # 出口隔离: 多号共用本机 IP 时按 EGRESS_GUARD 拦。放在路由之前，
    # 因为官方 API 路和 cookie 路都会用这个出口。
    from pipeline import egress

    ok, why = egress.guard(_target_id(account_id), force=force)
    if not ok:
        raise DraftError(f"出口隔离: {why}")

    # 审计放在路由之前 —— 不论文档走哪条路, 这一闸都必须过
    wechat_draft.audit_links(title, digest, html, my_links)

    # ★ 内容红线最后一闸: 源标题放行不代表成稿标题放行(模型会把"388页"写进新标题)。
    #   库里的历史成稿也可能是在规则收紧前生成的, 批量投放时必须在这里兜住。
    from pipeline import filters

    ban = filters.blocked_reason(title)
    if ban:
        raise DraftError(f"内容红线: {ban} —— 已拒绝投放({title[:40]})")

    # 防重复投: 同一个号重复建会白占草稿箱额度(上限 100 条), 后台也难分辨新旧。
    # ★ 这道检查原先只在手工命令里(main.py::_prior_draft), 自动投放/网页一直缺 ——
    #   实测号B 草稿箱里就躺着两条同标题的重复草稿(100000825 / 100000830)。
    #   下沉到这里, 所有入口共享。
    if source and not force:
        tid = _target_id(account_id)
        if tid and tid in _pushed_to(source):
            raise DraftError(
                f"这篇已经投过账号 id={tid} 了, 重复建会在同一个号里出现两份一样的草稿。\n"
                f"  确需再建一份: 传 force=True（CLI 用 --force）"
            )

    # 发布闸门：安装版必须先从云端拿到绑定本机/内容/文章的授权令牌。
    # ★ 这一步在真正建草稿之前，卡密被禁用/过期/换机/内容改过都会在这里被拒；
    #   开发环境 LICENSE_ENFORCE=0，不联网。
    try:
        from config.settings import settings
        from core import cloud_license

        if settings.license_enforce and not dry_run:
            cloud_license.publish_authorize(
                title, html, account_id=int(_target_id(account_id) or 0),
                article_id=int(article_id or 0))
    except DraftError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise DraftError(f"云端发布授权失败: {exc}") from exc

    official = _official_account(account_id)
    if official and prefer != ROUTE_COOKIE:
        # 官方路自带 dry_run / 草稿箱容量预检 / 封面自动上传, 原样透传即可。
        # my_links 传 None: 审计上面已经做过, 不必让官方路再扫一遍。
        return wechat_draft.push_draft(
            title=title, html=html, digest=digest, author=author,
            cover=cover, source_url=source_url, my_links=None,
            dry_run=dry_run, account_id=account_id,
        )

    cookie = _cookie_account(account_id)
    if cookie and prefer != ROUTE_OFFICIAL:
        if dry_run:
            # cookie 路线没有 dry-run 能力, 别拿"预演"当"发出去"
            return DraftResult(
                title=title, account_id=int(cookie.id or 0),
                account_name=cookie.name,
                message=f"[dry-run] 将经 mp 后台建草稿: {title} "
                        f"({cookie.name}, 正文 {len(html)} 字符)")
        return _via_cookie(cookie, title, html, digest, author, cover)

    raise NotConfigured(_no_route_hint(account_id))


def list_route_summary() -> list[dict]:
    """当前所有号的投放能力 —— 给 `main.py check` / Web 状态页用。"""
    out: list[dict] = []
    for a in _accounts.list_accounts():
        if a.configured:
            out.append({"id": a.id, "name": a.name, "route": ROUTE_OFFICIAL,
                        "note": "官方 API(AppSecret 齐)"})
    for m in mp_store.list_enabled():
        out.append({"id": m.id, "name": m.name, "route": ROUTE_COOKIE,
                    "note": "mp 后台(cookie 登录态)"})
    return out
