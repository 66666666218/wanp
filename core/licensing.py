"""离线授权（License）：机器码 + Ed25519 签名，不联网校验。

设计边界：
- 授权文件只决定「版本能力上限」（账号数/团队席位/是否可商用），
  不是安全边界；真正敏感的是 mp cookie，见 publishers/mp_session.py。
- 默认不强制（LICENSE_ENFORCE=0）：未激活也能按试用额度使用，
  避免本机自用被自己的授权逻辑卡住。发行版可在 .env 里打开强制。
- 私钥**永远不随仓库发布**。签发工具见 tools/make_license.py。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import platform
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from config.settings import HOME, settings

#: 发行方公钥（Ed25519 raw, urlsafe-base64）。私钥在 D:\code\gzhzdfw-secrets\license_private.pem
DEFAULT_PUBKEY = "ztzgPg-voIc7foov2851POU0iGo6zb3rpusPh8f97CM="

#: 未激活/过期时的试用额度
TRIAL_LIMITS = {"max_accounts": 2, "max_users": 1, "team": False}
PERSONAL_LIMITS = {"max_accounts": 10, "max_users": 1, "team": False}
TEAM_LIMITS = {"max_accounts": 50, "max_users": 20, "team": True}

EDITION_NAMES = {
    "trial": "试用版",
    "personal": "个人版",
    "team": "团队版",
}


class LicenseError(ValueError):
    """授权文件缺失/过期/机器不匹配/配额超限。"""


@dataclass
class LicenseStatus:
    activated: bool = False
    valid: bool = False
    edition: str = "trial"
    edition_name: str = "试用版"
    issued_to: str = ""
    expires: str = ""
    days_left: int | None = None
    machine: str = ""
    machine_ok: bool = True
    limits: dict[str, Any] = field(default_factory=lambda: dict(TRIAL_LIMITS))
    enforced: bool = False
    error: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "activated": self.activated,
            "valid": self.valid,
            "edition": self.edition,
            "edition_name": self.edition_name,
            "issued_to": self.issued_to,
            "expires": self.expires,
            "days_left": self.days_left,
            "machine": self.machine,
            "machine_ok": self.machine_ok,
            "limits": self.limits,
            "enforced": self.enforced,
            "error": self.error,
        }


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _b64d(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _machine_guid() -> str:
    """Windows 安装级唯一 ID；拿不到时退回 MAC，再退回主机名。"""
    if platform.system() == "Windows":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SOFTWARE\Microsoft\Cryptography",
                0,
                winreg.KEY_READ | getattr(winreg, "KEY_WOW64_64KEY", 0),
            ) as k:
                value, _ = winreg.QueryValueEx(k, "MachineGuid")
                if value:
                    return str(value)
        except Exception:  # noqa: BLE001 - 读注册表失败就降级
            pass
    node = uuid.getnode()
    if node:
        return f"{platform.node()}-{node:012x}"
    return platform.node() or "unknown"


def machine_code() -> str:
    """稳定机器码：换网卡/换用户名不变，换机器会变。"""
    raw = "|".join(
        [
            "gzhzdfw",
            platform.system(),
            platform.machine(),
            _machine_guid(),
        ]
    )
    digest = hashlib.sha256(raw.encode("utf-8")).digest()
    body = base64.b32encode(digest[:10]).decode().rstrip("=")
    return "-".join(body[i : i + 5] for i in range(0, len(body), 5))


def _license_file() -> Path:
    return HOME / "license.key"


def _pubkey() -> str:
    return os.getenv("GZH_LICENSE_PUBKEY") or DEFAULT_PUBKEY


def _verify(payload_b64: str, sig_b64: str) -> dict[str, Any]:
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except Exception as exc:
        raise LicenseError("缺少 cryptography 依赖，无法校验授权") from exc

    try:
        pub = Ed25519PublicKey.from_public_bytes(_b64d(_pubkey()))
        pub.verify(_b64d(sig_b64), payload_b64.encode("ascii"))
    except InvalidSignature as exc:
        raise LicenseError("授权签名无效（可能被改动过）") from exc
    except Exception as exc:
        raise LicenseError(f"授权格式错误: {exc}") from exc

    try:
        data = json.loads(_b64d(payload_b64))
    except Exception as exc:
        raise LicenseError("授权内容不是合法 JSON") from exc
    if not isinstance(data, dict) or data.get("v") != 1:
        raise LicenseError("授权版本不支持")
    return data


def parse_key(key: str) -> dict[str, Any]:
    text = (key or "").strip()
    if text.count(".") != 1:
        raise LicenseError("授权码格式应为 <payload>.<signature>")
    payload_b64, sig_b64 = text.split(".", 1)
    return _verify(payload_b64, sig_b64)


def _limits_for(payload: dict[str, Any]) -> dict[str, Any]:
    edition = str(payload.get("edition") or "personal")
    base = dict(TEAM_LIMITS if edition == "team" else PERSONAL_LIMITS)
    for k in ("max_accounts", "max_users"):
        try:
            v = int(payload.get(k) or 0)
        except (TypeError, ValueError):
            v = 0
        if v > 0:
            base[k] = v
    base["team"] = bool(base["team"] or payload.get("team"))
    return base


def _expiry(payload: dict[str, Any]) -> tuple[str, int | None, bool]:
    raw = str(payload.get("expires") or "").strip()
    if not raw:
        return "", None, True
    try:
        exp = date.fromisoformat(raw)
    except ValueError:
        return raw, None, False
    left = (exp - date.today()).days
    return exp.isoformat(), left, left >= 0


def read_key() -> str:
    env = os.getenv("GZH_LICENSE_KEY", "").strip()
    if env:
        return env
    p = _license_file()
    try:
        return p.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _cloud_card_valid() -> bool:
    """有效云端卡密时，不再按离线试用额度硬拦（两套授权解耦）。"""
    if not settings.license_enforce:
        return False
    try:
        from core import cloud_license

        return bool(cloud_license.status(refresh=False).valid)
    except Exception:  # noqa: BLE001
        return False


def status() -> LicenseStatus:
    st = LicenseStatus(
        machine=machine_code(),
        enforced=settings.license_enforce and not _cloud_card_valid(),
    )
    key = read_key()
    if not key:
        st.error = "未激活，按试用额度运行"
        return st

    st.activated = True
    try:
        payload = parse_key(key)
    except LicenseError as exc:
        st.error = str(exc)
        return st

    st.edition = str(payload.get("edition") or "personal")
    st.edition_name = EDITION_NAMES.get(st.edition, st.edition)
    st.issued_to = str(payload.get("issued_to") or "")
    st.expires, st.days_left, not_expired = _expiry(payload)
    bound = str(payload.get("machine") or "").strip()
    st.machine_ok = (not bound) or bound == "*" or bound == st.machine
    st.limits = _limits_for(payload)
    st.valid = not_expired and st.machine_ok
    if not st.machine_ok:
        st.error = "授权绑定的机器码与本机不一致"
    elif not not_expired:
        st.error = "授权已过期"
    return st


def activate(key: str) -> LicenseStatus:
    payload = parse_key(key)
    exp, _, not_expired = _expiry(payload)
    if not not_expired:
        raise LicenseError(f"授权已过期（{exp}）")
    bound = str(payload.get("machine") or "").strip()
    if bound and bound != "*" and bound != machine_code():
        raise LicenseError("授权绑定的机器码与本机不一致")
    HOME.mkdir(parents=True, exist_ok=True)
    _license_file().write_text(key.strip() + "\n", encoding="utf-8")
    try:
        os.chmod(_license_file(), 0o600)
    except OSError:
        pass
    return status()


def deactivate() -> None:
    try:
        _license_file().unlink()
    except FileNotFoundError:
        pass


def limits() -> dict[str, Any]:
    st = status()
    return st.limits if st.valid else dict(TRIAL_LIMITS)


def check_account_slot(current_count: int) -> None:
    """新增公众号登录态前调用。未开启强制时永远放行。"""
    st = status()
    if not st.enforced:
        return
    cap = int(st.limits.get("max_accounts") or 0)
    if cap and current_count >= cap:
        raise LicenseError(
            f"{st.edition_name}最多 {cap} 个公众号，当前 {current_count} 个；"
            "升级授权后可继续添加"
        )


def check_user_slot(current_count: int) -> None:
    st = status()
    if not st.enforced:
        return
    cap = int(st.limits.get("max_users") or 0)
    if cap and current_count >= cap:
        raise LicenseError(
            f"{st.edition_name}最多 {cap} 个团队账号，当前 {current_count} 个；"
            "升级到团队版后可继续添加"
        )


def issue(
    private_key_pem: bytes | str,
    *,
    edition: str = "personal",
    issued_to: str = "",
    machine: str = "*",
    expires: str | None = None,
    max_accounts: int = 0,
    max_users: int = 0,
) -> str:
    """签发授权码（只给发行方工具用，不在服务端调用）。"""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    if isinstance(private_key_pem, str):
        private_key_pem = private_key_pem.encode()
    priv = serialization.load_pem_private_key(private_key_pem, password=None)
    if not isinstance(priv, Ed25519PrivateKey):
        raise LicenseError("私钥不是 Ed25519")
    payload = {
        "v": 1,
        "edition": edition,
        "issued_to": issued_to,
        "machine": machine or "*",
        "expires": expires or "",
        "max_accounts": int(max_accounts or 0),
        "max_users": int(max_users or 0),
        "issued_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    payload_b64 = _b64e(raw.encode("utf-8"))
    sig = priv.sign(payload_b64.encode("ascii"))
    return f"{payload_b64}.{_b64e(sig)}"


def summary_line() -> str:
    st = status()
    if st.valid:
        left = "永久" if st.days_left is None else f"剩 {st.days_left} 天"
        return f"{st.edition_name} · {left}"
    return f"试用额度（{st.limits['max_accounts']} 个号）"
