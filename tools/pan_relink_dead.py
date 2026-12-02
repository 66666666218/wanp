# -*- coding: utf-8 -*-
"""用**盘里已有的资源**重建死链(2026-11-25)。

## 为什么需要
2026-11-25 用户点破一件事:**"网盘被封了,但里面的资源可以使用"**。
实测确认了这句话的三个分层,三者不能混为一谈:

| 层 | 夸克 #7 | 百度 #8 |
|---|---|---|
| 登录凭据 | 有效(能列目录) | 有效 |
| 盘子里的文件 | 在(根目录就 10000 条) | 在(5.5TB) |
| **建分享链** | ❌ `41029 当前用户封禁分享功能受限` | ✅ 实测可建,读者可打开 |

所以"网盘全灭"是个**错误的合并判断**:死的是链(和夸克的分享权),
不是资源。而百度号只是"空间满 + VIP 掉了",建链(`/share/pset`)
**不占空间**,照样能建 —— 实测 `share_own_paths` 建出的链读者视角可读。

## 那为什么以前重建不出来
`pan_bridge._reuse_by_title` 早就有"盘里已有就直接建链"这一层,但它查的是
`pan_files` 索引。而索引是**广度优先 + max_items 上限**,3000 条名额全被
`/来自：iPhone/2017~2019` 的相册吃满,`/自动转存`(226 个资料目录)一条都没进去
⇒ 永远匹配不到 ⇒ 全部掉进 `quota_hold`。根因在 `pan_library.sync_pan`,
已修(PRIORITY_DIRS + 上限 9000)。本工具负责**回填**已经死掉的存量链。

## 红线
- **只对非影视内容建链**:`risk_rules.media_piracy_reason` 命中就跳过。
  夸克 #7 就是被 55 条盗版影视分享带走分享权的(41031/41029 双封),
  百度号不能重演 —— 建一条影视链不是"多一条资源",是"少一个号"。
- 只建链、不转存、不删文件、不调任何社交平台接口。
- 读者视角复验(`pan_liveness.probe`)不过就不回写,宁可留着死链。

```bash
python tools/pan_relink_dead.py --dry-run --limit 30     # 只看能匹配上多少
python tools/pan_relink_dead.py --limit 50               # 真建链
```
"""
from __future__ import annotations

import argparse
import sys
import time
from difflib import SequenceMatcher
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import select                        # noqa: E402

from app.db.database import get_session_factory      # noqa: E402
from app.db.models import PanAccount, PanFile, PanLink, SourcePost  # noqa: E402
from app.services import pan_accounts                # noqa: E402
from app.services.pan_bridge import _norm_title, _title_hit  # noqa: E402
from app.services.pan_library import path_tag, real_path       # noqa: E402
from app.services.risk_rules import media_piracy_reason  # noqa: E402

#: "这是学习资料"的**白名单**证据(2026-11-25)。
#: ★ 为什么用白名单而不是黑名单:`media_piracy_reason` 只认强特征
#:   (`WEB-DL`/`蓝光原盘`/`全 40 集`),像《疯狂动物城》这种标题里
#:   一个强特征都没有,黑名单放它过去 —— 而夸克 #7 正是被 55 条影视分享
#:   带走分享权的。百度号现在还能建链,不能拿它试这一刀。
#:   ⇒ 只复活"能证明是学习资料"的,其余一律不动(不是漏,是不赌)。
_STUDY_WORDS = (
    "考研", "真题", "讲义", "笔记", "教材", "课件", "网课", "视频教程",
    "四六级", "考公", "公务员", "事业编", "教资", "法硕", "管综", "初试",
    "复试", "调剂", "大纲", "招生", "分数线", "报录比", "奥数", "试题",
    "答案", "习题", "单词", "口语", "雅思", "托福", "课程资料", "配套资料",
)


def _grams(s: str, n: int = 2) -> set[str]:
    return {s[i:i + n] for i in range(len(s) - n + 1)} if len(s) >= n else {s}


def best_match(title: str, rows: list[PanFile], ratio_min: float):
    """按标题挑最像的盘内条目(文件和目录都算)。

    ★ 目录也算:考研资料通常是**一个目录**(`04 考研英语（一）历年真题`),
      只匹配文件会把整套课拆成单份 PDF 发出去。
    """
    tg = _grams(title)
    best, best_row = 0.0, None
    for r in rows:
        fn = _norm_title(r.name or "")
        if len(fn) < 4:
            continue
        if _title_hit(title, fn):
            return 1.0, r
        fg = _grams(fn)
        if len(tg & fg) / max(1, min(len(tg), len(fg))) < 0.30:
            continue
        ratio = SequenceMatcher(None, title, fn).ratio()
        if ratio > best:
            best, best_row = ratio, r
    if best_row is None or best < ratio_min:
        return 0.0, None
    return best, best_row


