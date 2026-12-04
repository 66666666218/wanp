# -*- coding: utf-8 -*-
"""网盘分享链**存活探测**(2026-11-23)。

## 为什么要有这个
转存链跑得好不好,以前只看"有没有报错"。但 2026-11-23 实测暴露了一个更难发现
的事实:**链接会自己死,而且死得很快**。

拿 redu 库的 519 条自有分享链抽样(夸克分享页 token 接口):

| 库存年龄段 | 活 | 死 | 死因 |
|---|---|---|---|
| 近 3 天转存 | 1/8 | 7/8 | `41031 分享者用户封禁` |
| 7–30 天 | 0/8 | 8/8 | 同上 |
| 更早(wechat_articles 里 9,206 条) | 1/10 | 9/10 | 同上 |

**死因不是"过期",是"分享者被封"** —— 也就是说这批链不是自然衰减,是上游
账号被平台批量封禁带走的。`pan_links` 里 `done/reused` 的 391 条,按这个比例
大概只剩几十条能用;而导航页(`tools/gen_nav_site.py`)正是把它们全列出来,
知乎帖的 CTA 全部指向那里。**内容做得再好,点进去是死链,转化就是 0。**

## 判据怎么来(每条都有实测依据)
- **夸克**:`POST /1/clouddrive/share/sharepage/token`,body 精确 `{"pwd_id","passcode"}`。
  `code=0` 才算活;`41031`=分享者被封(源永久失效,重试不可能成功)、
  `41030`=自己账号被封禁转存、`41006`=分享不存在、`41011`=地址已失效、
  `41008`=需提取码、`41010`=违规内容。**不能只看 HTTP 200** —— 该接口恒 200,
  判决全在 body 的 `code` 里(和微博 `errno`、贴吧 `error_code` 同一个坑)。
- **百度/迅雷**:没有等价的免登录 token 接口,只能读分享页正文标记。
  百度死链页含「你访问的页面不存在 / 分享的文件已经被取消」;
  迅雷死链页含「分享已失效 / 该分享不存在」。
  ★ 这条判据只能**证死不能证活**:页面拿到、没有死链标记 ≠ 文件还在
  (可能要提取码、可能页脚是 404 但状态码 200)。所以百度/迅雷返回
  `True` 时语义是"**没证据说它死了**",不是"确认活着"。

## 三态,不许塌成两态
`alive` 取值 `True / False / None`:
- `False` 只在**拿到平台的明确判决**时才给。
- 网络异常、超时、被限流 → `None`(未知)。
  把未知当死会造成"一次网络抖动把整库资源判废";反过来把未知当活则是假绿。
  未知的处置是**下轮再查**,不是改状态。

## 速率闸
夸克这套接口有频率风控(匿名连打两个读接口就会撞)。本模块**串行**发请求,
默认间隔 1.2s,由调用方一次性给一批,不要并发。
"""
from __future__ import annotations

import re
import time
from urllib.parse import urlparse

from vendor._compat import get_logger

logger = get_logger(__name__)

#: 串行请求的最小间隔(秒)。夸克匿名读有频率闸,并发会成片返回风控空响应
DEFAULT_INTERVAL = 1.2

#: 分享页出这些字符串 = 明确死了
#: ★「链接不存在」是百度死链的**真实措辞**(2026-11-23 实测):页面标题是
#:   `百度网盘-链接不存在`,而正文里根本没有「你访问的页面不存在」这句话。
#:   只按自己想象的措辞写标记 = 死链一律判活。
_DEAD_MARKERS = (
    "链接不存在", "你访问的页面不存在", "分享的文件已经被取消", "此链接分享内容可能因为涉及侵权",
    "分享已过期", "链接错误没找到文件", "分享已失效", "该分享不存在", "文件已删除",
    "分享已取消", "分享不存在或已删除",
)

#: 标题里出现这些词同样算死(比正文扫词更稳:百度/迅雷都把判决写在 title 里)
_DEAD_TITLE = ("不存在", "已失效", "已被取消", "链接错误", "已删除")

#: 夸克错误码 → 人话。只收实测见过的,未知码原样带出(不要瞎猜语义)
QUARK_CODE_MSG = {
    41030: "自家账号被封禁转存(41030)",
    41031: "分享者被封禁(41031)",
    41004: "分享不存在(41004)",
    41006: "分享不存在(41006)",
    41008: "需要提取码(41008)",
    41010: "内容违规被删(41010)",
    41011: "分享地址已失效(41011)",
    41035: "超出账号等级的文件数限制(41035)",
}

