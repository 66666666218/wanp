"""夸克口令（U口令）识别与解析。

知识来源：`D:\\code\\redian` 项目（2026-10-06 ~ 2026-10-11 的逆向成果），本项目移植。

## 口令的两种形态（redian 已定案）

| 形态 | 长相 | clipboard | identifier | shareSecret |
| --- | --- | --- | --- | --- |
| **ASCII** | `…/~dda43bGyER~:/…` | `/~dda43bGyER~:/` | `"~"` | `dda43bGyER` |
| **中文** | 一串汉字，如 `伏脂乞台盆蛙盛洞座` | 整串 | 整串去末字 | `""` |

## ⚠️ 中文形态必须区分「真口令」与「规避写法」

redian 的实测结论：

* **真口令**：一串**随机**汉字（例：`伏脂乞台盆蛙盛洞座`，8 字）
* **规避写法**：`咐置铸剑上供叩苓` —— `咐置`≈"复制"、`叩苓`≈"口令"、
  `铸剑上供`≈资源名"铸剑纳贡"的**近义词替换**。**这是给人看的，机器解析不了。**

判据：把候选串粘进**夸克 App** 能否打开资源。因此本模块把中文形态标为
**candidate（待验证）**，而不是直接当作可解析口令。

## ✅ 2026-10-11 实测：**中文形态可以直接解析**

签名服务起来后，本项目用真实样本实测（`doc/采集分析报告-第三轮-口令实测.md`）：

* **带引导词的中文候选 17/17 全部解析成功**；
* 端到端验证通过 —— 帖子标题与分享文件内容对应
  （「喜剧之王」的口令 → 分享里是 `xjzw`）；
* **`咐置…叩苓` 也能解析**，解出的是真实分享。

⚠️ **订正 redian 的一条结论**：它写着"`咐置…叩苓` 是规避写法、机器解析不了"。
那是它在**签名服务还没跑通时**的推断，不是实测 —— 复核时要注意旧结论的前提。

因此本模块对中文形态的策略是：**标记为 candidate（识别），交给解析链去判定（解析）**，
而不是预先假定它不可解。

## 解析链（需要本机签名服务）

```
签名内容 = "QUARK" + clipboard + identifier + shareSecret + timestamp
sign     = "2ee1" + <20 字节聚安全签名>        # 密钥号 12001 → 0x2ee1
POST https://utoken2.quark.cn/utoken/v2/parse
  body = {app:"QUARK", clipboard, identifier, shareSecret, timestamp, kps:"", sign}
  → data.androidUrl 里含 pwd_id / data.shareCode
```

**签名是本机常驻 unidbg 服务**（见 redian `quark_sign_client.py`），本项目通过
`QuarkSignClient` 复用同一协议。服务没起时**必须报错**，绝不能把「没解析出来」
当成「这条没有口令」。
"""

from __future__ import annotations

import base64
import re
import socket
import time
import urllib.parse
from dataclasses import dataclass

import httpx

#: `/~TOKEN~` —— 夸克 App 拼分享文案时写的令牌，最可靠
ASCII_TOKEN_RE = re.compile(r"/~([A-Za-z0-9]{6,16})~")

#: 疑似中文口令：连续汉字串（真口令与规避写法都会命中，需另行判定）
CJK_CANDIDATE_RE = re.compile(r"[\u4e00-\u9fff]{8,24}")

#: \u5938\u514b\u4e2d\u6587\u771f\u53e3\u4ee4\u7684\u957f\u5ea6\u533a\u95f4\uff08redian ground truth \u4e3a 8 \u4e2a\u968f\u673a\u6c49\u5b57\uff09
CJK_TOKEN_MIN = 8
CJK_TOKEN_MAX = 16

#: \u63a8\u5e7f\u53f7\u7ed9\u4e2d\u6587\u53e3\u4ee4\u52a0\u7684**\u5f15\u5bfc\u8bcd**\uff08"\u5938\u514b\u5728\u4e0b\u9762"\u4e4b\u610f\uff09\u3002
#: \u26a0\ufe0f \u4e2d\u6587\u6ca1\u6709\u7a7a\u683c\uff0c`[\u4e00-\u9fff]{8,24}` \u4f1a\u628a\u666e\u901a\u6807\u9898\u91cc\u7684\u8fde\u7eed\u6c49\u5b57\u6574\u6bb5\u5403\u6389\uff0c
#: \u6240\u4ee5**\u5fc5\u987b\u951a\u5b9a\u5f15\u5bfc\u8bcd**\u624d\u5224\u4e3a\u5019\u9009 \u2014\u2014 \u8fd9\u662f\u6536\u7d27\u8bef\u62a5\u7684\u5173\u952e\u3002
CJK_LEAD_MARKERS = (
    "\u5938\u2193", "\u8de8\u2193", "\u5938\u514b\u2193", "\u81ea\u63d0", "\u8de8\u58f3", "\u5938\u58f3", "\u8de8\u514b",
    "\u5938\u514b\uff1a", "\u8de8\u514b\uff1a", "k\u58f3", "K\u58f3", "k\u514b", "K\u514b",
)

