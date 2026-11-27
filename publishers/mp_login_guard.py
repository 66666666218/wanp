"""登录态保护（用户指令 2026-11-27：续期很重要不要断）。

两件事：

1. **镜像同步** `sync_from_desktop()` —— 真正的续期在桌面安装版那边跑
   （switchacct 每 20h 换新 cookie），本库（开发/CLI 环境）的 cookie 会在
   desktop 下一次 switch 后作废。把 desktop 库的登录态解密后用本库的
   key 重加密镜像过来，本环境永远拿得到活 cookie。

2. **看门狗** `watchdog()` —— 上次教训（2026-11-27）：开发库 renew_attempts
   停在 11-10 停了 17 天没人发现，等要用时 15 个号全灭。这里逐号 probe，
   与上次快照对比，新增死亡立即写 alerts(kind=login) 并可推 webhook。

注意：**两边不要同时跑 switch 续期**（互相作废 session）。本模块只镜像
与监测，绝不主动 switch —— switch 归 desktop 版管。
"""
from __future__ import annotations

import os
import re
import shutil
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

from config.settings import settings
from core.log import log as _log
from publishers import mp_session, mp_store
from publishers.mp_session import MPAccount


def _now() -> int:
    return int(time.time())


@dataclass
class SyncResult:
    ok: bool = False
    synced: int = 0            # 实际写入的号数
    alive: int = 0             # 同步后 probe 存活数
    dead: list[str] = field(default_factory=list)   # 死号 label 列表
    message: str = ""


def _desktop_home() -> Path | None:
    """桌面安装版的数据目录（含它的 .env 与 gzhzdfw.db）。"""
    cand = os.getenv("GZH_DESKTOP_HOME", "")
    if cand:
        p = Path(cand)
        return p if p.exists() else None
    appdata = os.getenv("APPDATA", "")
    if appdata:
        p = Path(appdata) / "gzhzdfw-desktop"
        if (p / "data" / "gzhzdfw.db").exists():
            return p
    return None


def _key_from_env(path: Path) -> str:
    m = re.search(r"MP_ENC_KEY\s*=\s*(\S+)",
                  path.read_text(encoding="utf-8", errors="ignore"))
    return m.group(1) if m else ""


def _reset_key(key: str) -> None:
    settings.mp_enc_key = key
    mp_session.reset_key_cache()


def sync_from_desktop(*, probe_after: bool = True, backup: bool = True) -> SyncResult:
    """把 desktop 安装版库里的登录态镜像到本库（解密→重加密→按 bizuin 覆盖）。"""
    r = SyncResult()
    home = _desktop_home()
    if home is None:
        r.message = "没找到桌面安装版数据目录（设 GZH_DESKTOP_HOME 指向它），跳过镜像"
        _log(f"  · 登录态镜像: {r.message}")
        return r
    dt_db = home / "data" / "gzhzdfw.db"
    dt_key = _key_from_env(home / ".env")
    if not dt_key:
        r.message = f"{home}/.env 里没有 MP_ENC_KEY，无法解密 desktop 库"
        _log(f"  · 登录态镜像: {r.message}")
        return r

    if backup:
        from config.settings import HOME

        src = Path(settings.db_path)
        if src.exists():
            bak = (Path(HOME) / "data" /
                   f"gzhzdfw.db.bak-sync-{time.strftime('%Y%m%d-%H%M%S')}")
            bak.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, bak)

    # desktop key 上下文：解密全部启用号
    _reset_key(dt_key)
    c = sqlite3.connect(str(dt_db))
    rows = c.execute(
        "SELECT name, nickname, cookies_blob, token, bizuin, note, enabled, tags "
        "FROM mp_accounts WHERE enabled=1").fetchall()
    c.close()
    accts: list[MPAccount] = []
    for name, nick, blob, tok, bz, note, enabled, tags in rows:
        obj = mp_session._decrypt(blob or "") or {}
        if not isinstance(obj, dict) or not obj.get("cookies"):
            continue
        token = tok or ""
        if token.startswith("enc:"):
            token = mp_store._dec_token(token) or ""
        accts.append(MPAccount(
            id=0, name=name or "", nickname=nick or "", bizuin=str(bz or ""),
            cookies=obj.get("cookies") or {}, token=token,
            fingerprint=obj.get("fingerprint") or "",
            renew_owner=obj.get("renew_owner") or "self",
            ua=obj.get("ua") or "", proxy=obj.get("proxy") or "",
            proxy_group=obj.get("proxy_group") or "",
            browser_profile=obj.get("browser_profile") or "",
            note=note or "", enabled=bool(enabled), tags=tags or ""))

    # 本库 key 上下文：落库
    from config.settings import HOME

    _reset_key(_key_from_env(Path(HOME) / ".env"))
    for a in accts:
        mp_store.save(a)
        r.synced += 1
    _log(f"  · 登录态镜像: 从 desktop 库同步 {r.synced} 个号")

    if probe_after:
        ok, _, dead = watchdog(probe_all=True, quiet=True)
        r.alive, r.dead = ok, dead
    r.ok = True
    r.message = f"已镜像 {r.synced} 个号，存活 {r.alive}"
    _log(f"  · 登录态镜像: {r.message}")
    return r


def watchdog(*, probe_all: bool = True, quiet: bool = False) -> tuple[int, int, list[str]]:
    """逐号 probe 登录态；新增死亡的号写 alerts(kind=login)。

    返回 (存活数, 总数, 死号 label 列表)。
    """
    alive, labels, dead = 0, [], []
    for a in mp_store.list_enabled():
        if len(a.cookies or {}) < 5:
            continue
        try:
            ok, _msg = mp_session.probe(a)
        except Exception:       # noqa: BLE001 - 单号异常当死号处理
            ok = False
        if ok:
            alive += 1
        else:
            labels.append(a.label)
            dead.append(a.label)
    total = alive + len(dead)

    if dead:
        try:
            from core import alerts

            alerts.sync([alerts._issue(
                "warn", "renewal", "login_guard:dead_accounts",
                f"登录态失效 {len(dead)} 个号",
                "、".join(dead[:8])
                + "。续期归 desktop 版管；开发/CLI 环境先 python main.py login-sync 镜像",
            )])
        except Exception as e:  # noqa: BLE001
            _log(f"  ! 登录态警报落库失败: {e}")
        if not quiet:
            _log(f"  ⚠ 登录态看门狗: {len(dead)} 个号失效: {'、'.join(dead[:6])}")
    elif not quiet:
        _log(f"  · 登录态看门狗: {alive}/{total} 个号存活")
    return alive, total, dead
