# -*- coding: utf-8 -*-
"""存量素材正文的一次性卫生清洗。

## 修什么
1. **悬空引导句**:`...需要的自己转存,地址在这:` + 空行 —— 去链化只剥了
   URL,引子留在原地。全量扫(`touched=None`)能清掉已经被剥过链的老素材。
2. **连续空行**:剥链/剥段落留下的 4~5 个换行。
3. **零宽超密**:旧密度 0.3/0.04 造出来的存量,占比 4%~23% 是混淆指纹。

## 不修什么
- 不改写、不换词、不重排 —— 语义和"已经改过的痕迹"原样保留。
- 不动 `used` 素材(已经发出去的,改库里那份没有意义,下次发也不会用它)。

## 用法
    python tools/fix_bodies.py --dry-run     # 只报告,不动库
    python tools/fix_bodies.py               # 洗 pending
    python tools/fix_bodies.py --all         # 连 dead 一起洗(排查用)

★ 生产库操作纪律:`--dry-run` 先看,确认再跑。改动前自动备份
  `data/matrix.db` 到 `backups/`。
"""
from __future__ import annotations

import argparse
import shutil
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import select  # noqa: E402

from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Material  # noqa: E402
from app.services import body_quality as bq  # noqa: E402
from app.services.obfuscator import restyle, strip_zw, zw_ratio  # noqa: E402
from config.settings import get_settings  # noqa: E402


def _sqlite_path() -> str:
    url = get_settings().database_url
    return url.split("///")[-1] if url.startswith("sqlite") else ""


def _backup() -> Path | None:
    p = _sqlite_path()
    if not p:
        return None
    src = Path(p)
    if not src.exists():
        return None
    dst = ROOT / "backups" / f"matrix.db.bak-bodies-{datetime.now():%Y%m%d-%H%M%S}"
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    return dst


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只报告,不改库")
    ap.add_argument("--all", action="store_true", help="连 used/dead 一起洗")
    args = ap.parse_args()

    if not args.dry_run:
        bak = _backup()
        if bak:
            print(f"已备份:{bak}")

    touched_n = zw_n = 0
    with get_session_factory()() as db:
        q = select(Material)
        if not args.all:
            q = q.where(Material.state == "pending")
        mats = list(db.scalars(q).all())
        print(f"待处理素材 {len(mats)} 条\n")

        for m in mats:
            old = m.body or ""
            if not old.strip():
                continue
            new = bq.tidy_after_delink(old, None)
            if zw_ratio(new) > 0.03:
                new = restyle(new)
            if strip_zw(new) == strip_zw(old) and new == old:
                continue
            probs = bq.lint(new, require_cta=True, require_disclaimer=True)
            flag = bq.worst(probs)
            print(f"#{m.id} [{m.state}] {len(old)}→{len(new)} 字 "
                  f"零宽 {zw_ratio(old):.1%}→{zw_ratio(new):.1%} "
                  f"{'体检:' + bq.summary(probs) if probs else '体检:干净'}")
            if flag == "bad":
                print(f"    ↑ 仍有硬伤:{bq.summary(probs)}")
            if args.dry_run:
                continue
            m.body = new
            db.add(m)
            touched_n += 1
            if zw_ratio(old) > 0.03:
                zw_n += 1

        if not args.dry_run:
            db.commit()

    if args.dry_run:
        print("\n(--dry-run,未改库)")
    else:
        print(f"\n已修 {touched_n} 条(其中重洗零宽 {zw_n} 条)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