#: \u5f15\u5bfc\u8bcd\u4e4b\u540e\u5141\u8bb8\u51fa\u73b0\u7684\u566a\u58f0\u5b57\u7b26\uff08\u7bad\u5934/\u5192\u53f7/\u7a7a\u683c/emoji \u7b49\uff09
_LEAD_LOOKBACK = 8

#: \u547d\u4e2d\u8fd9\u4e9b\u8bcd\u8bf4\u660e\u66f4\u50cf**\u8d44\u6e90\u540d**\u800c\u975e\u53e3\u4ee4
RESOURCE_HINTS = (
    "\u5168\u96c6", "\u5b8c\u7ed3", "\u66f4\u65b0", "\u7b2c", "\u96c6", "\u5b63", "\u90e8", "\u7535\u5f71", "\u52a8\u6f2b", "\u5c0f\u8bf4",
    "\u6559\u7a0b", "\u7efc\u827a", "\u77ed\u5267", "4K", "\u9ad8\u6e05", "\u56fd\u8bed", "\u4e2d\u5b57", "\u58c1\u7eb8", "\u4e66\u7c4d",
    "\u8d44\u6e90", "\u5206\u4eab", "\u7f51\u76d8", "\u4e91\u76d8", "https", "http", "\u4ee5\u4e0a",
)

#: \u4e09\u6001\u5224\u5b9a\uff1a\u5df2\u89e3\u6790 / \u770b\u7740\u50cf\u53e3\u4ee4\u4f46\u672a\u89e3\u6790 / \u6839\u672c\u4e0d\u662f\u53e3\u4ee4\u3002
#: redian \u7684 `_looks_like_kouling` \u5c31\u662f\u8fd9\u4e2a\u5b9a\u4f4d \u2014\u2014 **\u8bc6\u522b \u2260 \u89e3\u6790**\uff1a
#: "\u770b\u7740\u662f\u53e3\u4ee4\u4f46\u6ca1\u89e3\u5f00"\u8981\u7559\u4e0b"\u8fd8\u6709\u6551"\u7684\u4f59\u5730\uff0c\u4e0d\u80fd\u4e00\u5200\u5224\u6b7b\u3002
KIND_RESOLVED = "resolved"
KIND_CANDIDATE = "candidate"
KIND_NOT_KOUling = "not_a_kouling"

#: 已知的规避写法前后缀（redian 实测）
EVASION_AFFIXES = ("咐置", "叩苓", "复制", "口令")

PARSE_URL = "https://utoken2.quark.cn/utoken/v2/parse"
PARSE_URL_BACKUP = "https://utoken2.uc.cn/utoken/v2/parse"
APP = "QUARK"
KEY_NUMBER = "12001"          # → 0x2ee1
KEY_NUMBER_HEX = "2ee1"

_RE_PWD_ID = re.compile(r'"pwd_id":"([A-Za-z0-9]+)"')

_UA = ("Mozilla/5.0 (Linux; Android 14; M2011K2C) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/125.0 Mobile Safari/537.36 Quark/7.5.0")


@dataclass(frozen=True, slots=True)
class KoulingCandidate:
    """一条口令候选。"""

    form: str          # "ascii" | "cjk"
    raw: str           # 命中的原始片段
    clipboard: str
    identifier: str
    share_secret: str
    #: cjk 形态为 True —— 需要在夸克 App 里验证是"真口令"还是"规避写法"
    needs_verification: bool = False


@dataclass(frozen=True, slots=True)
class KoulingResult:
    """解析结果。"""

    ok: bool
    pwd_id: str = ""
    share_code: str = ""
    reason: str = ""
    #: True = **环境故障**（签名服务没起/网络失败），≠「这条没有口令」。
    #: 上层据此**不能**把线索判死，否则一次抖动会永久丢失它们。
    env_error: bool = False
    #: True = 服务端收下了请求（`success=True`）但**没给出分享码**。
    #: 实测最可能是**口令已过期**（夸克口令有时效）——
    #: 这是独立的一态，不要与"解析失败"混为一谈。
    expired: bool = False


