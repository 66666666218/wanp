"""mp 登录态的存取层 —— 加密落库。

与 core/accounts.py 的分工:
    accounts      = 官方 API 凭证(AppID/AppSecret, 需管理员启用)
    mp_accounts   = mp 后台登录态(扫码即可, 运营者身份也够用)
两条路线可以并行, 按号的情况分别走。
"""
from __future__ import annotations

import time
from collections.abc import Iterable

from core.db import connect
from publishers.mp_session import MPAccount, _decrypt, _encrypt


def _enc_token(token: str) -> str:
    value = token or ""
    if not value or value.startswith("enc:"):
        return value
    from publishers.mp_session import _encrypt

    return "enc:" + _encrypt(value)


def _dec_token(value: str) -> str:
    text = str(value or "")
    if not text.startswith("enc:"):
        return text
    from publishers.mp_session import _decrypt

    plain = _decrypt(text[4:])
    return plain if isinstance(plain, str) else text


def _row(r) -> MPAccount:
    a = MPAccount(
        id=int(r["id"] or 0),
        name=r["name"] or "",
        bizuin=r["bizuin"] or "",
        nickname=r["nickname"] or "",
        token=_dec_token(r["token"] or ""),
        note=r["note"] or "",
        updated_at=float(r["updated_at"] or 0.0),
        enabled=bool(r["enabled"]) if r["enabled"] is not None else True,
        tags=r["tags"] or "",
    )
    blob = _decrypt(r["cookies_blob"] or "")
    if isinstance(blob, dict):
        a.cookies = blob.get("cookies") or {}
        a.fingerprint = blob.get("fingerprint") or ""
        a.renew_owner = str(blob.get("renew_owner") or "self")
        a.ua = str(blob.get("ua") or "")
        a.proxy = str(blob.get("proxy") or "")
        a.proxy_group = str(blob.get("proxy_group") or "")
        a.browser_profile = str(blob.get("browser_profile") or "")
    return a


