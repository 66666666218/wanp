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

        return KoulingResult(
            ok=ok, pwd_id=pwd_id, share_code=share_code,
            reason="" if ok else (f"服务端未给出分享码: HTTP {resp.status_code} "
                                  f"success={data.get('success')} code={data.get('code')}"),
        )
    finally:
        if owns:
            await http.aclose()
