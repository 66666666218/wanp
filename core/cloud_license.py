"""云端卡密客户端 —— 对接已部署的 license_server。

协议（wanp.tian1she.xyz）：
- POST /activate    {card_key, machine_code} → {expires_at, ts, sig}
- POST /heartbeat   {card_key, machine_code} → {ok, expires_at, ts, sig}
- POST /action_token{card_key, machine_code, action} → {ok, ts, sig}
- POST /llm/chat/completions  Authorization: Bearer <card_key>|<machine_code>

签名是 Ed25519(card|machine|expires|ts)，公钥内嵌在客户端；改本地缓存
或把服务地址指向假服务器都伪造不出有效签名。卡密本身用本机 MP_ENC_KEY
加密后落盘，不存明文。
"""
from __future__ import annotations

import base64
import json
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import requests

from config.settings import HOME, settings
from core.version import VERSION as CLIENT_VERSION

#: license_server 的 Ed25519 公钥（raw, urlsafe-base64，无 padding）
CLOUD_PUBKEY = "xIW_IZcEKCfcLMUtpVUGRivD34KyfNHijmZgnzvBjSE"
_CARD_RE = re.compile(r"^[0-9a-f]{20}$")
_TS_FMT = "%Y-%m-%d %H:%M:%S"
_lock = threading.Lock()


class CloudLicenseError(ValueError):
    """未激活/已过期/被禁用/签名无效/网络失败。"""


@dataclass
class CloudStatus:
    active: bool = False
    valid: bool = False
    product: str = ""
    card_tail: str = ""
    machine_code: str = ""
    expires_at: str = ""
    days_left: float | None = None
    reason: str = ""
    last_check: float = 0.0

    def as_dict(self) -> dict:
        return {
            "active": self.active,
            "valid": self.valid,
            "product": self.product,
            "card_tail": self.card_tail,
            "machine_code": self.machine_code,
            "expires_at": self.expires_at,
            "days_left": self.days_left,
            "reason": self.reason,
            "last_check": self.last_check,
        }


def _state_path() -> Path:
    return HOME / "cloud_license.json"


def _machine_code() -> str:
    from core.licensing import machine_code

    return machine_code()


def _pubkey():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    pad = "=" * (-len(CLOUD_PUBKEY) % 4)
    return Ed25519PublicKey.from_public_bytes(
        base64.urlsafe_b64decode(CLOUD_PUBKEY + pad))


def _verify(msg: str, sig_hex: str) -> bool:
    try:
        _pubkey().verify(bytes.fromhex(sig_hex or ""), msg.encode("utf-8"))
        return True
    except Exception:  # 签名错误一律当无效
        return False


def _encrypt_state(state: dict) -> str:
    from publishers.mp_session import _decrypt, _encrypt

    blob = _encrypt(state)
    # 自检：密钥不匹配时 _decrypt 会返回 None，提前暴露，别把密文当明文用
    if not isinstance(_decrypt(blob), dict):
        raise CloudLicenseError("本机加密密钥不可用，无法保存卡密")
    return blob


def _load_state() -> dict | None:
    p = _state_path()
    try:
        blob = p.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not blob:
        return None
    from publishers.mp_session import _decrypt

    data = _decrypt(blob)
    return data if isinstance(data, dict) else None


def _save_state(state: dict) -> None:
    p = _state_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(_encrypt_state(state), encoding="utf-8")
    except Exception as exc:
        raise CloudLicenseError(f"卡密保存失败: {exc}") from exc


def _server() -> str:
    return (settings.license_server_url or "").rstrip("/")


def _post(path: str, payload: dict, timeout: float = 15.0) -> dict:
    url = f"{_server()}{path}"
    try:
        r = requests.post(url, json=payload, timeout=timeout)
    except requests.RequestException as exc:
        raise CloudLicenseError(f"连接授权服务器失败: {exc}") from exc
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail") or r.text
        except Exception:
            detail = r.text
        raise CloudLicenseError(f"授权服务器拒绝({r.status_code}): {detail}")
    try:
        return r.json()
    except Exception as exc:
        raise CloudLicenseError("授权服务器返回格式异常") from exc


