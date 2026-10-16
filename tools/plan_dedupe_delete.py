"""**只读**生成「删重复」计划：每组**保留 1 份**、列出其余，不删任何东西。

用法::

    python tools/plan_dedupe_delete.py                 # 出计划到 data/dedupe_plan.csv
    python tools/plan_dedupe_delete.py --include-from  # 把「来自：*」容器也算进来

## 「删重复」到底删哪些

⚠️ 必须是**每个重复组保留 1 份、删掉其余 N-1 份**，不是把整组都删了 ——
后者等于把资源彻底删光（`霸王茶姬自定义杯贴` 21 份全删 = 这个资源没了）。
本工具保证 `每组 keep=1`。

## 保留哪一份

按 `(是不是别人共享的, 出现顺序)` 排序取第一个：

- 优先保留**不是** `来自：*` 里的（别人共享过来的内容，删了不占我们的空间、
  还可能动到别人的东西）；
- 其次优先保留**名字里没有 `(1)` `(2)` 这类副本后缀**的那份 ——
  内容一样，但保留"原名"那份，事后看盘的人不会困惑；
- 最后按遍历顺序（根目录 → 各容器），保证结果**可复现**。

## 输出

`data/dedupe_plan.csv`：`组名 / 保留fid / 待删fid / 待删条目所在容器 / 估算大小(字节)`。
CSV 用 UTF-8，Excel 打开可能乱码，用记事本或 VS Code 看。
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from qqdrive.core.config import load_config                       # noqa: E402
from qqdrive.services.dedupe import dedupe_key                    # noqa: E402
from qqdrive.services.quark import QuarkDrive                     # noqa: E402
from qqdrive.services.source import (                             # noqa: E402
    DEFAULT_OWN_CONTAINERS, DEFAULT_OWN_EXCLUDE, drive_display_name,
    is_adult, is_noise_name, looks_like_resource,
)

#: 盘商给的副本后缀：`XXX(1)` / `XXX（2）`
_COPY_SUFFIX_RE = re.compile(r"[（(]\d+[）)]\s*$")

#: 别人共享过来的容器 —— 默认**不删**（删它既不一定释放我们的空间，又动别人的东西）
FROM_OTHERS = "来自："

OUT = Path("data/dedupe_plan.csv")


def iter_all(q: QuarkDrive, log) -> list[dict]:
    """遍历：根目录非容器项 + 各容器下的一层子项，**记下所属容器**。"""
    out: list[dict] = []
    root = q.list_dir_all("0")
    log(f"根目录 {len(root)} 项")
    containers = 0
    for item in root:
        name = str(item.get("file_name") or "")
        if any(x and x in name for x in DEFAULT_OWN_EXCLUDE):
            continue
        is_container = any(name.startswith(c) for c in DEFAULT_OWN_CONTAINERS)
        if not is_container:
            out.append({**item, "_container": "(根目录)"})
            continue
        containers += 1
        try:
            for sub in q.list_dir_all(str(item.get("fid") or "")):
                sub_name = str(sub.get("file_name") or "")
                if any(x and x in sub_name for x in DEFAULT_OWN_EXCLUDE):
                    continue
                out.append({**sub, "_container": name})
        except Exception as exc:  # noqa: BLE001
            log(f"  ⚠️ 列「{name[:16]}」失败：{str(exc)[:40]}")
    log(f"（下探了 {containers} 个容器）")
    return out


def dir_size(q: QuarkDrive, fid: str, depth: int = 0) -> int:
    """估算目录大小：累加**一层**子项的 size（子目录的 size 是 0，所以是**低估**）。"""
    if depth > 2:
        return 0
    total = 0
    try:
        for it in q.list_dir(fid, size=200):
            total += int(it.get("size") or 0)
            if str(it.get("file_type")) == "0" and depth < 2:
                total += dir_size(q, str(it.get("fid") or ""), depth + 1)
    except Exception:  # noqa: BLE001
        return total
    return total


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--include-from", action="store_true",
                    help=f"把「{FROM_OTHERS}*」容器里的副本也算进待删（默认排除）")
    args = ap.parse_args()

    def log(m: str) -> None:
        print(m)

    cfg = load_config()
    q = QuarkDrive(cfg.quark.cookie)
    try:
        items = iter_all(q, log)

        # --- 只保留"可用资源"，与取材口径逐条一致 ---
        rows: list[dict] = []
        for it in items:
            raw = str(it.get("file_name") or "")
            fid = str(it.get("fid") or "")
            if not raw or not fid or is_adult(raw):
                continue
            if not looks_like_resource(raw, allow_adult=False):
                continue
            title = drive_display_name(raw)
            if not title or is_noise_name(title):
                continue
            k = dedupe_key(title)
            if not k:
                continue
            rows.append({"title": title, "fid": fid, "key": k,
                         "container": str(it.get("_container") or ""),
                         "size": int(it.get("size") or 0),
                         "is_dir": str(it.get("file_type")) == "0"})
        log(f"可用资源条目 {len(rows)} 条")

        # --- 分组：每组保留 1 ---
        groups: dict[str, list[dict]] = defaultdict(list)
        for r in rows:
            groups[r["key"]].append(r)

        keep_rows: list[dict] = []
        del_rows: list[dict] = []
        skipped_from_others = 0
        for _k, members in groups.items():
            if len(members) < 2:
                continue
            others = [m for m in members if not m["container"].startswith(FROM_OTHERS)]
            pool = others or members
            ordered = sorted(pool, key=lambda m: (
                m["container"].startswith(FROM_OTHERS),
                bool(_COPY_SUFFIX_RE.search(m["title"])),
                members.index(m)))
            keep = ordered[0]
            rest = [m for m in members if m is not keep]
            if not args.include_from:
                before = len(rest)
                rest = [m for m in rest if not m["container"].startswith(FROM_OTHERS)]
                skipped_from_others += before - len(rest)
            keep_rows.append(keep)
            del_rows.extend(rest)

        log(f"重复组 {len(keep_rows)} 组：保留 {len(keep_rows)} 份 / 待删 {len(del_rows)} 份")
        if skipped_from_others:
            log(f"（另跳过 {skipped_from_others} 份在「{FROM_OTHERS}*」里的 —— "
                f"那是别人共享过来的；要一并处理加 --include-from）")

        # --- 估算待删条目的大小（目录的 size 字段是 0，得下去列一层） ---
        log(f"\n估算 {len(del_rows)} 个待删条目的大小（目录只列 3 层，属**低估**）…")
        total = 0
        for i, r in enumerate(del_rows, 1):
            if r["is_dir"]:
                r["bytes"] = dir_size(q, r["fid"])
            else:
                r["bytes"] = r["size"]
            total += r["bytes"]
            if i % 50 == 0:
                log(f"  …{i}/{len(del_rows)}，累计 {total / 1024**3:.2f} GB")

        OUT.parent.mkdir(parents=True, exist_ok=True)
        with OUT.open("w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["组名", "保留fid", "保留所在容器", "待删fid",
                        "待删所在容器", "估算大小(字节)"])
            by_fid = {r["fid"]: r for r in del_rows}
            for _k, members in groups.items():
                if len(members) < 2:
                    continue
                others = [m for m in members
                          if not m["container"].startswith(FROM_OTHERS)]
                pool = others or members
                ordered = sorted(pool, key=lambda m: (
                    m["container"].startswith(FROM_OTHERS),
                    bool(_COPY_SUFFIX_RE.search(m["title"])),
                    members.index(m)))
                keep = ordered[0]
                for m in members:
                    if m is keep:
                        continue
                    if not args.include_from and m["container"].startswith(FROM_OTHERS):
                        continue
                    w.writerow([keep["title"], keep["fid"], keep["container"],
                                m["fid"], m["container"], by_fid[m["fid"]]["bytes"]])
        log(f"\n计划已写入 {OUT}")
        log(f"预计释放：{total / 1024**3:.2f} GB（{total} 字节，低估）")
        log("\n⚠️ 这只是**计划**，没有删任何东西。确认后再执行。")
    finally:
        q.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
