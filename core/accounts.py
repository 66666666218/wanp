"""多账号管理

一个公众号 = 一行。凭证存本项目自己的 sqlite(`data/gzhzdfw.db`，已在 .gitignore 里)。

★ id=0 是**虚拟账号**，代表 `.env` 里的 `WX_APPID/WX_APPSECRET`：
  这样原来只配一个号的人零迁移照旧能用，不必把 secret 从 .env 搬进数据库。
  真正的多账号（id>=1）才落库。

为什么账号必须是一等公民而不是"改改 .env 重启"：
  1. `access_token` 是账号级的，混用会互相踢掉；
  2. 永久素材 `media_id` 也是账号级的，A 号传的封面拿到 B 号用 → 40007；
  3. 草稿箱 100 条上限是**每个号各自**算的；
  4. 去重要跨账号做 —— 同一个资源在两个号发一样的内容，等于自己抄自己。
"""
from __future__ import annotations

import time
from contextlib import closing
from dataclasses import dataclass

from config.settings import settings
from core.db import connect

ENV_ID = 0


@dataclass
class Account:
    id: int
    name: str
    appid: str = ""
    appsecret: str = ""
    author: str = ""
    enabled: bool = True
    is_default: bool = False
    note: str = ""
    source: str = "db"          # env / db

    @property
    def configured(self) -> bool:
        return bool(self.appid and self.appsecret)

    @property
    def label(self) -> str:
        return f"{self.name}" + ("" if self.configured else "（未配凭证）")


def _env_account() -> Account | None:
    if not (settings.wx_appid and settings.wx_appsecret):
        return None
    return Account(
        id=ENV_ID, name=".env 默认账号",
        appid=settings.wx_appid, appsecret=settings.wx_appsecret,
        author=settings.wx_author, enabled=True, is_default=False,
        note="来自 .env 的 WX_APPID / WX_APPSECRET", source="env",
    )


def _row(r) -> Account:
    return Account(
        id=int(r["id"]), name=r["name"] or f"账号{r['id']}",
        appid=r["appid"] or "", appsecret=r["appsecret"] or "",
        author=r["author"] or "", enabled=bool(r["enabled"]),
        is_default=bool(r["is_default"]), note=r["note"] or "", source="db",
    )


def list_accounts() -> list[Account]:
    out: list[Account] = []
    env = _env_account()
    if env:
        out.append(env)
    with closing(connect()) as c:
        rows = list(c.execute("SELECT * FROM accounts ORDER BY id"))
    out.extend(_row(r) for r in rows)
    return out


def get(account_id: int) -> Account | None:
    account_id = int(account_id)
    if account_id == ENV_ID:
        return _env_account()
    with closing(connect()) as c:
        r = c.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
    return _row(r) if r else None


def default_account() -> Account | None:
    """默认账号，优先级：库里标的 is_default → `.env` 的 DEFAULT_ACCOUNT_ID → .env 账号 → 第一个可用的。"""
    accts = list_accounts()
    for a in accts:
        if a.id != ENV_ID and a.is_default and a.enabled:
            return a
    # 网站里没标默认时，DEFAULT_ACCOUNT_ID 说了算（适合只用 cron 的场景）
    want = int(getattr(settings, "default_account_id", 0) or 0)
    if want:
        for a in accts:
            if a.id == want and a.enabled:
                return a
    for a in accts:
        if a.id == ENV_ID:
            return a
    for a in accts:
        if a.enabled and a.configured:
            return a
    return accts[0] if accts else None


def resolve(account_id: int | None) -> Account | None:
    """None / 不存在的 id 都退回默认账号, 调用方不必到处判空。"""
    if account_id is None:
        return default_account()
    a = get(account_id)
    return a or default_account()


def placeholder() -> Account:
    """一个没有凭证的占位账号。

    给"还没配凭证也要能跑"的路径用(dry-run 预演、素材缓存探数、UI 展示)。
    真要调接口的地方必须用 resolve() 并自己判空 —— 占位账号发不出任何请求。
    """
    return Account(id=ENV_ID, name="未配置账号", source="env")


def add(name: str, appid: str = "", appsecret: str = "", author: str = "",
        note: str = "", enabled: bool = True) -> int:
    with closing(connect()) as c:
        cur = c.execute(
            "INSERT INTO accounts (name, appid, appsecret, author, enabled, is_default, note, created_at)"
            " VALUES (?,?,?,?,?,0,?,?)",
            (name.strip() or "未命名账号", appid.strip(), appsecret.strip(),
             author.strip(), 1 if enabled else 0, note.strip(), time.time()))
        c.commit()
        return int(cur.lastrowid)


def update(account_id: int, **kw) -> bool:
    """只更新传进来的字段。appsecret 传空串表示**不动**(避免编辑时被清空)。"""
    if int(account_id) == ENV_ID:
        return False                       # .env 账号请直接改 .env
    fields: dict[str, object] = {}
    for k in ("name", "appid", "appsecret", "author", "note"):
        if k in kw and kw[k] is not None:
            v = str(kw[k]).strip()
            if k == "appsecret" and not v:
                continue
            fields[k] = v
    if "enabled" in kw and kw["enabled"] is not None:
        fields["enabled"] = 1 if kw["enabled"] else 0
    if not fields:
        return False
    sets = ", ".join(f"{k}=?" for k in fields)
    with closing(connect()) as c:
        n = c.execute(f"UPDATE accounts SET {sets} WHERE id=?",
                      (*fields.values(), int(account_id))).rowcount
        c.commit()
    return bool(n)


def delete(account_id: int) -> bool:
    if int(account_id) == ENV_ID:
        return False
    with closing(connect()) as c:
        n = c.execute("DELETE FROM accounts WHERE id=?", (int(account_id),)).rowcount
        c.commit()
    return bool(n)


def set_default(account_id: int) -> bool:
    with closing(connect()) as c:
        c.execute("UPDATE accounts SET is_default=0")
        n = 0
        if int(account_id) != ENV_ID:
            n = c.execute("UPDATE accounts SET is_default=1 WHERE id=?",
                          (int(account_id),)).rowcount
        c.commit()
    return bool(n) or int(account_id) == ENV_ID


def public(a: Account) -> dict:
    """给前端的视图: **绝不回显 secret**, 只回是否配置 + 后 4 位。"""
    return {
        "id": a.id, "name": a.name,
        "appid": (a.appid[:-8] + "****" if len(a.appid) > 10 else a.appid),
        "appid_tail": a.appid[-4:] if a.appid else "",
        "secret_set": bool(a.appsecret),
        "author": a.author,
        "enabled": a.enabled, "is_default": a.is_default,
        "note": a.note, "source": a.source, "configured": a.configured,
    }
