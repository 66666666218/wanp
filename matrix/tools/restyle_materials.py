# -*- coding: utf-8 -*-
"""把存量素材的零宽注入按当前密度重洗一遍。

背景:旧配置 `obfuscate_density=0.3` 造出的正文,零宽字符占到 20% 上下 ——
那不是"防查重",那是**在文本里写"这段被机器处理过"**。密度已降到 0.04,
但存量素材不会自己变干净,所以:

- `pending`(还没发的):直接重洗,反正要发;
- `used`(已经发出去的):**默认不动**。平台上那篇文章已经定型,改库里的
  副本只会让"库内文本"与"线上文本"不一致,复盘时对不上;真要改就得重新
  发布,那是另一个决定。
- `dead`:不动。

用法:
    python tools/restyle_materials.py --dry-run     # 只报告
    python tools/restyle_materials.py               # 洗 pending
"""
from __future__ import annotations

import argparse
import sys

from app.db.database import get_session_factory
from app.db.models import Material
from app.services.obfuscator import needs_restyle, restyle, zw_ratio
from config.settings import get_settings


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只报告,不写库")
    ap.add_argument("--all-states", action="store_true",
                    help="连 used/dead 一起洗(默认只洗 pending)")
    args = ap.parse_args()
    st = get_settings()

    with get_session_factory()() as db:
        rows = db.query(Material).order_by(Material.id).all()
        print(f"密度配置 = {st.obfuscate_density}  阈值 = 3.0%\n")
        todo, skipped = [], 0
        for m in rows:
            r = zw_ratio(m.body)
            flag = "★超标" if needs_restyle(m.body) else "  正常"
            print(f"#{m.id:>2} {m.state:8} 零宽 {r*100:5.1f}%  {flag}  "
                  f"{(m.title or '')[:28]}")
            if not needs_restyle(m.body):
                continue
            if m.state == "pending" or args.all_states:
                todo.append(m)
            else:
                skipped += 1

        print(f"\n待洗 {len(todo)} 条,跳过(已发/已死) {skipped} 条")
        if not todo or args.dry_run:
            return 0

        for m in todo:
            before = zw_ratio(m.body)
            m.body = restyle(m.body, st.obfuscate_density)
            after = zw_ratio(m.body)
            db.add(m)
            print(f"  洗 #{m.id}:{before*100:.1f}% → {after*100:.1f}%")
        db.commit()
        print(f"✓ 已洗 {len(todo)} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
