# -*- coding: utf-8 -*-
"""知乎:**纯协议**搜索(无需 x-zse 签名)。

来源:`D:\\code\\redian\\app\\services\\cross_accounts.py:204` `_search_zhihu`
     (实测结论:`api/v4/search_v3` **带登录 Cookie 即可、无需 x-zse 签名**,2026-10-01)

## 改动点(相对上游)
1. **返回内容的 url,而不是作者主页**:上游 `url` 给的是
   `https://www.zhihu.com/people/<token>` —— 因为它是给"找网盘推广号"用的,
   关心的是**谁在发**。本项目关心的是**发了什么**,所以 url 指向回答/文章本体
   (`obj.url`),作者 token 挪到 `uid`。
2. ★ **补抽盘链**:上游 `pan_link` 只从 `title + content` 拼的 snippet 里抽一次。
   本项目用 `extract_pan_urls_deep`(含兜底反转义),并额外带出 `pan_links` 全量。
3. **登录态改成参数传入**,不依赖 `config.settings`。
4. 新增 `platform` 字段(固定 `"zhihu"`),三平台记录进同一张表时用它区分。

## 纪律(沿用上游)
- `HTTP 401/403/429` → `login_expired` / `risk`,**抛错不是返空**。
- 返回体无 `data`(限流时知乎回 `{"error": {...}}`)→ 抛错。那不是"没有结果"。
- ★ 缺失的指标**不放进 metrics**(填 0 会被读成"真的没人看")。
"""
from __future__ import annotations

from ._compat import SNIPPET_MAX, get_logger
from .pan_urls import extract_pan_urls_deep

logger = get_logger(__name__)

API = "https://www.zhihu.com/api/v4/search_v3"

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

_TAG_RE = None  # 知乎返回里带 <em class="keyword"> 高亮标签,需要时再启用

#: 知乎 unhuman（读侧降权）的结构化特征。
#: ★ 与 `app/adapters/zhihu.py` 的两个常量**同值但各自独立**：vendor 不许
#:   import app.*（见 vendor/_compat 的纪律），所以这里重写一份。改一边必须
#:   改另一边 —— 两边都只认"结构化特征"，不认 403 本身。
_UNHUMAN_CODE = 40352
_UNHUMAN_MARK = "unhuman"


class ZhihuSearchError(Exception):
    """知乎搜索硬失败。★ `kind` 给上层告警用:**别让文案措辞决定告警说什么**。"""

    def __init__(self, message: str = "", kind: str = "") -> None:
        super().__init__(message)
        self.kind = kind


def _strip_tags(text: str) -> str:
    import re

    return re.sub(r"<[^>]+>", "", text or "").strip()


