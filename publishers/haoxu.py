"""从「号续」本地库读取账号登录态（只读）。

## 为什么需要它

2026-10-27 实盘核对：
- 号续 10 个在用号的 `renew-logs` 里，`scan_login_ctx.account_switch_permit` **全部是 1**；
- 它的续期就是 `get_acct_list → switchacct?action=switch → home`，**只带 cookie + token
  + fingerprint，没有任何扫码**；
- 本项目账号 `permit=0`，原因不是 cookie 格式，而是**扫码微信只绑定了 1 个账号**
  （`biz_list=1 / wxa_list=0`），微信确认页不会出现「免扫码切换」。
  号续那批号每个都有 1 个公众号 + 2 个小程序，所以 permit=1。

因此最省事的解法是：**把号续里已经 permit=1 的 cookie 导进本项目**，
之后 `mp_renew.renew()` 每 20h 自动 switch，真正 cookie-only 续期。

## 安全边界

- 只读 `%APPDATA%/haoxu/haoxu.db`（`mode=ro`），不修改号续任何数据；
- 日志/CLI 只显示账号名、bizuin、permit，不显示 cookie/token；
- 号续本体闭源，这里只读它公开存在本地 SQLite 里的账号表，不逆向字节码。

## 用法

    python main.py mpimport-haoxu --list          # 看号续里有哪些号
    python main.py mpimport-haoxu --dry-run       # 看能匹配上哪些，不写库
    python main.py mpimport-haoxu                 # 导入匹配上的号
    python main.py mpimport-haoxu --account 4     # 只导入指定号
"""
from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path


@dataclass
class HaoxuAccount:
    id: str = ""
    name: str = ""
    wxid: str = ""
    cookie: dict[str, str] | None = None
    token: str = ""
    fingerprint: str = ""
    switch_on: bool = False
    status: int = 0
    login_ts: float = 0.0
    last_renew_ts: float = 0.0

    @property
    def bizuin(self) -> str:
        return str((self.cookie or {}).get("bizuin") or "")

    @property
    def label(self) -> str:
        return self.name or self.wxid or self.id


def db_path() -> Path:
    """号续本地库路径，可用 HAOXU_DB 覆盖（测试用）。"""
    p = os.getenv("HAOXU_DB", "").strip()
    if p:
        return Path(p)
    appdata = os.getenv("APPDATA") or ""
    return Path(appdata) / "haoxu" / "haoxu.db"


def parse_cookie(text: str) -> dict[str, str]:
    """把号续存的 `k=v; k=v` 解析成 dict。"""
    out: dict[str, str] = {}
    for part in (text or "").split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        if k.strip():
            out[k.strip()] = v.strip()
    return out


def available() -> bool:
    return db_path().is_file()


def list_accounts(include_disabled: bool = False) -> list[HaoxuAccount]:
    """读号续账号表。库不存在/被锁/表结构变了都返回空，不抛异常。"""
    p = db_path()
    if not p.is_file():
        return []
    try:
        c = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=3)
        c.row_factory = sqlite3.Row
        sql = ("SELECT id, name, wxid, cookie, token, fingerprint, switch_on, "
               "status, login_time, last_renew_time, is_deleted FROM accounts")
        if not include_disabled:
            sql += " WHERE COALESCE(is_deleted, 0) = 0"
        rows = c.execute(sql).fetchall()
        c.close()
    except Exception:  # noqa: BLE001 - 号续没装/正在写/表结构变了都不影响本项目
        return []
    out = []
    for r in rows:
        out.append(HaoxuAccount(
            id=str(r["id"] or ""),
            name=str(r["name"] or ""),
            wxid=str(r["wxid"] or ""),
            cookie=parse_cookie(str(r["cookie"] or "")),
            token=str(r["token"] or ""),
            fingerprint=str(r["fingerprint"] or ""),
            switch_on=bool(r["switch_on"]),
            status=int(r["status"] or 0),
            login_ts=float(r["login_time"] or 0),
            last_renew_ts=float(r["last_renew_time"] or 0),
        ))
    return out


def find_for(acct, items: list[HaoxuAccount] | None = None) -> HaoxuAccount | None:
    """按 bizuin 优先、昵称兜底，找本项目账号对应的号续账号。"""
    items = items if items is not None else list_accounts()
    biz = str(getattr(acct, "bizuin", "") or "")
    if biz:
        for x in items:
            if x.bizuin and x.bizuin == biz:
                return x
    names = {str(getattr(acct, "name", "") or "").strip(),
             str(getattr(acct, "nickname", "") or "").strip()}
    names.discard("")
    for x in items:
        if x.name and x.name.strip() in names:
            return x
    return None
