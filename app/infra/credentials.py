# -*- coding: utf-8 -*-
"""凭据加密存储(Fernet)。

★ 明文**绝不落盘**。丢失 `secret_key` 会导致库里所有加密凭据无法解密 ——
首次运行时务必把它写进 `.env` 并备份。
"""
from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Credential
from config.settings import get_settings
from vendor._compat import get_logger

_WARNED = False


def _fernet() -> Fernet:
    """从 `secret_key` 造 Fernet。

    `secret_key` 允许两种形态:
    1. 标准 Fernet key(32 字节 base64)
    2. 任意口令 —— 用 sha256 派生(方便人写,但**换了就解不开旧的**)

    ⚠️ 没配 `secret_key` 时**不能静默**。以前这里直接 `print(..., file=sys.stderr)`,
    有两个问题:一是绕过日志系统(日志采集器抓不到,重启后查不到),
    二是把密钥明文打到控制台/终端记录里。
    现在改成走 logger,并且**只在 debug 模式下打印 key 本体** ——
    正常情况下只提示"去 .env 生成一个",让人主动去取。
    """
    global _WARNED
    st = get_settings()
    raw = (st.secret_key or "").strip()
    if not raw:
        # ★ 临时密钥由固定口令 `dev-insecure` **确定性派生** —— 先算一次,
        #   日志和返回值用同一个(2026-10-26 夜审第 4 轮)。
        #   旧代码在 debug 日志里现生成一个随机 key 打出去
        #   (`Fernet.generate_key()`):日志写着"本次临时密钥",给的却是一个
        #   **从未参与加解密**的 key —— 照它排查"凭据为什么解不开"会被彻底
        #   带偏(假接线:看着打印了 key,实际接的是别的东西)。
        _tmp = base64.urlsafe_b64encode(hashlib.sha256(b"dev-insecure").digest())
        if not _WARNED:
            _WARNED = True
            log = get_logger(__name__)
            log.warning("未配置 secret_key,已用临时口令派生 —— "
                        "重启后旧凭据将**无法解密**。请执行 "
                        "python -c \"from cryptography.fernet import Fernet;"
                        "print(Fernet.generate_key().decode())\" "
                        "生成一个并写进 .env")
            if st.debug:
                log.warning("debug 模式,本次临时密钥:%s", _tmp.decode())
        return Fernet(_tmp)
    try:
        return Fernet(raw.encode())
    except (ValueError, TypeError):
        key = base64.urlsafe_b64encode(hashlib.sha256(raw.encode()).digest())
        return Fernet(key)


def encrypt(plain: str) -> str:
    return _fernet().encrypt((plain or "").encode("utf-8")).decode()


def decrypt(blob: str) -> str:
    if not blob:
        return ""
    try:
        return _fernet().decrypt(blob.encode()).decode("utf-8")
    except Exception:  # noqa: BLE001 - 解不开就当没有,别把调用方带崩
        return ""


def set_credential(db: Session, account_id: int, kind: str, plain: str) -> None:
    row = db.scalars(select(Credential).where(Credential.account_id == account_id,
                                              Credential.kind == kind)).first()
    blob = encrypt(plain)
    if row:
        row.encrypted_blob = blob
    else:
        row = Credential(account_id=account_id, kind=kind, encrypted_blob=blob)
    db.add(row)
    db.commit()


def credential_of(account, kind: str) -> str:
    """取某账号的某类凭据明文。从 DB 读(需要 account 已带 session 上下文)。"""
    from app.db.database import get_session_factory

    if account is None:
        return ""
    with get_session_factory()() as db:
        row = db.scalars(select(Credential).where(
            Credential.account_id == account.id,
            Credential.kind == kind)).first()
        return decrypt(row.encrypted_blob) if row else ""