_QUARK_ID_RE = re.compile(r"/s/([0-9a-zA-Z]+)")
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def kind_of(url: str) -> str:
    """从链接认盘型。认不出返回空串(调用方按未知处理,别默认成夸克)。"""
    host = (urlparse(url or "").hostname or "").lower()
    if "quark" in host:
        return "quark"
    if "baidu" in host:
        return "baidu"
    if "xunlei" in host:
        return "xunlei"
    if "aliyundrive" in host or "alipan" in host:
        return "alipan"
    if "uc.cn" in host or host.endswith("uc.cn"):
        return "uc"
    return ""


def _quark_probe(url: str, pwd: str, timeout: int) -> tuple[bool | None, str]:
    from curl_cffi import requests as creq

    m = _QUARK_ID_RE.search(url or "")
    if not m:
        return None, "链接里取不到分享 id"
    api = ("https://drive-pc.quark.cn/1/clouddrive/share/sharepage/token"
           "?pr=ucpro&fr=pc")
    try:
        r = creq.post(api, json={"pwd_id": m.group(1), "passcode": pwd or ""},
                      headers={"User-Agent": _UA,
                               "Content-Type": "application/json",
                               "Origin": "https://pan.quark.cn",
                               "Referer": "https://pan.quark.cn/"},
                      impersonate="chrome131", timeout=timeout)
        data = r.json()
    except Exception as exc:  # noqa: BLE001 - 探针失败不判死
        return None, f"探测失败:{str(exc)[:60]}"

    code = data.get("code")
    if code == 0:
        title = ((data.get("data") or {}).get("title") or "").strip()
        return True, f"可用{('·' + title[:24]) if title else ''}"
    if isinstance(code, int) and code in QUARK_CODE_MSG:
        return False, QUARK_CODE_MSG[code]
    return False, f"不可用(code={code} {str(data.get('message'))[:40]})"


def _page_probe(url: str, timeout: int) -> tuple[bool | None, str]:
    """百度/迅雷:只能**证死**。没死链标记 → 返回 True,语义是"没证据说它死了"。"""
    from curl_cffi import requests as creq

    try:
        r = creq.get(url, headers={"User-Agent": _UA}, impersonate="chrome131",
                     timeout=timeout, allow_redirects=True)
    except Exception as exc:  # noqa: BLE001
        return None, f"探测失败:{str(exc)[:60]}"

    body = (r.text or "")[:8000]
    for mark in _DEAD_MARKERS:
        if mark in body:
            return False, f"分享页已失效({mark})"
    title_m = re.search(r"<title>(.*?)</title>", body, re.S | re.I)
    title = (title_m.group(1).strip() if title_m else "")
    if any(w in title for w in _DEAD_TITLE):
        # 百度/迅雷把判决写在标题里:HTTP 照样 200、正文照样是完整页面
        return False, f"分享页标题:{title[:40] or '异常'}"
    if r.status_code >= 400:
        # 4xx/5xx 但没有死链标记 → 可能是风控/网关,不判死
        return None, f"页面异常(HTTP {r.status_code})"
    return True, "页面正常(未发现死链标记)"


def probe(url: str, pwd: str = "", *, timeout: int = 15) -> tuple[bool | None, str]:
    """探一条链接。返回 `(alive, reason)`,alive 为 `True/False/None` 三态。"""
    kind = kind_of(url)
    if not url:
        return None, "空链接"
    if kind == "quark":
        return _quark_probe(url, pwd, timeout)
    if kind == "baidu":
        return _page_probe(url, timeout)
    if kind in ("xunlei", "alipan", "uc"):
        # ★ 这三种**明确不判**(2026-11-23 实测):
        #   迅雷分享页是 SPA 外壳 —— 有效链和伪造的 `VNoSuchShareIdForTest123`
        #   返回同一份 298,977 字节 HTML、标题都叫「迅雷」,页面判据在这里
        #   没有任何区分力。返回 True 就是假绿,返回 False 就是冤枉。
        return None, f"{kind} 未接入接口探测(页面无法判定,不猜)"
    return None, f"不认识的盘型:{url[:40]}"


def probe_many(items, *, interval: float = DEFAULT_INTERVAL,
               timeout: int = 15, should_stop=None) -> list[dict]:
    """串行探一批。`items` 每项需有 `.url`/`.pwd` 或为 dict。

    返回逐条 `{"url","alive","reason"}`。`should_stop()` 返回 True 时提前收手
    (长批次被取消/进程退出时用),已探的照常返回。
    """
    out: list[dict] = []
    for i, it in enumerate(items):
        if should_stop is not None and should_stop():
            logger.info("存活探测提前结束:已探 %s/%s", i, len(items))
            break
        if isinstance(it, dict):
            url, pwd = it.get("url", ""), it.get("pwd", "") or ""
        else:
            url, pwd = getattr(it, "url", ""), getattr(it, "pwd", "") or ""
        alive, reason = probe(url, pwd, timeout=timeout)
        out.append({"url": url, "alive": alive, "reason": reason})
        if i < len(items) - 1:
            time.sleep(interval)
    return out
