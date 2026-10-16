"""只读探查：去重写掉的那批条目，是「同一个文件列了多次」还是「真存了 N 份副本」。

用法::

    python tools/check_dupes.py

## 为什么要有它

去重（见 `services/dedupe.py`）只是**选材时跳过**，盘上的东西一个都没动。
所以要"删副本腾空间"的话，得先分清两种情况：

| 情况 | 能不能靠删除腾空间 |
| --- | --- |
| 同一 `fid` 被列了多次 | **不能** —— 压根只有一份，删了就是把它删了 |
| **不同** `fid`、同名 | 能 —— 确实存了 N 份 |

⚠️ 本脚本**只读**（只列目录），不建链、不删任何东西。
   真要删得先出删除清单并经需求方逐条确认 —— 见模块末尾的"为什么不顺手删"。
"""

from __future__ import annotations

import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from qqdrive.core.config import load_config                      # noqa: E402
from qqdrive.services.dedupe import dedupe_key                   # noqa: E402
from qqdrive.services.source import (                            # noqa: E402
    drive_display_name, is_adult, is_noise_name, looks_like_resource, make_source,
)

cfg = load_config()
src = make_source("quark-own", cfg, "")

from qqdrive.services.quark import QuarkDrive  # noqa: E402

# (标题, fid, size, 父目录 fid) —— 只收通过过滤的
rows: list[tuple[str, str, int, str]] = []
q = QuarkDrive(src._cookie)
try:
    for item in src._iter_items(q, lambda _m: None):
        raw = str(item.get("file_name") or "")
        if not raw or is_adult(raw):
            continue
        if not looks_like_resource(raw, allow_adult=False):
            continue
        t = drive_display_name(raw)
        if not t or is_noise_name(t):
            continue
        rows.append((t, str(item.get("fid") or ""),
                     int(item.get("size") or 0),
                     str(item.get("pdir_fid") or "")))
finally:
    q.close()

print(f"通过过滤的条目 {len(rows)} 条")

by_title: dict[str, list[tuple[str, int]]] = defaultdict(list)
for t, fid, size, _p in rows:
    by_title[t].append((fid, size))

multi = {t: v for t, v in by_title.items() if len(v) > 1}
print(f"完全同名的条目组 {len(multi)} 组，合计 {sum(len(v) for v in multi.values())} 条")

same_fid = diff_fid = 0
print("\n副本最多的（看 fid 是不是同一个）：")
for t, v in sorted(multi.items(), key=lambda kv: -len(kv[1]))[:12]:
    fids = {f for f, _ in v}
    if len(fids) == 1:
        same_fid += 1
        tag = "同一个 fid（**只是被列了多次**，不是副本）"
    else:
        diff_fid += 1
        tag = f"**{len(fids)} 个不同 fid**（真存了 {len(fids)} 份）"
    # ⚠️ 目录的 size 是 0，看不出真实占用 —— 要算空间得递归列子项
    sz = v[0][1]
    print(f"  ×{len(v):<3} {t[:32]:<32} {tag}  size={sz / 1024 ** 2:.1f}MB")

print(f"\n小结：{len(multi)} 组里 同fid {same_fid} 组 / 不同fid {diff_fid} 组")

# 再把「同名异写」也算进来
by_dk: dict[str, set[str]] = defaultdict(set)
for t, fid, _s, _p in rows:
    k = dedupe_key(t)
    if k:
        by_dk[k].add(fid)
print(f"\n按 dedupe_key 归并后：{len(by_dk)} 个不同资源，"
      f"涉及 {sum(len(v) for v in by_dk.values())} 个不同 fid")
redundant = sum(len(v) - 1 for v in by_dk.values() if len(v) > 1)
print(f"  → {redundant} 个 fid 是同一资源的多余副本")

print("""
## 为什么不顺手删掉

1. **代码里没有删除文件的能力** —— `QuarkDrive` 只有 `delete_share()`
   （删分享链接，不是删文件）。要删得先实现，而删除是**不可逆**的。
2. **这个盘不是我们独有的** —— 86 TB 已用满，其中我们只占约 1%
   （`qqdrive` 755 GB + `redian监听_*` ~150 GB）。副本散落在
   `qqdrive` / `redian监听_*` / `来自：*` 等多个容器里，
   `来自：*` 是**别人共享过来的**，删它可能根本不释放我们的空间。
3. **目录的 size 是 0**，看不出真实占用 —— 在算清"能腾多少"之前，
   删掉 609 个目录属于**代价未知、收益未知**。

真要做清理，正确顺序是：先按上面清单挑出**确定是我们自己的容器**里的副本 →
递归算每个目录的真实大小 → 出删除清单 → 需求方逐条确认 → 且优先走**回收站**
而不是永久删除。
""")