def _status_from(state: dict | None) -> CloudStatus:
    st = CloudStatus(machine_code=_machine_code())
    if not state:
        st.reason = "未激活：请先输入卡密"
        return st
    st.active = True
    st.product = str(state.get("product") or settings.license_product)
    card = str(state.get("card_key") or "")
    st.card_tail = card[-4:] if card else ""
    st.expires_at = str(state.get("expires_at") or "")
    st.last_check = float(state.get("last_check") or 0)
    if state.get("machine_code") != st.machine_code:
        st.reason = "机器码不匹配：卡密已绑定其他电脑"
        return st
    msg = f"{card}|{state.get('machine_code')}|{st.expires_at}|{state.get('ts')}"
    if not _verify(msg, str(state.get("sig") or "")):
        st.reason = "授权签名无效（缓存被改动或来源不可信）"
        return st
    if st.expires_at:
        try:
            exp = datetime.strptime(st.expires_at, _TS_FMT)
            left = (exp - datetime.now()).total_seconds() / 86400
            st.days_left = round(left, 2)
            if left <= 0:
                st.reason = "卡密已过期"
                return st
        except ValueError:
            st.reason = "到期时间格式异常"
            return st
    if state.get("revoked_reason"):
        st.reason = str(state["revoked_reason"])
        return st
    st.valid = True
    return st


def status(refresh: bool = False) -> CloudStatus:
    """读取本地已签名状态；refresh=True 且超过心跳间隔时联网续签。"""
    state = _load_state()
    st = _status_from(state)
    if not st.valid or not state:
        return st
    interval = max(1, int(getattr(settings, "license_heartbeat_min", 10) or 10)) * 60
    if refresh and time.time() - float(state.get("last_check") or 0) >= interval:
        try:
            return heartbeat()
        except CloudLicenseError as exc:
            st.reason = str(exc)
            # 必须联网：超过宽限期仍失败就判无效；宽限默认 0
            grace = float(getattr(settings, "license_offline_grace_hours", 0) or 0)
            if grace <= 0:
                st.valid = False
    return st


def activate(card_key: str) -> CloudStatus:
    card = (card_key or "").strip().lower()
    if not _CARD_RE.match(card):
        raise CloudLicenseError("卡密格式不对（应为 20 位十六进制）")
    mc = _machine_code()
    data = _post("/activate", {"card_key": card, "machine_code": mc})
    exp = str(data.get("expires_at") or "")
    ts = str(data.get("ts") or "")
    sig = str(data.get("sig") or "")
    if not _verify(f"{card}|{mc}|{exp}|{ts}", sig):
        raise CloudLicenseError("激活响应签名无效，拒绝使用")
    state = {
        "v": 1,
        "card_key": card,
        "machine_code": mc,
        "expires_at": exp,
        "ts": ts,
        "sig": sig,
        "product": settings.license_product,
        "last_check": time.time(),
        "revoked_reason": "",
    }
    _save_state(state)
    return _status_from(state)


def heartbeat() -> CloudStatus:
    state = _load_state()
    if not state:
        raise CloudLicenseError("未激活：请先输入卡密")
    card = str(state.get("card_key") or "")
    mc = str(state.get("machine_code") or "")
    data = _post("/heartbeat", {"card_key": card, "machine_code": mc})
    if data.get("ok") is False:
        state["revoked_reason"] = str(data.get("reason") or "授权已失效")
        state["last_check"] = time.time()
        _save_state(state)
        return _status_from(state)
    exp = str(data.get("expires_at") or "")
    ts = str(data.get("ts") or "")
    sig = str(data.get("sig") or "")
    if not _verify(f"{card}|{mc}|{exp}|{ts}", sig):
        raise CloudLicenseError("心跳响应签名无效，拒绝使用")
    state.update({
        "expires_at": exp, "ts": ts, "sig": sig,
        "last_check": time.time(), "revoked_reason": "",
    })
    _save_state(state)
    return _status_from(state)


def action_token(action: str = "publish") -> str:
    """高价值动作前拿短时令牌；卡被禁用/过期/换机都会在这里被拒。"""
    st = status(refresh=True)
    if not st.valid:
        raise CloudLicenseError(st.reason or "授权无效")
    state = _load_state() or {}
    card = str(state.get("card_key") or "")
    mc = str(state.get("machine_code") or "")
    data = _post("/action_token",
                 {"card_key": card, "machine_code": mc, "action": action,
                  "client_version": CLIENT_VERSION})
    ts = str(data.get("ts") or "")
    sig = str(data.get("sig") or "")
    if not _verify(f"action|{action}|{card}|{mc}|{ts}", sig):
        raise CloudLicenseError("动作令牌签名无效")
    return sig


