# -*- coding: utf-8 -*-
"""★ 三条盘通道现在到底能干什么 —— 一次问清,别再靠"上次好像行"猜。

回答的是这一串问题,而不是"cookie 有效吗":
  1. 这张 cookie 现在能不能**列目录**(最低要求:登录态在)
  2. 盘里**还剩多少空间**(夸克/百度配额;余量为 0 时转存必失败)
  3. 我方**已有的分享链**还活着几条(存量资产,不转存也能发)

```bash
python tools/pan_channel_audit.py            # 账号 + 配额
python tools/pan_channel_audit.py --links    # 另外探活我方已建分享链(每盘最多 200 条)
python tools/pan_channel_audit.py --links --kind quark
```

★ **只读**:不转存、不建链、不删任何东西。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vendor._compat import _default_logging  # noqa: E402

_default_logging()


def _human(n: float | int | None) -> str:
    if not n:
        return "?"
    v = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if v < 1024:
            return f"{v:.1f}{unit}"
        v /= 1024
    return f"{v:.1f}PB"


def quark_quota(q) -> dict:
    """夸克配额(`/1/clouddrive/member`)。字段名做过兼容:total/use 两种形态。"""
    try:
        data = q._request("GET", "/1/clouddrive/member")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:100]}"}
    d = data.get("data") or {}
    total = int(d.get("total_capacity") or d.get("capacity") or 0)
    used = int(d.get("use_capacity") or 0)
    return {"ok": bool(total), "total": total, "used": used,
            "left": max(0, total - used), "member": d.get("member_type", "")}


def audit_accounts(kinds: list[str]) -> None:
    from app.db.database import get_session_factory
    from app.db.models import PanAccount
    from app.services import pan_accounts

    db = get_session_factory()()
    try:
        rows = db.query(PanAccount).filter(PanAccount.enabled == 1).all()
        for row in rows:
            if kinds and row.kind not in kinds:
                continue
            print(f"\n=== #{row.id} {row.kind} enabled={row.enabled} "
                  f"blocked={row.blocked} 成{row.done_count}/败{row.fail_count} ===")
            print(f"  blocked_reason: {row.blocked_reason or '(空)'}")
            info = pan_accounts.probe(db, row)
            print(f"  probe: {info}")
            ck = pan_accounts.read_cookie(row)
            if row.kind == "quark":
                from vendor.quark_transfer import QuarkTransfer
                try:
                    q = QuarkTransfer(ck)
                    recent = q.list_recent("0", size=3)
                    print(f"  列目录 OK,最近 {len(recent)} 项: "
                          f"{[r.get('file_name') for r in recent]}")
                except Exception as exc:  # noqa: BLE001
                    print(f"  列目录 失败: {type(exc).__name__}: {str(exc)[:140]}")
                    continue
                qa = quark_quota(q)
                if qa.get("ok"):
                    print(f"  配额: 总 {_human(qa['total'])} 用 {_human(qa['used'])} "
                          f"剩 {_human(qa['left'])} 会员={qa.get('member')}")
                else:
                    print(f"  配额: 查不到 {qa.get('error')}")
    finally:
        db.close()


def audit_links(kind: str, limit: int) -> None:
    """探活**我方已建**分享链(pan_shares)—— 这些不转存也能直接发。"""
    from app.db.database import get_session_factory
    from app.db.models import PanAccount, PanShare
    from app.services import pan_accounts

    db = get_session_factory()()
    try:
        rows = (db.query(PanShare).filter(PanShare.kind == kind)
                .order_by(PanShare.id.desc()).limit(limit).all())
        print(f"\n=== 探活 {kind} 自有分享链 {len(rows)} 条 ===")
        if not rows:
            return
        acct = (db.query(PanAccount)
                .filter(PanAccount.kind == kind, PanAccount.enabled == 1).first())
        if acct is None:
            print("  没有可用账号,跳过(探活要 cookie)")
            return
        ck = pan_accounts.read_cookie(acct)
        alive = dead = unknown = 0
        dead_samples: list[str] = []
        if kind == "quark":
            from vendor.quark_transfer import QuarkTransfer
            q = QuarkTransfer(ck)
            for i, sh in enumerate(rows, 1):
                meta = q.share_meta(sh.share_url)
                if meta["ok"]:
                    alive += 1
                elif any(k in meta["error"] for k in ("失效", "取消", "不存在", "封禁")):
                    dead += 1
                    if len(dead_samples) < 5:
                        dead_samples.append(f"{sh.share_url} → {meta['error'][:50]}")
                else:
                    unknown += 1
                if i % 25 == 0:
                    print(f"  … {i}/{len(rows)} 活{alive} 死{dead} 未知{unknown}")
        else:
            from vendor.baidupan_transfer import BaiduPanClient
            c = BaiduPanClient(ck)
            for i, sh in enumerate(rows, 1):
                try:
                    r = c.share_meta(sh.share_url) if hasattr(c, "share_meta") else None
                except Exception as exc:  # noqa: BLE001
                    r = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                if r is None:
                    print("  百度客户端无 share_meta,跳过")
                    return
                if r.get("ok"):
                    alive += 1
                else:
                    e = str(r.get("error") or "")
                    if any(k in e for k in ("不存在", "失效", "取消", "删除")):
                        dead += 1
                        if len(dead_samples) < 5:
                            dead_samples.append(f"{sh.share_url} → {e[:50]}")
                    else:
                        unknown += 1
        print(f"  结果: 活 {alive} / 死 {dead} / 问不到 {unknown}")
        for s in dead_samples:
            print(f"    死链样例: {s}")
    finally:
        db.close()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--kind", default="", choices=["", "quark", "baidu", "xunlei"])
    ap.add_argument("--links", action="store_true", help="同时探活自有分享链")
    ap.add_argument("--limit", type=int, default=200)
    a = ap.parse_args()
    kinds = [a.kind] if a.kind else []
    audit_accounts(kinds)
    if a.links:
        for k in ([a.kind] if a.kind else ["quark", "baidu"]):
            audit_links(k, a.limit)


if __name__ == "__main__":
    main()
