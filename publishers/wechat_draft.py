"""公众号草稿箱投放器 —— 只建草稿, 绝不群发

接口链路(官方 API):
  1. GET  /cgi-bin/token                      → access_token(7200s, 本地缓存)
  2. POST /cgi-bin/media/uploadimg            → 正文图片 CDN 链接(不占永久素材名额)
  3. POST /cgi-bin/material/add_material      → 封面 thumb_media_id
  4. POST /cgi-bin/draft/add                  → 创建草稿(★终点)
  5. POST /cgi-bin/draft/batchget             → 回读核验

**不会调用** /cgi-bin/freepublish。群发是人工在后台点的事, 代码里没有这条路。
如需群发, 必须显式设置 WX_ALLOW_FREEPUBLISH=1 并自行实现, 这里刻意不提供。

参考实现: wangpan(publishers/wechat) · wenyan-mcp · wechat-draft-publisher
前置条件: 已认证订阅号/服务号 + 服务器出口 IP 加入公众号后台白名单
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path

import requests

from typing import Any

from config.settings import settings
from core import accounts, metrics
from core.log import log as _log
from publishers import wx_errors

# 默认直连微信官方; 配了 WX_API_BASE 才改走反代(见 settings.wx_api_base 的警告)。
API = (settings.wx_api_base or "https://api.weixin.qq.com").rstrip("/")

# 公众号草稿箱硬上限: 满了 draft/add 直接失败(报错信息还很难懂),
# 所以投递前先问一下条数, 别等白跑一趟才告诉用户。
# ★ 这是**每个账号各自** 100 条, 不是全局。
DRAFT_LIMIT = 100
_DRAFT_WARN_AT = 90
# key = 账号 id (不是 appid: 换了 appid 旧素材本来也要重传)
_TOTAL_CACHE: dict[str, float] = {"acct": -1.0, "n": -1.0, "t": 0.0}
_TOTAL_TTL = 600


def _req(method: str, url: str, **kw):
    """所有对 api.weixin.qq.com 的调用都走这里, 顺带计量。

    ★ 用 requests.get / requests.post 而不是 requests.request ——
      测试里 patch 的正是这两个属性, 换成 request 会让 mock 失效、真发网络请求。
    """
    fn = requests.get if method.upper() == "GET" else requests.post
    # 出口走固定 IP 的代理机(根治 40164)。HTTPS 走 CONNECT 隧道, 中转看不到明文。
    if settings.wx_proxy and "proxies" not in kw:
        kw["proxies"] = {"http": settings.wx_proxy, "https": settings.wx_proxy}
    try:
        r = fn(url, **kw)
    except Exception:
        metrics.bump("wx_api", ok=False)
        raise
    metrics.bump("wx_api")
    return r


TOKEN_CACHE = Path(__file__).resolve().parent.parent / "data" / ".wx_token.json"
# 封面素材复用表: sha1(图片内容) → media_id。
# ★ 为什么需要: draft/add 的 thumb_media_id 必须是**永久素材**, 而 add_material
#   每调一次就在永久素材库里多占一个名额(图片类上限 5000)。同一张封面被反复投递
#   (多版试验/失败重投/rescan 后重发)会成倍消耗额度, 所以按内容 hash 复用。
MATERIAL_CACHE = Path(__file__).resolve().parent.parent / "data" / ".wx_material.json"
_MATERIAL_MAX = 600

_IMG_SRC_RE = re.compile(r'<img\b[^>]*\bsrc=["\']([^"\']+)["\'][^>]*/?>', re.IGNORECASE)


class DraftError(Exception):
    pass


class NotConfigured(DraftError):
    pass


@dataclass
class DraftResult:
    media_id: str = ""
    title: str = ""
    img_replaced: int = 0
    verified: bool = False
    message: str = ""
    account_id: int = 0
    account_name: str = ""


def _acct(account_id: int | None) -> accounts.Account:
    """取账号 —— 宽松版, 没配凭证时给占位账号。

    只用于**不需要真的发请求**的地方(素材缓存路径、dry-run 预演、UI 展示)。
    """
    return accounts.resolve(account_id) or accounts.placeholder()


def _acct_required(account_id: int | None) -> accounts.Account:
    """取账号 —— 严格版, 凭证不全直接报错。所有真调接口的路径都用这个。"""
    a = accounts.resolve(account_id)
    if a is None or not a.configured:
        raise NotConfigured(
            "没有可用的公众号凭证。请在网站「设置自检 → 公众号账号」里添加一个账号, "
            "或者在 .env 填写 WX_APPID / WX_APPSECRET, "
            "并把本机出口 IP 加入该账号后台的「IP白名单」"
        )
    return a


def _token_file(a: accounts.Account) -> Path:
    """token 按账号分文件。

    ★ access_token 是账号级的: 两个号共用一个缓存文件会互相踢下线
      (新 token 一生效, 旧的就失效)。
    """
    if a.source == "env":
        return TOKEN_CACHE
    return TOKEN_CACHE.with_name(f".wx_token_{a.id}.json")


def _material_file(a: accounts.Account) -> Path:
    """封面素材表按账号分文件。

    ★ media_id 是账号级的: A 号上传的封面拿到 B 号会用不了(errCode 40007),
      共用一张表会让 B 号一直命中一个无效 id、白失败一次。
    """
    if a.source == "env":
        return MATERIAL_CACHE
    return MATERIAL_CACHE.with_name(f".wx_material_{a.id}.json")


def token_cached(account_id: int | None = None) -> bool:
    """这个号本地是否有 token 缓存(只查文件, 不联网)。"""
    a = _acct(account_id)
    return _token_file(a).exists()



def resolve_cover(html_path: str, images: list[str] | None = None) -> str:
    """决定用哪张图当封面。优先级: 指定图 > 成品 HTML 首图 > 生成的封面图。

    公众号草稿没封面, 在会话列表/转发卡片里就是一块灰, 点击率明显吃亏。
    必须能从"成品 HTML"反解首图——控制台投草稿时手里只有 html_path,
    拿不到原文图片列表, 少了这步有图的稿子反而会没封面。
    """
    if images:
        return images[0]
    if not html_path:
        return ""
    p = Path(html_path)
    # 1) 直接从成品里取第一张图(控制台投放路径唯一能拿到的信息)
    try:
        if p.exists():
            m = _IMG_SRC_RE.search(p.read_text(encoding="utf-8"))
            if m:
                return m.group(1)
    except Exception:  # noqa: BLE001
        pass
    # 2) 原文无图时用 pipeline 生成的封面(约定 <stem>_cover.jpg)
    cp = p.with_name(p.stem + "_cover.jpg")
    return str(cp) if cp.exists() else ""


def _require_cred(account_id: int | None = None) -> tuple[str, str]:
    """兼容旧调用: 返回 (appid, secret)。"""
    a = _acct_required(account_id)
    return a.appid, a.appsecret


def get_token(account_id: int | None = None, force: bool = False) -> str:
    a = _acct_required(account_id)
    path = _token_file(a)
    if not force and path.exists():
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            if d.get("appid") == a.appid and d.get("expire_at", 0) > time.time() + 120:
                return d["token"]
        except Exception:  # noqa: BLE001
            pass

    r = _req("GET",
             f"{API}/cgi-bin/token",
             params={"grant_type": "client_credential", "appid": a.appid, "secret": a.appsecret},
             timeout=15)
    data = r.json()
    if "access_token" not in data:
        raise DraftError(f"获取 access_token 失败 —— {wx_errors.explain(data)}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"appid": a.appid, "token": data["access_token"],
                    "expire_at": time.time() + int(data.get("expires_in", 7200))}),
        encoding="utf-8",
    )
    return data["access_token"]


def _read_img_source(img_url: str) -> tuple[bytes, str, str]:
    """把"图片地址"读成 (字节, 文件名, content-type)。

    ★ 支持本地路径: 原文 0 图时 pipeline 会自己生成"内容速览卡"(本地 jpg),
      直接 requests.get("C:\\...jpg") 必炸。原先只认 URL, 这类稿子只能人工补图。
    """
    if not img_url.startswith(("http://", "https://")):
        from core.file_safety import UnsafePath, safe_file

        try:
            p = safe_file(img_url, settings.output_dir)
        except UnsafePath as exc:
            # 原文/外部内容里的本地路径不能随便读：防任意文件被上传到微信 CDN
            raise DraftError(f"正文图片路径不在允许目录内: {img_url[:80]}") from exc
        ext = p.suffix.lower().lstrip(".") or "jpg"
        ct = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
              "gif": "image/gif", "webp": "image/webp"}.get(ext, "image/jpeg")
        return p.read_bytes(), p.name, ct
    from core.net_safety import safe_get

    d = safe_get(img_url, timeout=40, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126 Safari/537.36",
        "Referer": "https://mp.weixin.qq.com/",
    })
    metrics.bump("image")
    if d.status_code >= 400:
        raise DraftError(f"下载正文图片失败: HTTP {d.status_code}")
    ct = d.headers.get("content-type", "image/jpeg").split(";")[0].strip()
    ext = {"image/jpeg": "jpg", "image/png": "png", "image/gif": "gif", "image/webp": "webp"}.get(ct, "jpg")
    fname = img_url.rsplit("/", 1)[-1].split("?")[0] or f"img.{ext}"
    if "." not in fname:
        fname = f"{fname}.{ext}"
    return d.content, fname, ct


def upload_body_image(token: str, img_url: str) -> tuple[str, str]:
    """正文图片 → 微信 CDN(不占永久素材名额)。返回 (wx_url, media_id)

    img_url 可以是 http(s) 网址, 也可以是本地文件路径。
    """
    content, fname, ct = _read_img_source(img_url)
    r = _req("POST",
             f"{API}/cgi-bin/media/uploadimg",
             params={"access_token": token},
             files={"media": (fname, content, ct)},
             timeout=60)
    data = r.json()
    if "url" not in data:
        raise DraftError(f"上传正文图片失败 —— {wx_errors.explain(data)}")
    return data["url"], data.get("media_id", "")


def _mload(a: accounts.Account | None = None) -> dict:
    try:
        d = json.loads(_material_file(a or _acct(None)).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _msave(d: dict, a: accounts.Account | None = None) -> None:
    try:
        if len(d) > _MATERIAL_MAX:
            newest = sorted(d.items(), key=lambda kv: kv[1].get("t", 0), reverse=True)
            d = dict(newest[:_MATERIAL_MAX])
        p = _material_file(a or _acct(None))
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def material_cache_size(account_id: int | None = None) -> int:
    return len(_mload(_acct(account_id)))


def upload_thumb(token: str, img_url_or_path: str, reuse: bool = True,
                 account_id: int | None = None) -> tuple[str, bool]:
    """封面图 → 永久素材 media_id。返回 (media_id, 是否命中缓存)。

    同一张图(按内容 sha1)只上传一次, 之后复用 media_id —— 详见 MATERIAL_CACHE 注释。
    ★ 表是按账号分开的: media_id 跨账号无效。
    """
    a = _acct(account_id)
    if img_url_or_path.startswith("http"):
        from core.net_safety import safe_get

        d = safe_get(img_url_or_path, timeout=40,
                     headers={"User-Agent": "Mozilla/5.0"})
        metrics.bump("image")
        if d.status_code >= 400:
            raise DraftError(f"下载封面失败: HTTP {d.status_code}")
        content, ct = d.content, d.headers.get("content-type", "image/jpeg").split(";")[0]
    else:
        from core.file_safety import UnsafePath, safe_file

        try:
            p = safe_file(img_url_or_path, settings.output_dir)
        except UnsafePath as exc:
            raise DraftError(f"封面路径不在允许目录内: {img_url_or_path[:80]}") from exc
        content = p.read_bytes()
        ct = "image/jpeg"

    key = hashlib.sha1(content).hexdigest()
    if reuse:
        hit = _mload(a).get(key)
        if hit and hit.get("media_id"):
            return hit["media_id"], True

    ext = {"image/jpeg": "jpg", "image/png": "png"}.get(ct, "jpg")
    r = _req("POST",
             f"{API}/cgi-bin/material/add_material",
             params={"access_token": token, "type": "image"},
             files={"media": (f"cover.{ext}", content, ct)},
             timeout=60)
    data = r.json()
    if "media_id" not in data:
        raise DraftError(f"上传封面失败 —— {wx_errors.explain(data)}")

    cache = _mload(a)
    cache[key] = {"media_id": data["media_id"], "t": time.time()}
    _msave(cache, a)
    return data["media_id"], False


def _replace_images(token: str, html: str) -> tuple[str, int]:
    urls = list(dict.fromkeys(m.group(1) for m in _IMG_SRC_RE.finditer(html)))
    if not urls:
        return html, 0
    n = 0
    for u in urls:
        if "mmbiz.qpic.cn" in u:
            continue
        try:
            wx_url, _ = upload_body_image(token, u)
            html = html.replace(u, wx_url)
            n += 1
        except Exception as e:  # noqa: BLE001
            _log(f"  ! 图片上传失败, 保留原链(微信可能显示裂图, 建议人工替换): {u[:60]} ({e})")
    return html, n


def draft_box_size(token: str, force: bool = False, account_id: int | None = None) -> int:
    """该账号草稿箱当前条数。★ 上限 DRAFT_LIMIT 条, 满了 draft/add 会直接失败。

    结果缓存 10 分钟: 条数只在"我们新建"或"你去后台删/群发"时变化,
    每投一篇都多问一次接口不划算(一次 push 本来就要 2 次调用)。
    ★ 缓存 key 是账号 id —— 每个号的 100 条是各算各的。
    """
    a = _acct(account_id)
    if (not force and _TOTAL_CACHE["acct"] == a.id
            and _TOTAL_CACHE["n"] >= 0 and time.time() - _TOTAL_CACHE["t"] < _TOTAL_TTL):
        return int(_TOTAL_CACHE["n"])
    r = _req("POST",
             f"{API}/cgi-bin/draft/batchget",
             params={"access_token": token},
             json={"offset": 0, "count": 1, "no_content": 1},
             timeout=20)
    data = r.json()
    if "total_count" not in data:
        raise DraftError(f"读取草稿箱条数失败 —— {wx_errors.explain(data)}")
    n = int(data.get("total_count") or 0)
    _TOTAL_CACHE.update({"acct": float(a.id), "n": float(n), "t": time.time()})
    return n


def verify_draft(token: str, media_id: str) -> bool:
    r = _req("POST",
             f"{API}/cgi-bin/draft/batchget",
             params={"access_token": token},
             json={"offset": 0, "count": 20, "no_content": 1},
             timeout=20)
    data = r.json()
    for item in data.get("item", []) or []:
        if item.get("media_id") == media_id:
            return True
    return False


def audit_links(title: str, digest: str, html: str,
                my_links: list[str] | None) -> None:
    """投放前的链接审计 —— 标题/摘要/正文**三段全扫**, 有外链就抛 DraftError。

    ★ 抽成独立函数的原因: 投放现在有两条技术路线(官方 API / mp 后台 cookie),
      审计必须在**路由层之上**做一次, 否则走 cookie 路线时就绕过了这道闸。
      稿子里只允许出现我们自己的网盘链接 —— 这是变现入口, 不能有例外。

    ★ 为什么标题和摘要也要扫: 正文干净不代表整篇干净。模型完全可能把链接塞进摘要,
      而摘要是分享卡片上直接露出来的那一行。
    """
    if my_links is None:
        return
    from pipeline.link_swap import audit

    for label, part in (("标题", title), ("摘要", digest), ("正文", html)):
        foreign = audit(part, my_links)
        if foreign:
            raise DraftError(
                f"{label}里还有 {len(foreign)} 个不是你的网盘链接, 已拒绝投放: "
                f"{foreign[0][:80]}"
            )


def push_draft(
    title: str,
    html: str,
    digest: str = "",
    author: str = "",
    cover: str = "",
    source_url: str = "",
    my_links: list[str] | None = None,
    dry_run: bool = False,
    account_id: int | None = None,
) -> DraftResult:
    """投放草稿箱。dry_run=True 时只做本地校验不联网。

    my_links: 我方网盘链接白名单。给了就在真正调 draft/add **之前**审计正文,
    发现别人的网盘链接直接拒绝投放 —— 链接是唯一变现入口, 不能发出去给别人引流。
    account_id: 投到哪个号。None = 默认账号。
    """
    if len(title) > 64:
        title = title[:64]
    if len(digest) > 120:
        digest = digest[:120]

    audit_links(title, digest, html, my_links)

    if dry_run:
        a = _acct(account_id)                       # 预演不需要凭证
        imgs = _IMG_SRC_RE.findall(html)
        return DraftResult(title=title, img_replaced=0,
                           account_id=a.id, account_name=a.name,
                           message=f"[dry-run] 将创建草稿: {title} ({a.name}, 正文 {len(html)} 字符, {len(imgs)} 张图)")

    acct = _acct_required(account_id)               # 真投了, 凭证必须有
    token = get_token(acct.id)

    # 草稿箱容量预检: 上限 100 条, 满了 draft/add 会失败, 而且报错信息完全看不出是"满了"
    try:
        boxed = draft_box_size(token, account_id=acct.id)
    except Exception as e:  # noqa: BLE001
        boxed = -1
        _log(f"  ! 读草稿箱条数失败(不影响本次投放): {e}")
    if boxed >= DRAFT_LIMIT:
        raise DraftError(
            f"「{acct.name}」草稿箱已满({boxed}/{DRAFT_LIMIT} 条), 公众号拒绝再建草稿。"
            f"请先到后台「内容管理 → 草稿箱」删掉或发布一些, 再重新投递"
        )
    if boxed >= _DRAFT_WARN_AT:
        _log(f"  ! 「{acct.name}」草稿箱已用 {boxed}/{DRAFT_LIMIT} 条, 快满了, 建议清理后再批量投")

    html, n = _replace_images(token, html)

    thumb, thumb_cached = "", False
    if cover:
        try:
            thumb, thumb_cached = upload_thumb(token, cover, account_id=acct.id)
        except Exception as e:  # noqa: BLE001
            _log(f"  ! 封面上传失败(草稿将无封面): {e}")

    article = {
        "title": title,
        "author": author or acct.author or settings.wx_author,
        "digest": digest,
        "content": html,
        "content_source_url": source_url or settings.wx_source_url,
        "need_open_comment": 0,
        "only_fans_can_comment": 0,
    }
    if thumb:
        article["thumb_media_id"] = thumb

    r = _req("POST",
             f"{API}/cgi-bin/draft/add",
             params={"access_token": token},
             json={"articles": [article]},
             timeout=40)
    data = r.json()

    # 复用的 media_id 可能已在公众号后台被人工删除 → 40007 invalid media_id
    # 这时重传一次封面再试, 否则这条草稿会白失败一次
    if "media_id" not in data and thumb_cached and cover:
        _log(f"  ! 复用封面 media_id 失效(errcode={data.get('errcode')}), 重新上传后重试")
        try:
            thumb, _ = upload_thumb(token, cover, reuse=False, account_id=acct.id)
            article["thumb_media_id"] = thumb
            r = _req("POST",
                     f"{API}/cgi-bin/draft/add",
                     params={"access_token": token},
                     json={"articles": [article]},
                     timeout=40)
            data = r.json()
        except Exception as e:  # noqa: BLE001
            _log(f"  ! 重传封面后仍失败: {e}")

    if "media_id" not in data:
        raise DraftError(f"「{acct.name}」创建草稿失败 —— {wx_errors.explain(data)}")
    media_id = data["media_id"]
    if boxed >= 0:
        # 本地把缓存 +1, 免得同一次批量投递里每篇都再问一遍条数
        _TOTAL_CACHE.update({"acct": float(acct.id), "n": float(boxed + 1), "t": time.time()})

    ok = False
    try:
        ok = verify_draft(token, media_id)
    except Exception:  # noqa: BLE001
        pass

    box_txt = f" 草稿箱 {boxed + 1}/{DRAFT_LIMIT}" if boxed >= 0 else ""
    return DraftResult(media_id=media_id, title=title, img_replaced=n, verified=ok,
                       account_id=acct.id, account_name=acct.name,
                       message=f"草稿已创建 media_id={media_id} (核验{'通过' if ok else '未命中'}){box_txt}")
# ---------------------------------------------------------------- 出口 IP
# ★ 为什么要有这个:
#   配 IP 白名单时, 用户第一个问题永远是"我的出口 IP 是多少"。
#   让他去百度搜"IP"不可靠 —— 搜到的是浏览器视角, 本机直连出去才作数。
#
# ★ 只认 IPv4, 这是实测出来的:
#   公众号后台的「IP白名单」只接受 IPv4 段, 填不了 IPv6。
#   而双栈网络里 ipip.net 这类源优先回 IPv6(本机实测就回了 2408:...) ——
#   用户照抄一个 v6 进去, 白名单等于没配, 之后一直 40164 却查不出原因。
#   所以这里**专门挑只回 IPv4 的源**, 拿到 v6 也只列出来当参考、不当结论。
_IP_SOURCES = (
    ("v4.ident.me", "https://v4.ident.me"),
    ("ipv4.icanhazip.com", "https://ipv4.icanhazip.com"),
    ("ipip.net", "https://myip.ipip.net"),          # 双栈, 仅作交叉校验
)
_IPV4_RE = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")
# IPv6 的写法太随意(:: 压缩、末尾省略), 与其写一个必然出错的超级正则,
# 不如粗抓候选串再交给 ipaddress 校验 —— 误抓的会被它筛掉。
_IPV6_CAND_RE = re.compile(r"[0-9A-Fa-f:]{4,}")


def _find_ipv6(text: str) -> str:
    import ipaddress

    for tok in _IPV6_CAND_RE.findall(text or ""):
        cand = tok.strip(":")
        try:
            if ipaddress.ip_address(cand).version == 6:
                return cand
        except ValueError:
            continue
    return ""


def _parse_ip(text: str, data: Any = None) -> str:
    """从返回体里挑出 IP。JSON 的 ip/query 字段优先, 退回文本正则。"""
    if isinstance(data, dict):
        for k in ("ip", "query", "address"):
            v = data.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
    t = text or ""
    m = _IPV4_RE.search(t)
    if m:
        return m.group(1)
    return _find_ipv6(t)


def _fetch_ip(url: str, timeout: float) -> str:
    # 故意不走 _req: 这不是微信接口, 不能算进 wx_api 计量
    try:
        r = requests.get(url, timeout=timeout, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        try:
            data = r.json()
        except Exception:  # noqa: BLE001
            data = None
        return _parse_ip(getattr(r, "text", "") or "", data)
    except Exception:  # noqa: BLE001
        return ""


def outbound_ips(timeout: float = 6.0) -> dict:
    """本机对外的公网 IP(多源交叉验证), 以 IPv4 为准。

    返回 {ipv4, ipv6, ips, by_source, consistent, hint}
    ips = 该填进白名单的地址(优先 v4)。联网失败不抛异常 —— 辅助信息不该让调用方崩。
    """
    import ipaddress
    from concurrent.futures import ThreadPoolExecutor

    by_source: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=len(_IP_SOURCES)) as ex:
        futs = {ex.submit(_fetch_ip, u, timeout): s for s, u in _IP_SOURCES}
        for f, s in futs.items():
            try:
                by_source[s] = f.result()
            except Exception:  # noqa: BLE001
                by_source[s] = ""

    v4: list[str] = []
    v6: list[str] = []
    for ip in by_source.values():
        if not ip:
            continue
        try:
            (v4 if ipaddress.ip_address(ip).version == 4 else v6).append(ip)
        except ValueError:
            continue
    v4 = list(dict.fromkeys(v4))
    v6 = list(dict.fromkeys(v6))

    if v4:
        ips, consistent = v4, len(v4) == 1
        if len(v4) == 1:
            hint = (f"把这个 IPv4 填进**每个**公众号的「IP白名单」: {v4[0]}"
                    f"（一个 IP 可以同时授权任意多个号, 不需要一号一个 IP）")
        else:
            hint = ("检测到多个 IPv4 出口(多线/负载均衡网络), 请把这些**全部**加进白名单: "
                    + "、".join(v4) + "。只加一个会导致部分请求随机报 40164")
    elif v6:
        ips, consistent = [], True
        hint = ("只探测到 IPv6 出口(" + "、".join(v6) + "), 但公众号后台的 IP 白名单"
                "**只接受 IPv4**, 填不了 v6。请确认本机 IPv4 出口(换个探测源或问宽带运营商), "
                "否则投放会一直报 40164")
    else:
        return {"ipv4": [], "ipv6": [], "ips": [], "by_source": by_source,
                "consistent": True,
                "hint": "查不到出口 IP(可能没联网)。到公众号后台把本机当前公网 IPv4 加进白名单即可"}

    return {"ipv4": v4, "ipv6": v6, "ips": ips, "by_source": by_source,
            "consistent": consistent, "hint": hint}