def llm_credentials() -> tuple[str, str]:
    """返回 (base_url, bearer_token)。token 形如 `卡密|机器码`，由服务端校验。"""
    st = status(refresh=True)
    if not st.valid:
        raise CloudLicenseError(st.reason or "授权无效，无法调用云端 AI")
    state = _load_state() or {}
    card = str(state.get("card_key") or "")
    mc = str(state.get("machine_code") or "")
    return _server(), f"{card}|{mc}"


def generate_rewrite(payload: dict, decision_token: str = "") -> tuple[str, str, int]:
    """云端结构化洗稿：prompt 在服务端组装，客户端只发素材与参数。"""
    st = status(refresh=True)
    if not st.valid:
        raise CloudLicenseError(st.reason or "授权无效，无法调用云端 AI")
    state = _load_state() or {}
    card = str(state.get("card_key") or "")
    mc = str(state.get("machine_code") or "")
    body = {
        "card_key": card,
        "machine_code": mc,
        "product": settings.license_product,
        "task": "rewrite",
        "decision_token": decision_token,
        "client_version": CLIENT_VERSION,
        **payload,
    }
    data = _post("/llm/generate", body, timeout=220)
    return (str(data.get("content") or ""),
            str(data.get("model") or ""),
            int(data.get("tokens") or 0))


def _content_sha(title: str, content: str) -> str:
    import hashlib

    return hashlib.sha256(f"{title}\n{content}".encode()).hexdigest()


def _policy_msg(action: str, card: str, mc: str, verdict: str,
                content_sha: str, ts: str) -> str:
    return f"policy|{action}|{card}|{mc}|{verdict}|{content_sha}|{ts}"


def _parse_policy_token(token: str) -> tuple[dict | None, str]:
    import base64
    import json as _json

    try:
        b64, sig = (token or "").split(".", 1)
        pad = "=" * (-len(b64) % 4)
        data = _json.loads(base64.urlsafe_b64decode(b64 + pad))
        return (data if isinstance(data, dict) else None), sig
    except Exception:  # noqa: BLE001
        return None, ""


def policy_check(title: str, content: str,
                 action: str = "generate") -> tuple[str, list[str], str]:
    """云端权威判定：返回 (allow/hold/deny, reasons, decision_token)。"""
    st = status(refresh=True)
    if not st.valid:
        raise CloudLicenseError(st.reason or "授权无效，无法做内容判定")
    state = _load_state() or {}
    card = str(state.get("card_key") or "")
    mc = str(state.get("machine_code") or "")
    body = {
        "card_key": card,
        "machine_code": mc,
        "product": settings.license_product,
        "action": action,
        "title": title,
        "content": content,
        "client_version": CLIENT_VERSION,
    }
    data = _post("/policy/check", body, timeout=20)
    verdict = str(data.get("verdict") or "deny")
    reasons = [str(x) for x in (data.get("reasons") or [])]
    token = str(data.get("token") or "")
    sha = str(data.get("content_sha") or "")
    if token:
        payload, sig = _parse_policy_token(token)
        if (not payload or payload.get("verdict") != verdict
                or not _verify(_policy_msg(action, card, mc, verdict,
                                           sha, str(payload.get("ts") or "")), sig)):
            raise CloudLicenseError("内容判定令牌签名无效")
        if sha and sha != _content_sha(title, content):
            raise CloudLicenseError("内容判定令牌与素材不匹配")
    return verdict, reasons, token


def decide(payload: dict) -> dict:
    """云端选题打分：客户端只发候选因子，服务端返回 score/action。"""
    st = status(refresh=True)
    if not st.valid:
        raise CloudLicenseError(st.reason or "授权无效，无法做选题打分")
    state = _load_state() or {}
    card = str(state.get("card_key") or "")
    mc = str(state.get("machine_code") or "")
    body = {
        "card_key": card,
        "machine_code": mc,
        "product": settings.license_product,
        "client_version": CLIENT_VERSION,
        **payload,
    }
    return _post("/decide", body, timeout=30)


