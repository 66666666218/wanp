# -*- coding: utf-8 -*-
"""把**盘内资源链**绑到待发素材上(2026-11-30)。

## 为什么单独一个工具
`pan_share_from_disk.py` 只负责"建一条链并登记资源库",它不知道要发给谁。
待发素材的 `pan_link_id` 指向的旧链已经 `alive=0`(百度 235 条全打不开),
`link_fallback.link_of` 会退到借链/纯文字 ⇒ 正文里"需要的自取"后面是空的。
这里补最后一步:链 → `PanLink` 记录 → `Material.pan_link_id`。

## 三条纪律
- **只绑内容对得上的**:`--path` 由人指定,不从素材标题自动匹配
  (实测 top 匹配只有 0.38~0.50,错配比没链更伤 —— 读者点开发现货不对板)。
- 绑定前**必须**过读者视角 `probe`,不通就不绑(不留假链)。
- 换链时把旧链的 `borrow_material_id` 释放掉,否则那条原链永远"已借出"。

```bash
python tools/pan_bind_material.py --material 60 --path "自动转存/法律硕士历年真题（先保存再下载防止失效）"
python tools/pan_bind_material.py --material 11,29,63 --url https://pan.baidu.com/s/1lXOMUhjJw748r31CkwibDA --pwd 8888
python tools/pan_bind_material.py --material 65 --url ... --dry-run
```
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import select                              # noqa: E402

from app.db.database import get_session_factory            # noqa: E402
from app.db.models import Material, PanFile, PanLink       # noqa: E402
from app.services.pan_library import path_tag, real_path   # noqa: E402


def _resolve_disk(db, kind: str, path: str) -> PanFile | None:
    want = path.strip().strip("/")
    rows = db.scalars(select(PanFile).where(PanFile.kind == kind)).all()
    exact = [r for r in rows if real_path(r.path).strip("/") == want]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        print(f"★ 路径在多个号上都有({len(exact)} 条),请带 [panX] 前缀指定")
        return None
    tail = [r for r in rows if real_path(r.path).endswith(want)]
    if len(tail) == 1:
        return tail[0]
    print(f"没有唯一匹配 `{path}`(后缀命中 {len(tail)} 条)")
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--material", required=True, help="素材 id,逗号分隔")
    ap.add_argument("--path", default="", help="盘内路径(带账号标签),自动建链")
    ap.add_argument("--url", default="", help="已建好的分享链")
    ap.add_argument("--pwd", default="")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    ids = [int(x) for x in a.material.replace("，", ",").split(",") if x.strip()]
    db = get_session_factory()()

    url, pwd, why = a.url.strip(), a.pwd.strip(), ""
    if not url:
        if not a.path:
            print("要给 --path 或 --url")
            return 2
        row = _resolve_disk(db, "baidu", a.path)
        if row is None:
            return 2
        from app.services.risk_rules import media_piracy_reason

        bad = media_piracy_reason(row.name or "")
        if bad:
            print(f"★ 拒绝:影视/盗版特征 {bad}")
            return 3
        if a.dry_run:
            print(f"[dry-run] 会为 {row.path} 建链并绑给素材 {ids}")
            return 0
        from config.settings import get_settings
        from app.infra.pan_liveness import probe
        from app.services import pan_accounts
        from vendor.baidupan_transfer import BaiduPanClient

        st = get_settings()
        tag = path_tag(row.path)
        ck = pan_accounts.cookie_for_tag(db, "baidu", tag) if tag else ""
        if not ck:
            print(f"找不到持有 {row.path} 的号(标签 {tag})")
            return 2
        res = BaiduPanClient(ck).share_own_paths(
            [real_path(row.path)], share_pwd=a.pwd or st.pan_share_pwd)
        url = (res or {}).get("share_url") or ""
        pwd = (res or {}).get("password") or ""
        print(f"建链 {row.path} → {url} pwd={pwd}")
        if not url:
            return 4
        alive, why = probe(url, pwd)
        print(f"读者视角 alive={alive} {why[:60]}")
        if alive is not True:
            print("★ 建出来但读者打不开,不绑")
            return 5
        src = f"disk:{real_path(row.path)}"
    else:
        src = f"disk:{url}"
        if not a.dry_run:
            from app.infra.pan_liveness import probe

            alive, why = probe(url, pwd)
            print(f"读者视角 alive={alive} {why[:60]}")
            if alive is not True:
                print("★ 该链读者打不开,不绑")
                return 5

    if a.dry_run:
        print(f"[dry-run] 会把 {url} 绑给素材 {ids}")
        return 0

    for mid in ids:
        mat = db.get(Material, mid)
        if mat is None:
            print(f"素材#{mid} 不存在,跳过")
            continue
        #: 换链前把旧链的"已借出"台账释放 —— 否则那条原链永远占着。
        old = db.get(PanLink, mat.pan_link_id) if mat.pan_link_id else None
        if old is not None and old.borrow_material_id == mid:
            old.borrow_material_id = None
            db.add(old)

        pan = db.scalar(select(PanLink).where(PanLink.our_url == url))
        if pan is None:
            pan = PanLink(origin_url=src, kind="baidu", status="reused")
            db.add(pan)
            db.flush()
        pan.our_url = url
        pan.pwd = pwd
        pan.kind = "baidu"
        pan.status = "reused"
        pan.alive = 1
        pan.alive_reason = "盘内已有资源直接建链"
        pan.alive_checked_at = datetime.now()
        pan.dead_reason = ""
        pan.src_pwd = pan.src_pwd or ""
        db.add(pan)
        db.flush()

        mat.pan_link_id = pan.id
        db.add(mat)
        db.commit()
        print(f"素材#{mid} ← 链#{pan.id} {url} (pwd={pwd})")

    print("\n完成。发布时 `link_fallback.link_of` 会优先用这条自有链。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
