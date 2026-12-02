# -*- coding: utf-8 -*-
"""盘链盘点 —— "先看我盘里有没有,再决定要不要转存"。

## 为什么需要这个工具(2026-10-19,用户要求)
后面的自动化链路(`pan_bridge`)是**在线**判重的:轮到哪条算哪条。但在
真正开跑之前,必须能回答三个问题:

1. **这 527 条链里,有多少条的东西我盘里本来就有?** —— 有就不用转存。
2. **真要转的有多少、占多大?** —— 这是"盘还够不够"的唯一依据。
3. **多少条只是缺提取码 / 已经死了?** —— 缺码的补码就行,死链别再耗配额。

没有这个盘点,扩不扩容、清不清盘只能靠猜。

## 只读纪律
本工具**绝不转存、绝不改库**。它只做两件事:读分享清单 + 比对本地索引。
所有结论都来自 `pan_library` 的同一套口径(`resource_key` / `already_have`),
不在这里另写一份 —— 两处口径一旦分叉,盘点的数字和实际转存的行为就会对不上。

## 用法
    python tools/pan_audit.py                     # 百度,最多 60 条
    python tools/pan_audit.py --limit 200         # 多扫一些(慢,每条间隔 2s)
    python tools/pan_audit.py --kind quark        # 夸克(需先配 cookie)
    python tools/pan_audit.py --only-pwd          # 只扫"有提取码"的(最省请求)
    python tools/pan_audit.py --json out.json     # 明细落盘
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select                                    # noqa: E402

from app.db.database import get_session_factory, init_db          # noqa: E402
from app.db.models import PanLink                                 # noqa: E402
from app.services.pan_library import already_have, share_manifest  # noqa: E402
from config.settings import get_settings                          # noqa: E402
from vendor._compat import get_logger                             # noqa: E402

logger = get_logger("tools.pan_audit")

#: 每条之间固定间隔。**不是"慢一点更礼貌",是硬需求**:分享页接口连打会被限流,
#: 而限流的表现是 `errno=105` + 分享页 404 —— 与"链接已死"**长得一模一样**
#: (本仓 2026-10-13 就因为这个把能搬的链判死过)。
GAP = 2.0

#: 判定"清单读不到"的归因关键字
_PWD_HINTS = ("需提取码", "需要提取码", "提取码错误", "缺少提取码", "提取码不正确")
_DEAD_HINTS = ("已失效", "失效", "不存在", "已取消", "已被删除", "404")


def _classify_error(reason: str) -> str:
    """把"读不到清单"的原因分类。**必须分开**:缺码能补,死链不能。"""
    text = reason or ""
    if any(h in text for h in _PWD_HINTS):
        return "缺提取码"
    if any(h in text for h in _DEAD_HINTS):
        return "已失效"
    if "未配置" in text:
        return "未配置cookie"
    return "其他错误"


def _gb(n: int) -> str:
    return f"{n / 2 ** 30:.2f} GB"


def main() -> int:
    ap = argparse.ArgumentParser(description="盘链盘点(只读,不转存)")
    ap.add_argument("--kind", default="baidu", choices=("baidu", "quark"))
    ap.add_argument("--limit", type=int, default=60)
    ap.add_argument("--only-pwd", action="store_true",
                    help="只扫有提取码的链(最省请求)")
    ap.add_argument("--gap", type=float, default=GAP)
    ap.add_argument("--json", default="", help="把明细写成 JSON")
    args = ap.parse_args()

    st = get_settings()
    init_db()
    db = get_session_factory()()

    q = select(PanLink).where(PanLink.kind == args.kind,
                              PanLink.status.in_(("pending", "failed")))
    if args.only_pwd:
        q = q.where(PanLink.src_pwd != "")
    rows = list(db.scalars(q.order_by(PanLink.tries, PanLink.id)
                           .limit(max(1, args.limit))).all())

    n_total = len(list(db.scalars(select(PanLink)
                                  .where(PanLink.kind == args.kind)).all()))
    print(f"\n盘链盘点 · {args.kind}")
    print("=" * 62)
    print(f"库里该盘链共 {n_total} 条,本次扫 {len(rows)} 条"
          f"{'(仅带提取码的)' if args.only_pwd else ''}")
    print(f"判重阈值 pan_dup_ratio={st.pan_dup_ratio}"
          f";每条间隔 {args.gap}s\n")

    if not rows:
        print("没有可扫的链(队列已空或都已转存)。")
        return 0

    have: list[dict] = []       # 我盘已有 → 不需要转存
    need: list[dict] = []       # 需要转存
    no_pwd: list[dict] = []     # 缺提取码
    dead: list[dict] = []
    other: list[dict] = []

    for i, pan in enumerate(rows, 1):
        # 没码的百度链:不去打请求(打了也是解析失败),直接归类
        if args.kind == "baidu" and not (pan.src_pwd or "").strip():
            no_pwd.append({"id": pan.id, "url": pan.origin_url,
                           "reason": "库里没有提取码"})
            print(f"  [{i}/{len(rows)}] #{pan.id} 缺码(跳过请求)")
            continue
        try:
            man = share_manifest(args.kind, pan.origin_url, st,
                                 password=(pan.src_pwd or ""))
        except Exception as exc:                                # noqa: BLE001
            man = {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}
        if not man.get("ok"):
            item = {"id": pan.id, "url": pan.origin_url,
                    "reason": man.get("reason", "")}
            cat = _classify_error(item["reason"])
            (no_pwd if cat == "缺提取码" else
             dead if cat == "已失效" else other).append(item)
            print(f"  [{i}/{len(rows)}] #{pan.id} {cat}:"
                  f"{item['reason'][:50]}")
        else:
            cov = already_have(db, args.kind, man["entries"])
            item = {"id": pan.id, "url": pan.origin_url,
                    "files": man["n_files"], "size": man["total_size"],
                    "matched": cov["matched"], "total": cov["total"],
                    "ratio": round(cov["ratio"], 3)}
            if cov["total"] and cov["ratio"] >= float(st.pan_dup_ratio):
                have.append(item)
                print(f"  [{i}/{len(rows)}] #{pan.id} 已有 "
                      f"{cov['matched']}/{cov['total']} "
                      f"({cov['ratio'] * 100:.0f}%) {_gb(man['total_size'])}"
                      f" —— 不用转存")
            else:
                need.append(item)
                print(f"  [{i}/{len(rows)}] #{pan.id} 需要 "
                      f"({cov['matched']}/{cov['total']} 已有)"
                      f" {_gb(man['total_size'])}")
        time.sleep(max(0.0, args.gap))

    # ---------------- 汇总 ----------------
    scanned = len(have) + len(need) + len(no_pwd) + len(dead) + len(other)
    have_size = sum(x["size"] for x in have)
    need_size = sum(x["size"] for x in need)
    print("\n" + "=" * 62)
    print(f"扫了 {scanned} 条")
    print(f"  ✔ 我盘已有,不用转存 : {len(have):3d} 条  {_gb(have_size)}")
    print(f"  → 需要转存          : {len(need):3d} 条  {_gb(need_size)}")
    print(f"  ? 缺提取码(可补码)  : {len(no_pwd):3d} 条")
    print(f"  ✘ 已失效(别再试)    : {len(dead):3d} 条")
    print(f"  ! 其他错误          : {len(other):3d} 条")

    if have or need:
        dedup_saved = len(have) / max(1, len(have) + len(need))
        print(f"\n判重命中率 {dedup_saved * 100:.0f}%"
              f"(省下 {len(have)} 次转存 / {_gb(have_size)})")

    # ★ 空间结论必须写出来:这是"要不要清盘/扩容"的唯一依据
    try:
        from vendor.baidupan_transfer import quota_info

        ck = (st.pan_baidu_cookie or "").strip()
        if args.kind == "baidu" and ck:
            qi = quota_info(ck, timeout=10.0)
            if qi.get("ok"):
                left = qi["left"]
                print(f"\n百度盘: {qi['used'] / 2 ** 40:.2f}/"
                      f"{qi['total'] / 2 ** 40:.2f} TB, 剩 {_gb(left)}"
                      + ("  ⚠️ SVIP 已过期(超额状态,转存会被拒)" if qi.get("expire") else ""))
                if need_size:
                    if qi.get("blocked"):
                        print("  ⚠️ 当前**写不进去**:需续费或清盘到 2TB 以下才能转存")
                    elif need_size > left:
                        print(f"  ⚠️ 本次要转 {_gb(need_size)} 但只剩 {_gb(left)}"
                              f" —— 会中途失败,先清盘或扩容")
                    else:
                        print(f"  ✔ 空间够:要转 {_gb(need_size)},剩 {_gb(left)}")
    except Exception as exc:                                    # noqa: BLE001
        logger.warning("查配额失败(不影响盘点):%s", exc)

    if args.json:
        Path(args.json).write_text(json.dumps(
            {"kind": args.kind, "scanned": scanned,
             "have": have, "need": need, "no_pwd": no_pwd,
             "dead": dead, "other": other},
            ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n明细已写入 {args.json}")

    if other:
        print("\n其他错误(前 5 条,多半是要修的 bug):")
        for x in other[:5]:
            print(f"  #{x['id']} {x['reason'][:90]}")

    db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
