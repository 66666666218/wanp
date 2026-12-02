# -*- coding: utf-8 -*-
"""用**盘里已有的目录/文件**建分享链(2026-11-30,用户要求「从我们网盘里面找之前的」)。

## 场景
外部转存被配额卡死(百度 25598%、夸克 41029),新素材配不上链;但盘里
2018~2026 年转存下来的资料还在。`/share/pset` 不占空间 ⇒ 盘里有的就能建链。

## 与 `pan_relink_dead.py` 的分工
那个是"死链 → 按标题自动匹配 → 重建",靠 `alive==0 AND source_post_id` 批量跑,
匹配阈值 0.92,dry-run 实测 15 条待发素材只中 2 条。本工具是**人工定向**:
指定盘内路径 → 建一条链 → 打印,用于"我知道盘里有这份资料,给我配上"。

## 红线
- 默认 `--dry-run`(只解析路径与持有号,不建链)。
- 建链后**必须**读者视角 `probe` 通过才 `--apply` 回写库;不通过就当作没建成。
- 只建链,不转存、不删文件。
- 影视内容一律不建(与 relink 同一原因:夸克分享权就是这么丢的)。

```bash
python tools/pan_share_from_disk.py --list 考研          # 先看盘里有哪些相关目录
python tools/pan_share_from_disk.py --path "自动转存/法律硕士历年真题（先保存再下载防止失效）"
python tools/pan_share_from_disk.py --path "..." --apply # 真建链并登记资源库
```
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import select                              # noqa: E402

from app.db.database import get_session_factory            # noqa: E402
from app.db.models import PanFile                          # noqa: E402
from app.services.pan_library import path_tag, real_path   # noqa: E402
from app.services.risk_rules import media_piracy_reason    # noqa: E402


def _holdings(db, kind: str) -> dict[str, list[PanFile]]:
    rows = db.scalars(select(PanFile).where(PanFile.kind == kind)).all()
    out: dict[str, list[PanFile]] = {}
    for r in rows:
        out.setdefault(path_tag(r.path), []).append(r)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--kind", default="baidu", choices=["baidu", "quark"])
    ap.add_argument("--list", default="", help="按关键词列出盘内目录/文件")
    ap.add_argument("--path", default="", help="盘内路径,带 [panX] 前缀或只用尾部")
    ap.add_argument("--pwd", default="", help="分享提取码(默认用 settings.pan_share_pwd)")
    ap.add_argument("--apply", action="store_true", help="真建链并登记(默认只演练)")
    a = ap.parse_args()

    db = get_session_factory()()

    if a.list:
        rows = db.scalars(select(PanFile).where(
            PanFile.kind == a.kind,
            PanFile.path.contains(a.list)).order_by(PanFile.path)).all()
        print(f"命中 {len(rows)} 条")
        for r in rows[:80]:
            print(f"  {'目录' if r.is_dir else '文件'} {r.path}  ({r.size // 1024 // 1024}MB)")
        return 0

    if not a.path:
        print("要给 --path 或 --list")
        return 2

    holds = _holdings(db, a.kind)
    # ★ 先按**真实路径**精确比对,再退回后缀/包含。
    #   只做包含会同时命中"目录本身 + 它的子目录"(实测 3 条),人还得再猜一次。
    want = a.path.strip().strip("/")
    exact = [f for files in holds.values() for f in files
             if real_path(f.path).strip("/") == want]
    if len(exact) == 1:
        hits = exact
    else:
        hits = []
        for tag, files in holds.items():
            for f in files:
                rp = real_path(f.path)
                if rp.endswith(want) or want in rp:
                    hits.append(f)
    if not hits:
        print(f"盘内没有匹配 「{a.path}」 的条目")
        return 2
    if len(hits) > 1:
        print(f"匹配到 {len(hits)} 条,请写得更具体:")
        for h in hits[:20]:
            print(f"  {h.path}")
        return 2

    row = hits[0]
    why = media_piracy_reason(row.name or "")
    if why:
        print(f"★ 拒绝建链:影视/盗版特征({why}) —— {row.name}")
        return 3

    tag = path_tag(row.path)
    print(f"目标: {row.path}\n类型: {'目录' if row.is_dir else '文件'}  "
          f"大小: {row.size // 1024 // 1024}MB  持有号: {tag or '无标签'}")

    from config.settings import get_settings
    from app.infra.pan_liveness import probe
    from app.services import pan_accounts

    st = get_settings()
    pwd = a.pwd or st.pan_share_pwd
    ck = pan_accounts.cookie_for_tag(db, a.kind, tag) if tag else ""
    if not ck:
        print("找不到持有该文件的号(标签对不上),放弃 —— 用错号建链会回 errno=-3")
        return 2

    if not a.apply:
        print("\n[dry-run] 未建链。加 --apply 真建。")
        return 0

    if a.kind == "baidu":
        from vendor.baidupan_transfer import BaiduPanClient
        c = BaiduPanClient(ck)
        res = c.share_own_paths([real_path(row.path)], share_pwd=pwd)
    else:
        from vendor.quark_transfer import QuarkTransfer
        c = QuarkTransfer(ck)
        res = c.share_fids([row.fs_id], title=(row.name or "")[:60])

    url = (res or {}).get("share_url") or ""
    pw = (res or {}).get("password") or ""
    print(f"建链返回: {url}  pwd={pw}  raw={str(res)[:160]}")
    if not url:
        return 4

    alive, reason = probe(url, pw)
    print(f"读者视角: alive={alive}  {reason[:80]}")
    if alive is not True:
        print("★ 建出来但读者打不开 ⇒ 不登记(不留假链)")
        return 5

    import hashlib

    from app.services.pan_library import remember_share

    title = (row.name or "").strip()
    remember_share(db, a.kind,
                   "title:" + hashlib.sha1(title.encode()).hexdigest()[:16],
                   url, pw,
                   [{"name": row.name, "size": int(row.size or 0),
                     "is_dir": bool(row.is_dir)}])
    print(f"已登记资源库: {title}")
    print(f"\nURL: {url}\nPWD: {pw}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