def _metrics_of(obj: dict) -> dict[str, int]:
    """从搜索结果对象里取互动指标(**缺失的键不放进去**)。

    ⚠️ 上游踩过的坑:搜索响应是 `visits_count`(带 s)、详情接口是 `visit_count`,
    两个都认。而 `article` 类型**没有** `visits_count`(知乎不暴露文章浏览量)。
    """
    out: dict[str, int] = {}
    visits = obj.get("visits_count") or obj.get("visit_count") or 0
    try:
        visits = int(visits)
    except (TypeError, ValueError):
        visits = 0
    if visits > 0:
        out["view_count"] = visits
    for key, name in (("voteup_count", "liked_count"),
                      ("comment_count", "comment_count"),
                      ("favorites_count", "favorite_count")):
        try:
            v = int(obj.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if v > 0:
            out[name] = v
    return out


def _is_unhuman(resp) -> bool:
    """这次 403 是不是 unhuman（读侧降权）—— 只认结构化特征。

    ★ 不能"403 一律当 unhuman"：403 还可能是限流/签名/权限，误判会把偶发
      抖动写成"必须人工验证"，直接停掉 6 小时采集。
    ★ 错误体可能是 `\\uXXXX` 转义 → 先 `json()` 再判，裸文本只作兜底。
    """
    try:
        err = (resp.json() or {}).get("error") or {}
        if int(err.get("code") or 0) == _UNHUMAN_CODE:
            return True
        if _UNHUMAN_MARK in (err.get("redirect") or ""):
            return True
    except Exception:  # noqa: BLE001 - 非 JSON 就往文本兜底
        pass
    try:
        return _UNHUMAN_MARK in (resp.text or "")
    except Exception:  # noqa: BLE001
        return False


def search(keywords: list[str], cookie: str = "", limit: int = 20,
           gap: float = 2.0, ua: str = "", proxies: dict | None = None,
           fetch=None) -> list[dict]:
    """按关键词搜知乎。返回与贴吧/微博**同一形状**的记录列表。

    `cookie` 必填(知乎搜索要登录态);为空直接抛 `ZhihuSearchError(kind="login_expired")`。

    ★ 本项目新增(上游没有):`ua` / `proxies`。
      带登录态的请求必须与该号的指纹、出口同源 —— 见 `app/services/egress.py`。
      不传就退回上游默认行为,上游调用不受影响。
    ★ `fetch`(2026-11-20):`fetch(method, url, **kw) -> resp`，由调用方注入。
      **vendor 不许 import app 层模块**，所以不能直接收 `RequestContext`；改成收
      一个请求函数，由 adapter 绑定到 `request_via`（curl_cffi 指纹 + jar）。
      裸 `requests` 的 TLS 指纹（JA3）是 Python 的，知乎一眼能认出来 ——
      采集 403 有一部分就是这么来的。不传 `fetch` 仍走 requests，兼容上游。
    ★ `kind="unhuman"`(2026-11-20):403 且命中 unhuman 特征时单独归因。
      以前一律 `login_expired`，上层就只能报"登录态失效"——**归因错了**，
      处置也就错了（换 cookie 没用，该做的是停探测 + 人工过验证）。
    """
    import time

    import requests

    kws = [str(k).strip() for k in (keywords or []) if str(k).strip()]
    if not kws:
        return []
    ck = (cookie or "").strip()
    if not ck:
        raise ZhihuSearchError(
            "没有知乎登录态 —— 没有它会搜出空结果,所以这里直接判失败。"
            "修法:登录后把 `z_c0` 那一份 cookie 存进账号库",
            kind="login_expired")

    rows: list[dict] = []
    for i, kw in enumerate(kws):
        if i:
            time.sleep(gap)
        params = {"t": "general", "q": kw, "limit": max(1, min(limit, 20))}
        headers = {"Cookie": ck, "User-Agent": ua or _UA,
                   "Referer": "https://www.zhihu.com/",
                   "Accept": "application/json, text/plain, */*"}
        try:
            if fetch is not None:
                resp = fetch("GET", API, params=params, headers=headers,
                             timeout=20)
            else:
                resp = requests.get(API, params=params, headers=headers,
                                    timeout=20,
                                    **({"proxies": proxies} if proxies else {}))
        except Exception as exc:  # noqa: BLE001
            raise ZhihuSearchError(f"请求异常:{exc}", kind="network") from exc

        sc = getattr(resp, "status_code", 200)
        if sc in (401, 403, 429):
            if sc == 403 and _is_unhuman(resp):
                raise ZhihuSearchError(
                    "HTTP 403 —— 知乎 unhuman（读侧降权，换 cookie/换出口都无效，"
                    "需人工过 zhihu.com/account/unhuman）", kind="unhuman")
            raise ZhihuSearchError(f"HTTP {sc} —— 登录态失效或被限流",
                                   kind="login_expired" if sc in (401, 403) else "risk")
        if sc != 200:
            raise ZhihuSearchError(f"HTTP {sc}", kind="risk")
        try:
            payload = resp.json()
        except ValueError as exc:
            raise ZhihuSearchError(f"返回非 JSON(可能被挡):{resp.text[:80]}",
                                   kind="risk") from exc
        if not isinstance(payload, dict) or "data" not in payload:
            # 限流时知乎回 {"error": {...}} —— 那不是"没有结果"
            raise ZhihuSearchError(f"返回体无 data:{str(payload)[:100]}", kind="risk")

        for item in payload.get("data") or []:
            obj = item.get("object") or {}
            if not obj:
                continue
            author = obj.get("author") or {}
            token = str(author.get("url_token") or "").strip()
            name = str(author.get("name") or "").strip()
            if not token and not name:
                continue          # hot_timing / ring_box 这类非内容条目跳过
            title = _strip_tags(str(obj.get("title") or ""))
            body = _strip_tags(str(obj.get("content") or ""))
            blob = f"{title} {body}".strip()
            links = extract_pan_urls_deep(title, body)
            # ★ 上游给的是 people/<token>(找号);本项目要内容本体
            url = str(obj.get("url") or "").strip()
            if url and url.startswith("//"):
                url = "https:" + url
            if not url and token:
                url = f"https://www.zhihu.com/people/{token}"
            rows.append({"platform": "zhihu",
                         "uid": token,
                         "name": name[:64],
                         "url": url,
                         "snippet": blob[:SNIPPET_MAX],
                         "pan_link": (links[0] if links else ""),
                         "pan_links": links,
                         "metrics": _metrics_of(obj),
                         "keyword": kw,
                         "publish_at": int(obj.get("created_time") or 0)})
        logger.info("知乎纯协议:「%s」累计 %d 条", kw[:20], len(rows))
    return rows
