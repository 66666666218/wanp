"""告警中心：从现有状态派生"需要人处理"的告警，幂等同步。

原则：
- 不新增调度器：打开告警页或调 `/api/alerts` 时同步一次，成本是几次本地查询；
- 每个问题有稳定 dedupe_key，条件还在就更新，条件消失自动 resolved；
- 已确认(acked)的告警不会被下一次同步重新打开；同一问题之后再次出现会新建一条；
- 静默(muted_until)只影响展示与计数，不影响去重。
"""
from __future__ import annotations

import time
from collections.abc import Iterable
from typing import Any

from core import db, licensing, proxy_pool
from publishers import mp_renew, mp_store
from publishers.mp_session import MPAccount


def _field(row: Any, name: str, default: Any = "") -> Any:
    if row is None:
        return default
    try:
        value = row[name]
    except (KeyError, TypeError, IndexError):
        value = getattr(row, name, default)
    return default if value is None else value


def _issue(level: str, kind: str, key: str, title: str, detail: str = "",
           account_id: int = 0, proxy_id: int = 0) -> dict[str, Any]:
    return {
        "dedupe_key": key,
        "level": level,
        "kind": kind,
        "title": title,
        "detail": detail,
        "account_id": int(account_id or 0),
        "proxy_id": int(proxy_id or 0),
    }


def collect_issues(accounts: Iterable[MPAccount] | None = None,
                   proxies: Iterable[Any] | None = None,
                   latest: dict[int, dict] | None = None) -> list[dict[str, Any]]:
    """把账号/续期/代理/授权状态映射成告警列表（不写库，便于测试）。"""
    accts = list(accounts if accounts is not None else mp_store.list_all())
    accts = [a for a in accts if a.enabled]
    proxy_rows = list(proxies if proxies is not None else db.list_proxies())
    if latest is None:
        try:
            raw = mp_renew.renew_stats(days=7)
            latest = {int(k): v for k, v in (raw.get("accounts") or {}).items()}
        except Exception:  # noqa: BLE001 - 告警不能因续期统计失败而整体挂掉
            latest = {}

    issues: list[dict[str, Any]] = []

    for a in accts:
        if not a.fingerprint:
            issues.append(_issue(
                "err", "identity", f"acct:{a.id}:no_fingerprint",
                f"{a.label} 缺少登录指纹",
                "不能自动 switch；请重新扫码登录或导入 Cookie 后重登。",
                account_id=a.id,
            ))
        if not a.proxy:
            issues.append(_issue(
                "warn", "proxy", f"acct:{a.id}:no_proxy",
                f"{a.label} 使用本机 IP",
                "多号共用本机出口容易被关联；建议给它分配独立代理。",
                account_id=a.id,
            ))

        last = (latest.get(int(a.id)) or {}).get("last")
        reason = str(_field(last, "reason", ""))
        if reason in ("dead", "suspended"):
            issues.append(_issue(
                "err", "renewal", f"acct:{a.id}:renew:{reason}",
                f"{a.label} 登录态已失效（{reason}）",
                "需要重新扫码登录；停用号会从调度与续期中跳过。",
                account_id=a.id,
            ))
        elif reason in ("switch_failed", "home_sync_failed", "network"):
            issues.append(_issue(
                "warn", "renewal", f"acct:{a.id}:renew:{reason}",
                f"{a.label} 续期失败（{reason}）",
                "查看续期报告；网络类失败会在 15m/1h/4h 退避重试。",
                account_id=a.id,
            ))
        elif reason == "not_permitted":
            issues.append(_issue(
                "warn", "renewal", f"acct:{a.id}:renew:not_permitted",
                f"{a.label} permit=0，不能自动切换",
                "需要同微信下再有一个号并勾选「免扫码切换」，或到期前扫码兜底。",
                account_id=a.id,
            ))

        days_left = _field(last, "days_left", None)
        if days_left is not None:
            try:
                left = float(days_left)
            except (TypeError, ValueError):
                left = 999
            if left <= 1.5:
                issues.append(_issue(
                    "warn", "renewal", f"acct:{a.id}:expiring",
                    f"{a.label} 会话即将到期（剩 {left:.1f} 天）",
                    "确认自动续期在跑；permit=0 的号准备扫码。",
                    account_id=a.id,
                ))

    for r in proxy_rows:
        pid = int(_field(r, "id", 0))
        label = str(_field(r, "label", "") or f"代理 {pid}")
        status = str(_field(r, "status", "unknown"))
        if status == "failed":
            issues.append(_issue(
                "err", "proxy", f"proxy:{pid}:failed",
                f"代理失败：{label}",
                "该代理不会被分配；请检查账号密码/端口或更换。",
                proxy_id=pid,
            ))
        elif status == "slow":
            issues.append(_issue(
                "warn", "proxy", f"proxy:{pid}:slow",
                f"代理偏慢：{label}",
                f"最近延迟 {int(_field(r, 'latency_ms', 0))}ms（>500ms 记为 slow）。",
                proxy_id=pid,
            ))
        expires = str(_field(r, "expires_on", "") or "")
        if expires:
            left = proxy_pool.days_left(expires)
            if left is not None and left < 0:
                issues.append(_issue(
                    "err", "proxy", f"proxy:{pid}:expired",
                    f"代理已过期：{label}",
                    f"到期日 {expires}；已过期代理不会被分配。",
                    proxy_id=pid,
                ))
            elif left is not None and left <= 3:
                issues.append(_issue(
                    "warn", "proxy", f"proxy:{pid}:expiring",
                    f"代理 {left} 天后到期：{label}",
                    f"到期日 {expires}；请提前续费或换池。",
                    proxy_id=pid,
                ))

    if accts and not proxy_rows:
        issues.append(_issue(
            "warn", "proxy", "pool:empty",
            "代理池为空",
            "所有号都在用本机 IP；先到代理池页批量导入。",
        ))

    lic = licensing.status()
    if lic.activated and not lic.valid:
        issues.append(_issue(
            "warn", "license", "license:invalid",
            "授权无效或已过期",
            lic.error or "请在「团队与授权」页重新激活。",
        ))

    return issues