def find_candidates(text: str) -> list[KoulingCandidate]:
    """从文本中找出全部口令候选（不发起网络请求）。"""
    out: list[KoulingCandidate] = []

    for m in ASCII_TOKEN_RE.finditer(text):
        token = m.group(1)
        out.append(KoulingCandidate(
            form="ascii", raw=m.group(0),
            clipboard=f"/~{token}~:/", identifier="~", share_secret=token,
        ))

    for m in CJK_CANDIDATE_RE.finditer(text):
        s = m.group(0)
        out.append(KoulingCandidate(
            form="cjk", raw=s, clipboard=s, identifier=s[:-1], share_secret="",
            needs_verification=True,
        ))

    return out


def looks_like_evasion(text: str) -> bool:
    """粗判是否为「规避写法」（如 `咐置…叩苓`）——用于降低误报。"""
    return any(a in text for a in EVASION_AFFIXES)


def classify(text: str) -> str:
    """判定一段文本属于**哪一种**口令形态（不发起网络请求）。

    这是「识别」而非「解析」——对应 redian 的 `_looks_like_kouling` 定位。

    Returns:
        KIND_RESOLVED  —— 含 ASCII 口令，可直接走解析链（未解析时不算 resolved）
        KIND_CANDIDATE —— 看着像中文口令，**还没解开，还有救**
        KIND_NOT_KOUling —— 根本不是口令
    """
    if ASCII_TOKEN_RE.search(text):
        return KIND_RESOLVED
    return classify_cjk(text)


def find_cjk_tokens(text: str) -> list[str]:
    """返回文本里**通过全部收紧条件**的中文口令串。

    与 `find_candidates` 不同：这里只给"锚定过引导词、长度合规、不含资源名特征词"
    的串。**抽取阶段必须用它**，否则会把普通标题里的连续汉字整段收进来
    （实测：120 条样本会误收 385 个片段）。
    """
    out: list[str] = []
    whole = text.strip()
    for m in CJK_CANDIDATE_RE.finditer(text):
        s = m.group(0)
        if not (CJK_TOKEN_MIN <= len(s) <= CJK_TOKEN_MAX):
            continue
        if any(h in s for h in RESOURCE_HINTS):
            continue
        head = text[max(0, m.start() - _LEAD_LOOKBACK):m.start()]
        anchored = any(k in head for k in CJK_LEAD_MARKERS)
        # 整段文本就只有这一个串（redian ground truth 的形态）
        standalone = (not text[:m.start()].strip() and not text[m.end():].strip())
        if anchored or standalone or whole == s:
            out.append(s)
    return out


def classify_cjk(text: str) -> str:
    """判定文本里的中文串是不是口令候选。

    收紧依据（redian 实测 + 本项目在 120 条真实样本上的验证）：

      * 真中文口令是 **8-16 个随机汉字**（redian ground truth：`伏脂乞台盆蛙盛洞座`）；
      * **必须锚定引导词**（`夸↓` / `跨壳` / `自提` / `k壳`…）——
        中文无空格，只按长度匹配会把普通标题整段吃掉（实测误报 385 条）；
      * 命中资源名特征词（`全集`/`第…集`/`4K`…）的按资源名处理。
    """
    return KIND_CANDIDATE if find_cjk_tokens(text) else KIND_NOT_KOUling


def extract_resource_name(text: str, *, limit: int = 80) -> str | None:
    """从口令帖里抽出**资源名**，供"解不出口令"时的兜底匹配使用。

    redian 的实测结论（2026-10-11，107 条抖音口令）：63 条是解不出的变体字，
    但它们**不需要解析** —— 把资源名拿去自己的资源库匹配，命中率 15/15。

    本项目据此保留同一条退路：口令解析失败时，用资源名去搜索/匹配。
    """
    # 1) 《…》 是红点最稳的资源名形态
    m = re.search(r"《([^》]{1,60})》", text)
    if m:
        return m.group(1).strip()[:limit]
    # 2) 【…】 次之
    m = re.search(r"【([^】]{1,60})】", text)
    if m:
        return m.group(1).strip()[:limit]
    # 3) 去掉口令引导词、口令候选串与噪声词后，取**首段**作为资源名
    #    （标题头通常就是资源名，别做过度筛选，否则会挑出"中文字幕"这类碎片）
    cleaned = text
    for k in CJK_LEAD_MARKERS:
        cleaned = cleaned.replace(k, " ")
    cleaned = CJK_CANDIDATE_RE.sub(" ", cleaned)
    cleaned = ASCII_TOKEN_RE.sub(" ", cleaned)
    for h in ("链接", "网盘", "分享", "提取码", "密码", "夸克", "百度", "迅雷", "自提"):
        cleaned = cleaned.replace(h, " ")
    parts = [p.strip() for p in re.split(r"[\s\n,，。、|｜/]+", cleaned) if p.strip()]
    for p in parts:
        if len(p) >= 2:
            return p[:limit]
    return None


