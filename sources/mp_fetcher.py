"""公众号文章全文抓取 (mp.weixin.qq.com/s/xxx)

要点:
- 微信对高频直连会返回"环境异常"验证页, 需显式检测并降级(代理池 / redian 摘要)。
- 正文在 `#js_content`; 图片真实地址在 `data-src`(`src` 常为占位)。
- 只保留微信编辑器可渲染的标签, 其余一律剥壳。

★ 本项目**不接触微信读书**, 也不调公众号任何接口 —— 这里只有一次普通的
  HTTP GET(拿公开文章页 HTML), 和你在浏览器打开那篇文章是同一种请求。
  项目早期规划过"微信读书兜底", 但从未实现; 降级路径实际是
  `RiskControlled` → 上层用 redian 已存的摘要兜底。
"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field

import requests
from bs4 import BeautifulSoup

from config.settings import UA, settings
from core import metrics
from core.constants import PAN_HOSTS, find_urls
from core.log import log as _log

# 风控页特征
_RISK_MARKERS = ("环境异常", "去验证", "weixin110", "验证码", "参数错误", "该内容已被发布者删除")

# 允许进入最终 HTML 的标签(微信编辑器白名单之外的会被丢弃)
_KEEP_TAGS = {
    "p", "br", "h1", "h2", "h3", "h4", "h5", "h6",
    "strong", "b", "em", "i", "u", "s", "span", "section",
    "ul", "ol", "li", "blockquote", "img", "a", "table", "thead",
    "tbody", "tr", "td", "th", "hr", "code", "pre",
}



@dataclass
class Article:
    """统一文章结构(抓取层 → 洗稿层)"""

    url: str = ""
    title: str = ""
    author: str = ""
    publish_at: str = ""
    html: str = ""
    text: str = ""
    images: list[str] = field(default_factory=list)
    pan_links: list[str] = field(default_factory=list)
    source: str = "mp"          # mp(直连抓到) / redian(降级用 redian 摘要)
    word_count: int = 0
    cover: str = ""             # 原文章封面 CDN 地址(见 _extract_cover)

    def is_usable(self, min_chars: int = 200) -> bool:
        return self.word_count >= min_chars

    def to_dict(self) -> dict:
        return {"url": self.url, "title": self.title, "author": self.author,
                "publish_at": self.publish_at, "html": self.html, "text": self.text,
                "images": self.images, "pan_links": self.pan_links,
                "source": self.source, "word_count": self.word_count,
                "cover": self.cover}

    @classmethod
    def from_dict(cls, d: dict) -> Article:
        return cls(**{k: d.get(k) for k in
                      ("url", "title", "author", "publish_at", "html", "text",
                       "images", "pan_links", "source", "word_count",
                       "cover") if k in d})


class FetchError(Exception):
    pass


class RiskControlled(FetchError):
    """命中微信风控验证页"""


def _proxies() -> dict[str, str] | None:
    p = settings.fetch_proxy.strip()
    return {"http": p, "https": p} if p else None


# UA 轮换: 固定 UA 反复请求本身就是风控信号
UA_POOL = [
    UA,
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36 MicroMessenger/7.0.20.1781(0x6700143B) NetType/WIFI",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Mobile/15E148 MicroMessenger/8.0.49(0x18003128) NetType/WIFI Language/zh_CN",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
]
_ua_i = 0


def _next_ua() -> str:
    global _ua_i
    _ua_i = (_ua_i + 1) % len(UA_POOL)
    return UA_POOL[_ua_i]


def normalize_url(url: str) -> str:
    """规范化公众号短链。

    ★ 微信短链 id 是 **base64url**(字母表只有 A-Za-z0-9-_), `~` 不在其中。
    上游偶尔会把它编码成 `~`, 这种链接打开是微信的「参数错误」页,
    会被误判成风控 —— 实际只要换回 `_` 就能正常抓。
    (redian 曾因此有 26% 的原文链点不开)
    """
    u = (url or "").strip()
    if "~" in u:
        u = u.replace("~", "_")
    return u


def assert_mp_url(url: str) -> str:
    """只允许抓微信文章域，防止 redian 里的恶意 URL 变成 SSRF。"""
    from urllib.parse import urlparse

    p = urlparse(normalize_url(url))
    host = (p.hostname or "").lower()
    if p.scheme.lower() not in ("http", "https"):
        raise FetchError(f"只允许 http/https: {url[:80]}")
    if not (host == "mp.weixin.qq.com" or host == "weixin.qq.com"
            or host.endswith(".weixin.qq.com")):
        raise FetchError(f"只允许抓取微信文章链接: {url[:80]}")
    return normalize_url(url)


def _session(ua: str | None = None) -> requests.Session:
    s = requests.Session()
    s.headers.update(
        {
            "User-Agent": ua or _next_ua(),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Referer": "https://weixin.sogou.com/",
            "Connection": "keep-alive",
        }
    )
    return s


def _extract_pan_links(text: str, html: str) -> list[str]:
    """从正文/HTML 中抽取网盘链接(去重保序)。

    ★ 用 core.constants.find_urls —— 那里限制了 ASCII URL 字符集。
    早先这里自带的正则会把链接后面的中文整段吞进来(实测 5/32 篇)。
    """
    blob = text + "\n" + html
    # 口令/文字链(如「夸克口令:xxx」)不进 pan_links —— 它不是 URL,
    # 混进列表会让换链模块把它当待替换链接处理。仅在正文中原样保留。
    return [u for u in find_urls(blob) if any(d in u for d in PAN_HOSTS)]


def _extract_cover(html: str) -> str:
    """从 mp 文章页里抠出**原文章封面**的 CDN 地址。

    ★★ 为什么必须有这个函数: cookie(mp 后台)路线的图片上传端点
       `/cgi-bin/uploadimg2img` 已经 404, 本地生成的封面 jpg **传不上去**
       ⇒ 凡是"原文无图、靠系统生成封面"的稿, 投出去就是无封面草稿。

       而 mp 文章页里本来就带着封面地址(`var msg_cdn_url`), 它是**已有的
       微信 CDN 外链**, 直接引用即可 —— `_cover_url()` 见到 http(s) 会原样返回,
       **一步上传都不需要**, 于是绕开了 404 那条死路。

    ★ 只认 mmbiz/mmbizqpic 域: 别的域可能是站外图, 微信不一定收。
    """
    if not html:
        return ""
    pats = (r'var\s+msg_cdn_url\s*=\s*"([^"]+)"',
            r'var\s+msg_cdn_url\s*=\s*\'([^\']+)\'',
            r'<meta[^>]+property="og:image"[^>]+content="([^"]+)"',
            r'<meta[^>]+itemprop="image"[^>]+content="([^"]+)"')
    for p in pats:
        m = re.search(p, html)
        if not m:
            continue
        u = m.group(1).replace("&amp;", "&").strip()
        if u.startswith(("http://", "https://")) and ("mmbiz" in u or "qpic" in u):
            return u
    return ""


def _clean_html(soup: BeautifulSoup) -> tuple[str, list[str]]:
    """清洗正文节点: 剥壳 + 图片 data-src 归位, 返回 (html, images)"""
    node = soup.select_one("#js_content") or soup.select_one(".rich_media_content")
    if node is None:
        return "", []

    for bad in node.find_all(["script", "style", "noscript", "iframe", "svg", "mpvoice", "mp-common-mpaudio"]):
        bad.decompose()

    images: list[str] = []
    for img in node.find_all("img"):
        src = img.get("data-src") or img.get("src") or ""
        if not src:
            img.decompose()
            continue
        if src.startswith("//"):
            src = "https:" + src
        img["src"] = src
        images.append(src)
        for attr in list(img.attrs):
            if attr not in ("src", "alt"):
                del img[attr]

    for tag in node.find_all(True):
        if tag.name not in _KEEP_TAGS:
            tag.unwrap()
            continue
        for attr in list(tag.attrs):
            if attr not in ("src", "alt", "href"):
                del tag[attr]

    return str(node).strip(), images


_COVER_CACHE: dict[str, tuple[float, str]] = {}
#: 批量借封面时多个线程会并发写
_lock = threading.Lock()


def fetch_cover(url: str, ttl: int = 3600, timeout: int | None = None) -> str:
    """只抓一篇文章的封面（`msg_cdn_url`），不解析正文。

    ★ 为什么单独一个函数: 借同行封面时可能要看 3~5 篇候选，
      走 `fetch_article()` 会把每篇正文/图片都解析一遍，纯浪费。
      这里只发一次 GET、正则抠封面，结果按 URL 缓存。
    失败返回空串（封面是可选件，不该拖垮出稿）。
    """
    import time as _t

    if not url:
        return ""
    u = assert_mp_url(url)
    with _lock:
        hit = _COVER_CACHE.get(u)
    if hit and _t.time() - hit[0] < ttl:
        return hit[1]

    last_err: Exception | None = None
    for attempt in range(2):
        try:
            proxies = _proxies() if attempt == 1 else None
            with _session() as s:
                r = s.get(u, timeout=timeout or min(settings.fetch_timeout, 10),
                          proxies=proxies)
                r.raise_for_status()
                html = r.content.decode("utf-8", errors="ignore")
            metrics.bump("fetch")
            cover = _extract_cover(html)
            with _lock:
                _COVER_CACHE[u] = (_t.time(), cover)
            return cover
        except Exception as e:  # noqa: BLE001
            last_err = e
            metrics.bump("fetch", ok=False)
            _t.sleep(min(2 ** attempt, 3))
    _log(f"  · 抓封面失败 {u[:60]}: {last_err}")
    with _lock:
        _COVER_CACHE[u] = (_t.time(), "")
    return ""


def fetch_article(url: str, retry: int = 2, use_cache: bool = True) -> Article:
    """抓取单篇公众号文章全文。

    加固策略(低频测不出来, 批量跑才会暴露):
      1. URL 规范化(~ → _)
      2. UA 轮换 —— 固定 UA 反复请求本身就是风控信号
      3. 指数退避 —— 1s / 2s / 4s
      4. 配了代理时, 最后一次尝试走代理

    命中风控抛 RiskControlled(上层降级到 redian 摘要)。
    """
    url = assert_mp_url(url)

    if use_cache:
        from sources import cache
        hit = cache.get(url)
        if hit:
            art = Article.from_dict(hit)
            if art.word_count >= 120:      # 缓存到的是有内容的稿子才复用
                metrics.hit("fetch")
                return art

    art = Article(url=url, source="mp")
    last_err: Exception | None = None
    html = ""

    for attempt in range(retry + 1):
        try:
            # 前几次直连; 配了代理的话, 最后一次尝试才切代理(不无谓依赖代理)
            proxies = _proxies() if attempt == retry else None
            with _session() as s:
                r = s.get(url, timeout=settings.fetch_timeout, proxies=proxies)
                r.raise_for_status()
                html = r.content.decode("utf-8", errors="ignore")
            metrics.bump("fetch")
            break
        except Exception as e:  # noqa: BLE001
            last_err = e
            metrics.bump("fetch", ok=False)
            time.sleep(min(2 ** attempt, 5))
    else:
        raise FetchError(f"抓取失败: {url} ({last_err})")

    head = html[:4000]
    if any(m in head for m in _RISK_MARKERS) and "js_content" not in html:
        raise RiskControlled(f"命中微信风控: {url}")

    soup = BeautifulSoup(html, "lxml")

    t = soup.select_one("#activity-name")
    if t:
        art.title = t.get_text(strip=True)
    a = soup.select_one("#js_name") or soup.select_one(".profile_nickname")
    if a:
        art.author = a.get_text(strip=True)
    d = soup.select_one("#publish_time")
    if d:
        art.publish_at = d.get_text(strip=True)

    body_html, images = _clean_html(soup)
    art.html = body_html
    art.images = images
    art.text = BeautifulSoup(body_html, "lxml").get_text("\n", strip=True) if body_html else ""
    art.word_count = len(art.text)
    art.pan_links = _extract_pan_links(art.text, body_html)
    # 原文章封面(外链, 无需上传) —— 放在写缓存之前, 这样缓存里也带封面
    art.cover = _extract_cover(html)

    if use_cache:
        try:
            from sources import cache
            cache.put(url, art.to_dict())
        except Exception:  # noqa: BLE001
            pass
    return art


if __name__ == "__main__":
    import sys

    u = sys.argv[1] if len(sys.argv) > 1 else ""
    if not u:
        raise SystemExit("用法: python -m sources.mp_fetcher <mp_url>")
    a = fetch_article(u)
    print(f"标题: {a.title}\n作者: {a.author}\n时间: {a.publish_at}\n字数: {a.word_count}")
    print(f"图片: {len(a.images)} 张  盘链: {a.pan_links}")
    print("-" * 40)
    print(a.text[:800])
