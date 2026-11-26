"""只建一条**多图文草稿**，人工去后台核对，不发表、不删任何东西。

为什么需要它:
    多图文的提交形态只有编辑器源码级证据（`getPostData` 里的
    `count/articlenum` 与 `字段名+序号`），本地**没有真机抓包**。
    在把「每日自动合并」打开之前，必须先真建一条 2 篇的多图文草稿，
    人工去公众号后台草稿箱确认：两条都在、标题/正文/封面都对。
    这一步通过之前，不要开 `PUBLISH_AUTO_MERGE=1`。

安全默认:
    `--dry-run`（默认）只打印将构造的表单摘要，**不发任何请求**；
    `--go` 才真建一条草稿（**不发表、不删原稿**）。

用法:
    python tools/probe_merge.py --account 1 --limit 2            # 只看表单
    python tools/probe_merge.py --account 1 --limit 2 --go       # 真建一条草稿

产出:
    logs/merge_probe_<ts>.json —— 表单摘要 / 结果 / 新草稿 appmsgid
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from publishers import mp_draft_multi, mp_store  # noqa: E402
from publishers.mp_draft_multi import MultiItem  # noqa: E402


def _demo_items(n: int) -> list[MultiItem]:
    """构造 n 篇占位内容（真实正文替换掉这一段就能验证图文排版）。"""
    out: list[MultiItem] = []
    for i in range(n):
        out.append(MultiItem(
            title=f"多图文探测第 {i + 1} 篇",
            content=(f"<p>这是第 {i + 1} 篇正文，用于验证多图文草稿能否一次提交 "
                     f"{n} 篇。</p><p>第二段：确认正文 HTML 被完整保留。</p>"),
            digest=f"第 {i + 1} 篇摘要",
            author="探测",
        ))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", default="", help="mp 号 id(留空=默认号)")
    ap.add_argument("--limit", type=int, default=2, help="建几篇（默认 2，上限 8）")
    ap.add_argument("--go", action="store_true",
                    help="真的建草稿（仍然不发表、不删任何东西）")
    a = ap.parse_args()

    acct = mp_store.get(a.account) if a.account else mp_store.default()
    if acct is None:
        print("  ✗ 没有可用号, 先 mplogin")
        return 1

    n = max(2, min(8, int(a.limit or 2)))
    items = _demo_items(n)
    print(f"== 多图文探测 ==  号: {acct.label}  篇数: {n}")

    form = mp_draft_multi.build_multi_form(acct, items)
    summary = mp_draft_multi.form_summary(form)
    print(f"  表单字段: {len(form)} 个（18 全局 + 109×{n} 每篇 + req 展开）")
    for row in summary:
        if "value" in row:
            if row["key"] in ("token", "fingerprint", "random"):
                print(f"    {row['key']}: (已脱敏, len={row['len']})")
            elif row["key"] in ("count", "articlenum", "AppMsgId"):
                print(f"    {row['key']}: {row['value']!r}")
        else:
            print(f"    {row['key']}: {row['len']} chars  {row['head'][:40]!r}")

    ts = int(time.time())
    out: dict = {"account": acct.name, "account_id": int(acct.id or 0),
                 "item_count": n, "go": bool(a.go),
                 "form_fields": len(form), "summary": summary}
    os.makedirs("logs", exist_ok=True)

    if not a.go:
        print("\n  (dry-run：没有发任何请求。确认上面的字段形态后加 --go 真建一条)")
    else:
        print("\n  → 建草稿中…（不发表、不删任何东西）")
        res = mp_draft_multi.create_multi_draft(acct, items)
        out["result"] = {"ok": res.ok, "step": res.step, "error": res.error,
                         "media_id": str(res.media_id or "")}
        if res.ok:
            print(f"  ✓ 已建多图文草稿 appmsgid={res.media_id}")
            print("    ★ 请立刻去公众号后台「草稿箱」人工核对：")
            print(f"      · 是否一条草稿里有 {n} 篇图文")
            print("      · 每篇标题/正文是否正确、封面是否正常")
            print("      核对通过后再开 PUBLISH_AUTO_MERGE=1 + WX_ALLOW_FREEPUBLISH=1")
        else:
            print(f"  ✗ 建草稿失败: {res.step}: {res.error}")

    fp = f"logs/merge_probe_{ts}.json"
    with open(fp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print(f"\n完整留档: {fp}")
    return 0 if (not a.go or out.get("result", {}).get("ok")) else 1


if __name__ == "__main__":
    raise SystemExit(main())
