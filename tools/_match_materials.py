# -*- coding: utf-8 -*-
"""只读:给待发素材在**盘内索引**里找最像的资源(top3),判断能不能配链。

不做任何建链、不写库。用途:在真建链之前先看匹配质量 ——
「考研数学一真题解析怎么用」这种泛标题,错配一条不相干资源比没链更伤。
"""
from __future__ import annotations

import sys
from difflib import SequenceMatcher
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import select                                  # noqa: E402

from app.db.database import get_session_factory                # noqa: E402
from app.db.models import Material, PanFile, PanLink, SourcePost  # noqa: E402
from app.services.pan_bridge import _norm_title, _title_hit    # noqa: E402


def grams(s: str, n: int = 2) -> set[str]:
    return {s[i:i + n] for i in range(len(s) - n + 1)} if len(s) >= n else {s}


def top_matches(title: str, rows: list[PanFile], k: int = 3):
    tg = grams(title)
    scored = []
    for r in rows:
        fn = _norm_title(r.name or "")
        if len(fn) < 4:
            continue
        if _title_hit(title, fn):
            scored.append((1.0, r))
            continue
        fg = grams(fn)
        if len(tg & fg) / max(1, min(len(tg), len(fg))) < 0.30:
            continue
        ratio = SequenceMatcher(None, title, fn).ratio()
        if ratio >= 0.35:
            scored.append((ratio, r))
    scored.sort(key=lambda x: -x[0])
    return scored[:k]


def main() -> int:
    with get_session_factory()() as db:
        files = {k: db.scalars(select(PanFile).where(PanFile.kind == k)).all()
                 for k in ("baidu", "quark")}
        mats = db.execute(
            select(Material).where(Material.state.in_(("pending", "ready", "new")))
            .order_by(Material.id)
        ).scalars().all()
        for m in mats:
            pan = db.get(PanLink, m.pan_link_id) if m.pan_link_id else None
            sp = db.get(SourcePost, pan.source_post_id) if pan and pan.source_post_id else None
            print(f"\n#{m.id} [{m.platform_hint or '-'}] {(m.title or '')[:38]}")
            print(f"   现链: {(('#%s %s alive=%s' % (pan.id, pan.status, pan.alive))
                              if pan else '无')}"
                  f"  源帖标题={(sp.title if sp else '-')[:30]}")
            for kind in ("baidu", "quark"):
                hits = top_matches(_norm_title(m.title or ""), files[kind], 3)
                if not hits:
                    print(f"   {kind}: 无候选")
                for sc, r in hits:
                    tag = "目录" if r.is_dir else "文件"
                    print(f"   {kind} {sc:.2f} {tag} {r.path[:64]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