def candidates(days: int = 7, limit: int = 30, keyword: str = "",
               min_read: int = 0, exclude_ids: set[int] | None = None,
               account_id: int = 0) -> list[dict] | None:
    """云端候选池。

    返回 None 表示当前没开云端候选（开发/本地模式），调用方走本地 redian；
    已开启时网络/授权/数据新鲜度失败一律抛错，**不做本地降级**。
    """
    if not getattr(settings, "cloud_candidates", False):
        return None
    st = status(refresh=True)
    if not st.valid:
        raise CloudLicenseError(st.reason or "授权无效，无法获取候选")
    state = _load_state() or {}
    card = str(state.get("card_key") or "")
    mc = str(state.get("machine_code") or "")
    body = {
        "card_key": card,
        "machine_code": mc,
        "product": settings.license_product,
        "account_id": int(account_id or 0),
        "days": int(days or 7),
        "limit": int(limit or 30),
        "keyword": keyword or "",
        "min_read": int(min_read or 0),
        "exclude_ids": sorted({int(x) for x in (exclude_ids or set())
                               if str(x).lstrip("-").isdigit()})[:500],
        "client_version": CLIENT_VERSION,
    }
    data = _post("/data/candidates", body, timeout=60)
    items = data.get("items")
    if not isinstance(items, list):
        raise CloudLicenseError("云端候选返回格式异常")
    return [x for x in items if isinstance(x, dict)]


def _publish_msg(action: str, card: str, mc: str, article_id: int,
                 content_sha: str, verdict: str, ts: str, nonce: str) -> str:
    return (f"publish|{action}|{card}|{mc}|{int(article_id)}|"
            f"{content_sha}|{verdict}|{ts}|{nonce}")


def publish_authorize(title: str, content: str, *,
                      account_id: int = 0, article_id: int = 0,
                      action: str = "publish") -> str:
    """发布前向云端换取一次性授权令牌。

    令牌绑定卡密/机器码/文章 id/内容 SHA/判定结果/时间戳/nonce。客户端在
    `publishers.dispatch.push_draft` 里强制校验；没有令牌或内容被改过都拒绝投放。
    仅安装版（LICENSE_ENFORCE=1）启用，开发/测试环境直接跳过。
    """
    if not getattr(settings, "license_enforce", False):
        return ""
    st = status(refresh=True)
    if not st.valid:
        raise CloudLicenseError(st.reason or "授权无效，无法发布")
    state = _load_state() or {}
    card = str(state.get("card_key") or "")
    mc = str(state.get("machine_code") or "")
    sha = _content_sha(title, content)
    body = {
        "card_key": card,
        "machine_code": mc,
        "product": settings.license_product,
        "action": action,
        "article_id": int(article_id or 0),
        "account_id": int(account_id or 0),
        "title": title,
        "content": content,
        "client_version": CLIENT_VERSION,
    }
    data = _post("/publish/authorize", body, timeout=30)
    verdict = str(data.get("verdict") or "deny")
    reasons = [str(x) for x in (data.get("reasons") or [])]
    if verdict == "deny":
        raise CloudLicenseError("云端拒绝发布: " + "；".join(reasons or ["内容命中红线"]))
    token = str(data.get("token") or "")
    if not token:
        raise CloudLicenseError("云端未返回发布授权令牌")
    payload, sig = _parse_policy_token(token)
    if not payload or payload.get("verdict") != verdict:
        raise CloudLicenseError("发布授权令牌格式异常")
    if int(payload.get("article_id") or 0) != int(article_id or 0):
        raise CloudLicenseError("发布授权令牌与文章不匹配")
    if str(payload.get("content_sha") or "") != sha:
        raise CloudLicenseError("发布授权令牌与内容不匹配")
    msg = _publish_msg(action, card, mc, int(article_id or 0), sha, verdict,
                       str(payload.get("ts") or ""), str(payload.get("nonce") or ""))
    if not _verify(msg, sig):
        raise CloudLicenseError("发布授权令牌签名无效")
    return token


def deactivate() -> None:
    with _lock:
        try:
            _state_path().unlink()
        except OSError:
            pass