def save(acct: MPAccount) -> int:
    """按 bizuin 覆盖保存(同一号重复登录 = 刷新, 不堆行)。"""
    blob = _encrypt({"cookies": acct.cookies,
                     "fingerprint": acct.fingerprint or "",
                     "renew_owner": acct.renew_owner or "self",
                     "ua": acct.ua or "",
                     "proxy": acct.proxy or "",
                     "proxy_group": acct.proxy_group or "",
                     "browser_profile": acct.browser_profile or ""})
    with closing_conn() as c:
        row = c.execute("SELECT id FROM mp_accounts WHERE bizuin=?",
                        (acct.bizuin,)).fetchone()
        if row:
            c.execute("""UPDATE mp_accounts SET name=?, nickname=?, cookies_blob=?,
                         token=?, note=?, tags=?, enabled=?, updated_at=? WHERE id=?""",
                      (acct.name, acct.nickname, blob, _enc_token(acct.token),
                       acct.note, acct.tags or "", 1 if acct.enabled else 0,
                       time.time(), row["id"]))
            c.commit()
            acct.id = int(row["id"])
            return acct.id
        cur = c.execute("""INSERT INTO mp_accounts
                       (name, bizuin, nickname, cookies_blob, token, note, tags,
                        enabled, updated_at, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (acct.name, acct.bizuin, acct.nickname, blob, _enc_token(acct.token),
                     acct.note, acct.tags or "", 1 if acct.enabled else 0,
                     time.time(), time.time()))
        c.commit()
        acct.id = int(cur.lastrowid)
        return acct.id


def list_all() -> list[MPAccount]:
    with closing_conn() as c:
        rows = list(c.execute("SELECT * FROM mp_accounts ORDER BY is_default DESC, id"))
    return [_row(r) for r in rows]


def list_enabled() -> list[MPAccount]:
    """只返回在用的号 —— 封号/停用的行仍保留在库里，但不参与调度、续期和告警。"""
    return [a for a in list_all() if a.enabled]


def set_enabled(account_id: int, enabled: bool, note: str = "") -> bool:
    """停用/启用一个 mp 号（封号时用）。"""
    with closing_conn() as c:
        if note:
            cur = c.execute("UPDATE mp_accounts SET enabled=?, note=? WHERE id=?",
                            (1 if enabled else 0, note, int(account_id)))
        else:
            cur = c.execute("UPDATE mp_accounts SET enabled=? WHERE id=?",
                            (1 if enabled else 0, int(account_id)))
        c.commit()
        return cur.rowcount > 0


def get(account_id: int) -> MPAccount | None:
    with closing_conn() as c:
        r = c.execute("SELECT * FROM mp_accounts WHERE id=?",
                      (int(account_id),)).fetchone()
    return _row(r) if r else None


def by_bizuin(bizuin: str) -> MPAccount | None:
    """按 bizuin 找已存在的号 —— 登录时不指定 --account 也能自动对上库里的行。"""
    if not bizuin:
        return None
    with closing_conn() as c:
        r = c.execute("SELECT * FROM mp_accounts WHERE bizuin=?",
                      (str(bizuin),)).fetchone()
    return _row(r) if r else None


def delete(account_id: int) -> bool:
    with closing_conn() as c:
        cur = c.execute("DELETE FROM mp_accounts WHERE id=?", (int(account_id),))
        c.commit()
        return cur.rowcount > 0


def set_default(account_id: int) -> None:
    with closing_conn() as c:
        c.execute("UPDATE mp_accounts SET is_default=0")
        c.execute("UPDATE mp_accounts SET is_default=1 WHERE id=?", (int(account_id),))
        c.commit()


# ---------------------------------------------------------------- 标签 / 批量
def normalize_tags(text: str) -> str:
    """逗号/顿号/分号分隔，去空去重，单标签 ≤20 字，最多 12 个。"""
    raw = (text or "").replace("，", ",").replace("、", ",").replace(";", ",")
    out: list[str] = []
    for part in raw.split(","):
        tag = part.strip()[:20]
        if tag and tag not in out:
            out.append(tag)
    return ",".join(out[:12])


def apply_tag_change(current: str, add: str = "", remove: str = "") -> str:
    tags = [x for x in normalize_tags(current).split(",") if x]
    add_list = [x for x in normalize_tags(add).split(",") if x]
    remove_list = {x for x in normalize_tags(remove).split(",") if x}
    for tag in add_list:
        if tag not in tags:
            tags.append(tag)
    tags = [x for x in tags if x not in remove_list]
    return normalize_tags(",".join(tags))


def set_tags(account_id: int, tags: str) -> str | None:
    value = normalize_tags(tags)
    with closing_conn() as c:
        cur = c.execute("UPDATE mp_accounts SET tags=? WHERE id=?",
                        (value, int(account_id)))
        c.commit()
        return value if cur.rowcount > 0 else None


def bulk_update(ids: Iterable[int], *, enabled: bool | None = None,
                add_tags: str = "", remove_tags: str = "") -> int:
    """批量启停/加标签/去标签。只动登录态行，不碰 cookie。"""
    id_list = [int(x) for x in ids]
    if not id_list:
        return 0
    marks = ",".join("?" for _ in id_list)
    changed = 0
    with closing_conn() as c:
        rows = c.execute(f"SELECT id, tags FROM mp_accounts WHERE id IN ({marks})",
                         id_list).fetchall()
        for row in rows:
            new_tags = apply_tag_change(row["tags"] or "", add_tags, remove_tags)
            fields = ["tags=?"]
            args: list = [new_tags]
            if enabled is not None:
                fields.append("enabled=?")
                args.append(1 if enabled else 0)
            args.append(int(row["id"]))
            c.execute(f"UPDATE mp_accounts SET {', '.join(fields)} WHERE id=?", args)
            changed += 1
        c.commit()
    return changed


def default() -> MPAccount | None:
    for a in list_all():
        if getattr(a, "enabled", True):
            return a
    return None


# core.db.connect() 返回的是 sqlite3.Connection(项目里的 _Conn 已在 __exit__ 做 close),
# 这里统一包一层, 免得每个函数都写 with。
def closing_conn():
    from contextlib import closing
    return closing(connect())
