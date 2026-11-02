"""离线授权：机器码、签名、过期、机器绑定与额度强制。"""
from __future__ import annotations

import base64
from datetime import date, timedelta

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from core import licensing


@pytest.fixture()
def keypair(monkeypatch):
    priv = Ed25519PrivateKey.generate()
    pem = priv.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    pub = priv.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    monkeypatch.setenv("GZH_LICENSE_PUBKEY", base64.urlsafe_b64encode(pub).decode())
    monkeypatch.delenv("GZH_LICENSE_KEY", raising=False)
    return pem


@pytest.fixture()
def license_home(tmp_path, monkeypatch, keypair):
    monkeypatch.setattr(licensing, "HOME", tmp_path)
    monkeypatch.delenv("GZH_LICENSE_KEY", raising=False)
    monkeypatch.setenv("LICENSE_ENFORCE", "0")
    return tmp_path, keypair


def test_machine_code_is_stable():
    a = licensing.machine_code()
    b = licensing.machine_code()
    assert a == b
    assert len(a.split("-")) >= 3
    assert all(ch.isalnum() or ch == "-" for ch in a)


def test_issue_and_activate(license_home):
    _, pem = license_home
    key = licensing.issue(pem, edition="personal", issued_to="测试", machine="*")
    st = licensing.activate(key)
    assert st.valid
    assert st.activated
    assert st.edition == "personal"
    assert st.limits["max_accounts"] >= 1
    assert st.machine_ok


def test_machine_binding(license_home):
    _, pem = license_home
    key = licensing.issue(pem, machine="OTHER-MACHINE")
    with pytest.raises(licensing.LicenseError):
        licensing.activate(key)


def test_expired_license_rejected(license_home):
    _, pem = license_home
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    key = licensing.issue(pem, expires=yesterday)
    with pytest.raises(licensing.LicenseError):
        licensing.activate(key)


def test_tampered_key_rejected(license_home):
    _, pem = license_home
    key = licensing.issue(pem)
    payload, sig = key.split(".")
    tampered = base64.urlsafe_b64encode(b'{"v":1,"edition":"team"}').decode().rstrip("=")
    with pytest.raises(licensing.LicenseError):
        licensing.activate(f"{tampered}.{sig}")


def test_enforce_account_slot(license_home, monkeypatch):
    _, pem = license_home
    key = licensing.issue(pem, edition="personal", max_accounts=1)
    licensing.activate(key)
    from config.settings import settings

    monkeypatch.setattr(settings, "license_enforce", True)
    monkeypatch.setattr(licensing, "_cloud_card_valid", lambda: False)
    licensing.check_account_slot(0)
    with pytest.raises(licensing.LicenseError):
        licensing.check_account_slot(1)


def test_no_enforce_by_default(license_home):
    _, pem = license_home
    licensing.activate(licensing.issue(pem, max_accounts=1))
    licensing.check_account_slot(999)


def test_deactivate(license_home):
    _, pem = license_home
    licensing.activate(licensing.issue(pem))
    licensing.deactivate()
    st = licensing.status()
    assert not st.activated
    assert st.edition == "trial"


def test_cloud_card_disables_offline_enforcement(license_home, monkeypatch):
    """有有效云端卡密时，不再用离线试用额度硬拦。"""
    from config.settings import settings

    monkeypatch.setattr(settings, "license_enforce", True)
    monkeypatch.setattr(licensing, "_cloud_card_valid", lambda: True)
    assert licensing.status().enforced is False