def sync(issues: list[dict[str, Any]] | None = None) -> dict[str, int]:
    items = collect_issues() if issues is None else list(issues)
    now = time.time()
    created = updated = resolved = suppressed = 0
    with db.session() as c:
        rows = c.execute(
            "SELECT * FROM alerts WHERE status IN ('open','acked')"
        ).fetchall()
        existing = {str(r["dedupe_key"]): r for r in rows}
        # 手动“解决”后条件仍在：用 last_seen>0 表示“用户已关闭但问题没消失”，
        # 不重复打开；等条件消失（last_seen 置 0）后再次出现才新建。
        resolved_rows = c.execute(
            "SELECT * FROM alerts WHERE status='resolved' ORDER BY id DESC"
        ).fetchall()
        resolved_map: dict[str, Any] = {}
        for r in resolved_rows:
            resolved_map.setdefault(str(r["dedupe_key"]), r)

        seen: set[str] = set()
        for it in items:
            key = str(it["dedupe_key"])
            seen.add(key)
            row = existing.get(key)
            if row is None:
                old = resolved_map.get(key)
                if old is not None and float(old["last_seen"] or 0) > 0:
                    c.execute(
                        """UPDATE alerts SET level=?, kind=?, title=?, detail=?,
                           account_id=?, proxy_id=?, last_seen=?, updated_at=?
                           WHERE id=?""",
                        (it["level"], it["kind"], it["title"], it["detail"],
                         it["account_id"], it["proxy_id"], now, now,
                         int(old["id"])),
                    )
                    suppressed += 1
                    continue
                c.execute(
                    """INSERT INTO alerts
                       (dedupe_key, level, kind, title, detail, account_id,
                        proxy_id, status, muted_until, last_seen, created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,'open',0,?,?,?)""",
                    (key, it["level"], it["kind"], it["title"], it["detail"],
                     it["account_id"], it["proxy_id"], now, now, now),
                )
                created += 1
            else:
                c.execute(
                    """UPDATE alerts SET level=?, kind=?, title=?, detail=?,
                       account_id=?, proxy_id=?, last_seen=?, updated_at=? WHERE id=?""",
                    (it["level"], it["kind"], it["title"], it["detail"],
                     it["account_id"], it["proxy_id"], now, now, int(row["id"])),
                )
                updated += 1
        for key, row in existing.items():
            if key not in seen:
                c.execute(
                    "UPDATE alerts SET status='resolved', last_seen=0, updated_at=? "
                    "WHERE id=?",
                    (now, int(row["id"])),
                )
                resolved += 1
        # 已解决且本轮没看到 → 记录“条件已消失”，下次出现可新建
        for key, row in resolved_map.items():
            if key not in seen and float(row["last_seen"] or 0) != 0:
                c.execute("UPDATE alerts SET last_seen=0 WHERE id=?", (int(row["id"]),))
    prune()
    return {"created": created, "updated": updated, "resolved": resolved,
            "suppressed": suppressed, "active": len(items)}


