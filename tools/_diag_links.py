# -*- coding: utf-8 -*-
"""只读诊断:当前素材缺链 / 盘里有多少可复用资源(2026-11-30)。

回答四个问题:
1. 素材池里,待发的有多少条**正文不带 http 链接**(发出去读者拿不到东西)。
2. pan_files 索引里还有多少条盘内文件(按盘号),够不够重建。
3. pan_links 现有链的存活分布(仅统计,不探活、不写库)。
4. 各盘号现在能不能建链(can_build_link)。

红线:纯读,不 commit,不调任何平台接口。
"""
from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import func, select                      # noqa: E402

from app.db.database import get_session_factory          # noqa: E402
from app.db.models import Material, PanAccount, PanFile, PanLink  # noqa: E402
from app.services.pan_supply import can_build_link       # noqa: E402

URL_HINT = ("pan.baidu.com", "pan.quark.cn", "夸克网盘", "cloud.189.cn", "pan.xunlei")


def has_link(body: str) -> bool:
    b = body or ""
    return any(h in b for h in URL_HINT)


def main() -> int:
    with get_session_factory()() as db:
        print("== 盘账号 ==")
        for a in db.execute(select(PanAccount).order_by(PanAccount.id)).scalars().all():
            print(f"#{a.id:<3} {a.kind:<6} enabled={a.enabled} "
                  f"blocked={bool(a.blocked)} 可建链={can_build_link(a)} "
                  f"reason={(a.blocked_reason or '-')[:70]}")

        print("\n== pan_files 索引(按盘号) ==")
        rows = db.execute(
            select(PanFile.kind, func.count()).group_by(PanFile.kind)
        ).all()
        for aid, n in rows:
            print(f"  {aid}: {n} 条")
        print(f"  合计: {db.scalar(select(func.count()).select_from(PanFile))}")

        print("\n== pan_links 状态分布 ==")
        for st, alive, n in db.execute(
            select(PanLink.status, PanLink.alive, func.count())
            .group_by(PanLink.status, PanLink.alive)
        ).all():
            print(f"  status={st:<10} alive={alive} -> {n}")
        live_url = db.scalar(
            select(func.count()).select_from(PanLink)
            .where(PanLink.status.in_(("done", "reused")), PanLink.our_url.like("http%"))
        )
        alive_url = db.scalar(
            select(func.count()).select_from(PanLink)
            .where(PanLink.status.in_(("done", "reused")), PanLink.our_url.like("http%"),
                   PanLink.alive == 1)
        )
        print(f"  有 our_url 的链: {live_url}  其中判活: {alive_url}")

        print("\n== 素材带链情况 ==")
        mats = db.execute(select(Material)).scalars().all()
        bucket = Counter()
        by_plat = Counter()
        for m in mats:
            ok = has_link(m.body or "")
            bucket[(m.state, ok)] += 1
            if m.state in ("ready", "pending", "new"):
                by_plat[(m.platform_hint or "-", ok)] += 1
        for (st, ok), n in sorted(bucket.items()):
            print(f"  state={st:<10} 带链={ok} -> {n}")
        print("  待发池:")
        for (plat, ok), n in sorted(by_plat.items()):
            print(f"    {plat:<8} 带链={ok} -> {n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
