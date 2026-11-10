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
    python main.py mpimport-haoxu --haoxu 好云时光 --dry-run  # 单号试跑
    python main.py mpimport-haoxu --sync          # 号续续期，只同步最新凭证

默认会一起导入号续绑定的出口代理和 UA/屏幕身份（`--no-proxy` 可关），
避免"登录走代理、发稿走本机 IP"被判异常设备。
"""
from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote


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
    #: 号续绑定的固定出口代理（socks5h://user:pass@host:port）；空=本机
    proxy_url: str = ""
    proxy_label: str = ""
    exit_ip: str = ""
    #: 号续指纹档案里解析出的浏览器身份（用于发稿请求，不影响 switch 指纹）
    ua: str = ""
    viewport: dict | None = None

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


def owned_by_us(acct) -> bool:
    """该号是否已由本项目接管续期（renew_owner=self，或老数据未标注）。"""
    return getattr(acct, "renew_owner", "self") != "haoxu"


def sync_targets(accts):
    """手动 `--sync` 的目标：只同步仍由号续负责续期的号。

    2026-11-10 实测事故：`mpimport-haoxu --sync` 原先遍历全部启用号，
    把已切换到本项目续期（renew_owner=self）的 16 号用号续的旧 cookie
    覆盖，还顺手把 renew_owner 改回 haoxu —— 刚做成功的 switch 被抹掉。
    号续的副本天然比本地 switch 出来的 slave 会话旧，覆盖只会帮倒忙。
    """
    return [a for a in accts if not owned_by_us(a)]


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


def parse_proxy(raw: str) -> dict[str, str]:
    """把号续 `ip_proxy` 的 JSON 转成本项目代理池的 URL。

    号续每个号固定一个代理（每个号不轮换）；导入时必须一起带上，
    否则登录 IP 与发稿/续期 IP 不一致，容易被判异常设备。
    """
    try:
        d = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    if not isinstance(d, dict):
        return {}
    host = str(d.get("host") or "").strip()
    port = str(d.get("port") or "").strip()
    if not host or not port:
        return {}
    kind = str(d.get("type") or "socks5").strip().lower()
    # ★ 必须用 socks5h：号续的代理在远端解析 DNS，socks5:// 走本地解析会
    #   在 HTTPS 握手时直接 SSL EOF（2026-10-30 实测：socks5 全失败，socks5h 正常）。
    scheme = "socks5h" if kind.startswith("socks") else (kind or "socks5h")
    label = str(d.get("label") or "").strip()
    user = str(d.get("username") or "").strip()
    pwd = str(d.get("password") or "").strip()
    auth = f"{quote(user, safe='')}:{quote(pwd, safe='')}@" if user else ""
    return {
        "url": f"{scheme}://{auth}{host}:{port}",
        "label": label or host,
        "exit_ip": str(d.get("exitIp") or d.get("exit_ip") or "").strip(),
    }


def parse_profile(raw: str) -> tuple[str, dict | None]:
    """从号续 fingerprint_profile 提取 UA 与屏幕尺寸。"""
    try:
        d = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return "", None
    if not isinstance(d, dict):
        return "", None
    resolved = d.get("resolved") or {}
    ua = str(resolved.get("userAgent") or "").strip()
    screen = resolved.get("screen") or {}
    try:
        vw, vh = int(screen.get("width") or 0), int(screen.get("height") or 0)
    except (TypeError, ValueError):
        vw = vh = 0
    viewport = {"width": vw, "height": vh} if vw and vh else None
    return ua, viewport


def available() -> bool:
    return db_path().is_file()


def list_accounts(include_disabled: bool = False) -> list[HaoxuAccount]:
    """读号续账号表。库不存在/被锁/表结构变了都返回空，不抛异常。

    `is_deleted=1` 的号（号续里已删除）**永不返回**；`include_disabled`
    只决定是否带上号续里停用的号（status=0）。
    """
    p = db_path()
    if not p.is_file():
        return []
    try:
        c = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=3)
        c.row_factory = sqlite3.Row
        sql = ("SELECT id, name, wxid, cookie, token, fingerprint, switch_on, "
               "status, login_time, last_renew_time, ip_proxy, fingerprint_profile, "
               "is_deleted FROM accounts WHERE COALESCE(is_deleted, 0) = 0")
        if not include_disabled:
            sql += " AND COALESCE(status, 0) = 1"
        rows = c.execute(sql).fetchall()
        c.close()
    except Exception:  # noqa: BLE001 - 号续没装/正在写/表结构变了都不影响本项目
        return []
    out = []
    for r in rows:
        proxy = parse_proxy(str(r["ip_proxy"] or ""))
        ua, viewport = parse_profile(str(r["fingerprint_profile"] or ""))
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
            proxy_url=proxy.get("url", ""),
            proxy_label=proxy.get("label", ""),
            exit_ip=proxy.get("exit_ip", ""),
            ua=ua,
            viewport=viewport,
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
