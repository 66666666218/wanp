"""**执行**删重复计划（按 `plan_dedupe_delete.py` 出的清单）。

用法::

    python tools/apply_dedupe_delete.py --limit 50          # 干跑：只列要删什么
    python tools/apply_dedupe_delete.py --limit 50 --apply  # 真删（进回收站）

## 三条硬约束（写在代码里，不是写在文档里）

1. **不传 `--apply` 就绝不调删除接口** —— 默认干跑。
2. **待删 fid 与"保留 fid"集合做任何交集就中止** —— 保证每组至少留一份。
   删重复的正确语义是"保留 1、删其余"，把整组删光等于资源没了。
3. **默认进回收站**（`action_type=2`，已实测验证可恢复）。
   `--permanent` 才会彻底删，且要再传一次 `--i-know-its-irreversible`。

## 为什么每批都要量配额

网盘回收站里的东西**通常仍占配额** —— 也就是说"进回收站"未必真的腾出空间。
所以本脚本在**删前 / 删后各量一次 `quota()`** 并把差值打出来，
这一步决定了"要不要继续删剩下的"。
"""

from __future__ import annotations

import argparse
import csv
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from qqdrive.core.config import load_config          # noqa: E402
from qqdrive.services.quark import QuarkDrive, QuarkError  # noqa: E402

LOG = Path("data/dedupe_delete_log.csv")


def _gb(n: int) -> str:
    return f"{n / 1024**3:.2f} GB"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", default="data/dedupe_plan.csv")
    ap.add_argument("--limit", type=int, default=50, help="只处理最大的前 N 条")
    ap.add_argument("--skip-done", action="store_true",
                    help="跳过执行日志里已经成功删过的 fid（分多批跑时必须开）")
    ap.add_argument("--batch", type=int, default=10)
    ap.add_argument("--apply", action="store_true", help="**真删**；不传就是干跑")
    ap.add_argument("--permanent", action="store_true", help="彻底删（默认进回收站）")
    ap.add_argument("--i-know-its-irreversible", action="store_true")
    args = ap.parse_args()

    if args.permanent and not args.i_know_its_irreversible:
        print("❌ --permanent 必须同时传 --i-know-its-irreversible")
        return 2

    rows = list(csv.DictReader(Path(args.plan).open(encoding="utf-8")))
    if not rows:
        print("计划为空")
        return 1

    keep_fids = {str(r["保留fid"]).strip() for r in rows if r.get("保留fid")}
    del_fids = {str(r["待删fid"]).strip() for r in rows if r.get("待删fid")}
    clash = keep_fids & del_fids
    if clash:
        print(f"❌ 有 {len(clash)} 个 fid 同时出现在「保留」与「待删」里，中止："
              f"{list(clash)[:3]}")
        return 2

    done_before = 0
    if args.skip_done and LOG.exists():
        old = list(csv.DictReader(LOG.open(encoding="utf-8")))
        already = {str(r["fid"]).strip() for r in old if r.get("结果") == "ok"}
        before_n = len(rows)
        rows = [r for r in rows if str(r["待删fid"]).strip() not in already]
        done_before = before_n - len(rows)
        print(f"跳过日志里已删过的 {done_before} 条")

    rows.sort(key=lambda r: -int(r["估算大小(字节)"] or 0))
    todo = rows[:args.limit]
    total = sum(int(r["估算大小(字节)"] or 0) for r in todo)

    print(f"计划共 {len(rows)} 条待删；本次处理**最大的 {len(todo)} 条**")
    print(f"预计涉及 {_gb(total)}（估算，属低估）")
    print(f"模式：{'**真删**' if args.apply else '干跑（不会调删除接口）'}"
          f" / {'**彻底删**' if args.permanent else '进回收站（可恢复）'}")
    print("\n前 15 条：")
    for r in todo[:15]:
        print(f"  {_gb(int(r['估算大小(字节)'] or 0)):>12}  {r['组名'][:26]:<26} "
              f"待删={r['待删fid'][:12]}… 容器={r['待删所在容器'][:18]}")

    if not args.apply:
        print("\n（干跑结束。要真删请加 --apply）")
        return 0

    cfg = load_config()
    q = QuarkDrive(cfg.quark.cookie)
    try:
        before = q.quota()
        print(f"\n删前配额：已用 {_gb(before['used'])} / 共 {_gb(before['total'])}"
              f"，剩余 {before['free'] / 1024**2:.0f} MB")

        done: list[str] = []
        failed: list[tuple[str, str]] = []
        for i in range(0, len(todo), args.batch):
            chunk = todo[i:i + args.batch]
            fids = [str(r["待删fid"]).strip() for r in chunk]
            try:
                q.delete_files(fids, to_recycle=not args.permanent)
                done.extend(fids)
                print(f"  ✅ 第 {i // args.batch + 1} 批 {len(fids)} 条已提交")
            except QuarkError as exc:
                failed.extend((f, str(exc)[:80]) for f in fids)
                print(f"  ❌ 第 {i // args.batch + 1} 批失败：{str(exc)[:80]}")
            time.sleep(1)

        # 删后自检：不能只信接口返回的 ok
        time.sleep(3)
        try:
            recycle = q.list_recycle(size=50)
            in_trash = {str(x.get("fid") or "") for x in recycle}
            if args.permanent:
                print(f"（彻底删模式，回收站里查到 {len(in_trash)} 条，不做比对）")
            else:
                hit = [f for f in done if f in in_trash]
                print(f"  自检：{len(hit)}/{len(done)} 条在回收站列表里查得到"
                      f"（回收站只返回第一页 50 条，查不到不等于没删）")
        except QuarkError as exc:
            print(f"  ⚠️ 回收站列表查不动：{str(exc)[:80]}")

        after = q.quota()
        delta = after["used"] - before["used"]
        print(f"\n删后配额：已用 {_gb(after['used'])}，剩余 {after['free'] / 1024**2:.0f} MB")
        print(f"**已用变化 {delta / 1024**3:+.3f} GB**"
              f"（负=腾出空间；接近 0 ⇒ 回收站仍占配额，进回收站腾不出空间）")

        # ⚠️ 删完之后**盘上清单缓存就过期了**（里面还留着已删的 fid），
        #    不清的话接下来 6 小时里取材会一直拿已删条目去建链、白失败一片。
        stale = list(Path("data").glob("quark_inventory_*.json"))
        for f in stale:
            try:
                f.unlink()
            except OSError:
                pass
        if stale:
            print(f"  已清掉 {len(stale)} 份盘上清单缓存（含已删 fid，必须重建）")

        LOG.parent.mkdir(parents=True, exist_ok=True)
        new = not LOG.exists()
        with LOG.open("a", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            if new:
                w.writerow(["时间", "fid", "组名", "容器", "估算大小(字节)", "模式", "结果"])
            now = time.strftime("%Y-%m-%d %H:%M:%S")
            mode = "彻底删" if args.permanent else "回收站"
            for r in todo:
                f = str(r["待删fid"]).strip()
                w.writerow([now, f, r["组名"], r["待删所在容器"],
                            r["估算大小(字节)"], mode,
                            "ok" if f in done else "fail"])
        print(f"\n执行明细：{LOG}")
        return 0 if not failed else 1
    finally:
        q.close()


if __name__ == "__main__":
    raise SystemExit(main())