def pick_sharer(db, kind: str, tag: str = "") -> str:
    """挑**持有该文件的号**建链;标签对不上时退回第一个有凭据的号。

    ★ 不能按 `blocked` 筛:`blocked` 说的是"转存装不下",建链不占空间 ——
      按 blocked 筛会把唯一能干活的号筛掉(这是以前"全灭"的另一半原因)。
    ★ 也不能"随便拿一个号":文件在 `[pan8]`、cookie 是 #2 → `/share/pset`
      回 `errno=-3 文件已被删除或移动`,看起来像资源没了,其实是用错号。
    """
    ck = pan_accounts.cookie_for_tag(db, kind, tag) if tag else ""
    if ck:
        return ck
    rows = db.query(PanAccount).filter(PanAccount.kind == kind,
                                       PanAccount.enabled.is_(True)).all()
    for r in rows:
        ck = (pan_accounts.read_cookie(r) or "").strip()
        if ck:
            return ck
    return ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--kind", default="baidu", choices=["baidu", "quark"])
    ap.add_argument("--limit", type=int, default=30)
    ap.add_argument("--min-ratio", type=float, default=0.92)
    ap.add_argument("--interval", type=float, default=1.5)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--include-piracy", action="store_true",
                    help="★ 危险:允许给疑似盗版影视建链(默认禁止)")
    ap.add_argument("--any-content", action="store_true",
                    help="★ 危险:不要求白名单证据(默认只复活学习资料)")
    a = ap.parse_args()

    from config.settings import get_settings
    st = get_settings()
    db = get_session_factory()()

    try:
        if a.kind == "baidu":
            from vendor.baidupan_transfer import BaiduPanClient
            client_cls, share = BaiduPanClient, "share_own_paths"
        else:
            from vendor.quark_transfer import QuarkTransfer
            client_cls, share = QuarkTransfer, "share_fids"

        ck = pick_sharer(db, a.kind)
        if not ck:
            print(f"没有可用的 {a.kind} 凭据")
            return 2

        rows = db.scalars(select(PanFile).where(PanFile.kind == a.kind)).all()
        print(f"盘索引条目 {len(rows)}(文件 {sum(1 for r in rows if not r.is_dir)}"
              f" / 目录 {sum(1 for r in rows if r.is_dir)})")
        if not rows:
            print("索引是空的 —— 先跑 /api/pan/library-sync 或 sync_pan")
            return 2

        #: ★ 必须显式排序:无 `ORDER BY` 的查询在 SQLite 上返回顺序会随执行计划
        #:   变(实测同一条件两次跑,首批候选从 id=3 变成 id=23),那就没法复现、
        #:   也没法"接着上次跑"。
        cands = db.scalars(select(PanLink).where(
            PanLink.kind == a.kind, PanLink.alive == 0,
            PanLink.source_post_id.is_not(None)).order_by(PanLink.id)).all()[:a.limit * 20]

        stat = {"matched": 0, "built": 0, "alive": 0, "piracy": 0,
                "no_match": 0, "fail": 0, "non_study": 0}
        #: 同一盘内条目**只建一条链**:十几条死链常指向同一份资源(同一帖被
        #: 反复转),逐条建链既刷接口又在号上堆一堆重复分享 —— 那正是
        #: "分享滥用"的形态,不是"多几条资源"。
        built_cache: dict[int, tuple[str, str]] = {}
        for pan in cands:
            if stat["alive"] >= a.limit:
                break
            sp = db.get(SourcePost, pan.source_post_id)
            raw_title = getattr(sp, "title", "") or ""
            title = _norm_title(raw_title)
            if len(title) < 6:
                continue
            why_piracy = media_piracy_reason(raw_title)
            if why_piracy and not a.include_piracy:
                stat["piracy"] += 1
                continue
            if not a.any_content and not any(w in raw_title for w in _STUDY_WORDS):
                stat["non_study"] += 1
                continue
            score, row = best_match(title, rows, a.min_ratio)
            if row is None:
                stat["no_match"] += 1
                continue
            stat["matched"] += 1
            print(f"[{pan.id}] {score:.2f} {row.name[:34]} ← {title[:26]}")
            if a.dry_run:
                continue

            if row.id in built_cache:
                url, pwd = built_cache[row.id]
                print(f"   复用本轮已建链:{url}")
            else:
                tag = path_tag(row.path)
                per_tag = pick_sharer(db, a.kind, tag)
                if not per_tag:
                    stat["fail"] += 1
                    print(f"   找不到持有该文件的号(标签 {tag or '无'}),跳过")
                    continue
                c = client_cls(per_tag)
                try:
                    if a.kind == "baidu":
                        res = c.share_own_paths([real_path(row.path)],
                                                share_pwd=st.pan_share_pwd)
                    else:
                        res = c.share_fids([row.fs_id], title=row.name[:60])
                except Exception as exc:            # noqa: BLE001
                    stat["fail"] += 1
                    print(f"   建链失败:{type(exc).__name__} {str(exc)[:80]}")
                    time.sleep(a.interval)
                    continue
                stat["built"] += 1
                url = (res or {}).get("share_url") or ""
                pwd = (res or {}).get("password") or ""
                time.sleep(1.2)

                from app.infra.pan_liveness import probe
                alive, reason = probe(url, pwd)
                print(f"   建链 {url} 读者视角={alive} {reason[:30]}")
                if alive is not True:
                    #: ★ 建出来但读者打不开 = 没有价值,不回写(留着原死链更诚实)
                    stat["fail"] += 1
                    continue
                built_cache[row.id] = (url, pwd)
            stat["alive"] += 1
            pan.our_url = url
            pan.pwd = pwd
            pan.status = "reused"
            pan.alive = 1
            pan.alive_reason = f"重建(盘内已有:{row.name[:40]})"
            pan.alive_checked_at = __import__("datetime").datetime.now()
            pan.dead_reason = f"旧链已死,按盘内资源重建({row.name[:40]})"[:255]
            db.add(pan)
            db.commit()
            #: 登记进资源库:同标题的链下次 `find_share` 直接命中,不再重复建
            try:
                import hashlib
                from app.services.pan_library import remember_share
                remember_share(db, a.kind,
                               "title:" + hashlib.sha1(title.encode()).hexdigest()[:16],
                               url, pwd,
                               [{"name": row.name, "size": int(row.size or 0),
                                 "is_dir": bool(row.is_dir)}])
            except Exception as exc:              # noqa: BLE001 - 记账失败不该毁掉建链
                print(f"   登记资源库失败(不影响本次):{exc}")
            time.sleep(a.interval)

        print("\n结果:", stat)
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