class QuarkSignClient:
    """本机 unidbg 签名服务客户端（明文 TCP，一行一问一答）。

    协议：`{token}\\t{密钥号}\\t{base64(内容)}\\n` → `OK {40位hex}` 或 `ERR {原因}`
    """

    def __init__(self, host: str = "127.0.0.1", port: int = 29341,
                 token: str = "", timeout: float = 30.0) -> None:
        self._host = host
        self._port = port
        self._token = token
        self._timeout = timeout

    def sign(self, content: str) -> str:
        """求 20 字节裸签名（40 位小写 hex）。失败一律抛 KoulingError。"""
        if not self._token:
            raise KoulingError("未配置签名服务令牌（QUARK_SIGN_TOKEN）")
        # 内容必须 base64 —— 真实输入常带换行，行式协议会被截断
        payload = f"{self._token}\t{KEY_NUMBER}\t{base64.b64encode(content.encode()).decode()}\n"
        try:
            with socket.create_connection((self._host, self._port), self._timeout) as sock:
                sock.settimeout(self._timeout)
                sock.sendall(payload.encode())
                buf = bytearray()
                while b"\n" not in buf:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    buf.extend(chunk)
        except OSError as exc:
            raise KoulingError(f"连不上签名服务 {self._host}:{self._port}: {exc}") from exc

        line = bytes(buf).decode("utf-8", "replace").strip()
        if not line.startswith("OK "):
            raise KoulingError(f"签名服务返回失败: {line or '(空响应)'}")
        sig = line[3:].strip().lower()
        if len(sig) != 40 or any(c not in "0123456789abcdef" for c in sig):
            raise KoulingError(f"签名形状不对: {sig!r}")
        return sig


class KoulingError(RuntimeError):
    """签名服务不可用或返回失败 —— 属于**环境故障**，不是「没有口令」。"""


async def parse_candidate(
    cand: KoulingCandidate,
    signer: QuarkSignClient,
    *,
    client: httpx.AsyncClient | None = None,
    timeout: float = 20.0,
) -> KoulingResult:
    """把一条口令候选换成分享码。**不抛网络异常**，全部落进返回值。"""
    timestamp = str(int(time.time() * 1000))
    content = APP + cand.clipboard + cand.identifier + cand.share_secret + timestamp

    try:
        bare = signer.sign(content)
    except KoulingError as exc:
        return KoulingResult(ok=False, reason=f"签名服务不可用: {exc}", env_error=True)

    body = {
        "app": APP, "clipboard": cand.clipboard, "identifier": cand.identifier,
        "shareSecret": cand.share_secret, "timestamp": timestamp, "kps": "",
        "sign": KEY_NUMBER_HEX + bare,
    }

    owns = client is None
    http = client or httpx.AsyncClient(timeout=timeout)
    try:
        try:
            resp = await http.post(PARSE_URL, json=body,
                                   headers={"User-Agent": _UA, "Content-Type": "application/json"})
        except httpx.HTTPError as exc:
            return KoulingResult(ok=False, reason=f"HTTP 失败: {exc}", env_error=True)

        try:
            data = resp.json()
        except ValueError:
            return KoulingResult(ok=False, reason=f"响应非 JSON: HTTP {resp.status_code}")

        payload = data.get("data") or {}
        android_url = urllib.parse.unquote(str(payload.get("androidUrl") or ""))
        m = _RE_PWD_ID.search(android_url)
        pwd_id = m.group(1) if m else ""
        share_code = str(payload.get("shareCode") or payload.get("share_code") or "")
        ok = bool(resp.status_code == 200 and data.get("success") and pwd_id)
        # `success=True` 但无 pwd_id —— 服务端收下了却没给分享码，实测多为口令过期
        expired = bool(not ok and resp.status_code == 200 and data.get("success"))

        return KoulingResult(
            ok=ok, pwd_id=pwd_id, share_code=share_code, expired=expired,
            reason="" if ok else (f"服务端未给出分享码: HTTP {resp.status_code} "
                                  f"success={data.get('success')} code={data.get('code')}"),
        )
    finally:
        if owns:
            await http.aclose()