def prune(days: int = 90) -> int:
    """清理很久以前已解决的告警，避免表无限长。"""
    cut = time.time() - max(1, int(days)) * 86400
    with db.session() as c:
        cur = c.execute(
            "DELETE FROM alerts WHERE status='resolved' AND updated_at < ?", (cut,)
        )
        return int(cur.rowcount or 0)


def _where(status: str) -> tuple[str, list[Any]]:
    if status == "all":
        return "1=1", []
    if status in ("open", "acked", "resolved"):
        return "status=?", [status]
    return "status IN ('open','acked')", []


def list_alerts(status: str = "active", level: str = "", limit: int = 200,
                include_muted: bool = False) -> dict[str, Any]:
    limit = max(1, min(int(limit), 1000))
    where, args = _where(status)
    if level:
        where += " AND level=?"
        args.append(level)
    if status in ("active", "open", "acked") and not include_muted:
        where += " AND (muted_until=0 OR muted_until<=?)"
        args.append(time.time())
    sql = f"""SELECT * FROM alerts WHERE {where}
              ORDER BY CASE level WHEN 'err' THEN 0 WHEN 'warn' THEN 1 ELSE 2 END,
                       updated_at DESC, id DESC LIMIT ?"""
    args.append(limit)
    with db.session() as c:
        rows = c.execute(sql, args).fetchall()
    items = [dict(r) for r in rows]
    return {"items": items, "count": len(items), "summary": summary()}


def summary() -> dict[str, int]:
    now = time.time()
    with db.session() as c:
        rows = c.execute(
            """SELECT level, COUNT(*) AS n FROM alerts
               WHERE status IN ('open','acked')
                 AND (muted_until=0 OR muted_until<=?)
               GROUP BY level""",
            (now,),
        ).fetchall()
        open_rows = c.execute(
            "SELECT COUNT(*) FROM alerts WHERE status='open'"
        ).fetchone()[0]
        acked_rows = c.execute(
            "SELECT COUNT(*) FROM alerts WHERE status='acked'"
        ).fetchone()[0]
    out = {"err": 0, "warn": 0, "info": 0, "open": int(open_rows or 0),
           "acked": int(acked_rows or 0)}
    for row in rows:
        out[str(row["level"])] = int(row["n"])
    out["active"] = out["err"] + out["warn"] + out["info"]
    return out


def get(alert_id: int) -> dict[str, Any] | None:
    with db.session() as c:
        row = c.execute("SELECT * FROM alerts WHERE id=?", (int(alert_id),)).fetchone()
    return dict(row) if row else None


def ack(alert_id: int, actor: str = "local") -> bool:
    with db.session() as c:
        cur = c.execute(
            "UPDATE alerts SET status='acked', acked_by=?, acked_at=?, "
            "last_seen=?, updated_at=? WHERE id=? AND status IN ('open','acked')",
            (actor, time.time(), time.time(), time.time(), int(alert_id)),
        )
        return cur.rowcount > 0


def resolve(alert_id: int, actor: str = "local") -> bool:
    with db.session() as c:
        cur = c.execute(
            "UPDATE alerts SET status='resolved', acked_by=?, acked_at=?, "
            "last_seen=?, updated_at=? WHERE id=? AND status!='resolved'",
            (actor, time.time(), time.time(), time.time(), int(alert_id)),
        )
        return cur.rowcount > 0


def mute(alert_id: int, hours: float = 12) -> bool:
    hours = max(0.1, min(float(hours), 24 * 30))
    with db.session() as c:
        cur = c.execute(
            "UPDATE alerts SET muted_until=?, updated_at=? WHERE id=?",
            (time.time() + hours * 3600, time.time(), int(alert_id)),
        )
        return cur.rowcount > 0
