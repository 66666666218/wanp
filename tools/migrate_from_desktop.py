"""把桌面安装版库的数据并入仓库库（一次性迁移，2026-11-30）。

背景
----
计划任务过去设 GZH_HOME=%APPDATA%\\gzhzdfw-desktop，出稿/投草稿写的是安装版库；
本机服务（python -m server.main）与仓库 CLI 用仓库库。两边 cookie 与稿件分叉：
安装版那套续期在 11-29~11-30 失效，05:00 cron 无法再探活；仓库库续期正常。
本迁移把安装版库里**有业务价值的历史**并入仓库库，之后计划任务统一走仓库库。

范围（只读安装版库，不写它）
----------------------------
1. rewrite_tasks：安装版独有稿件并入；共有行以安装版为准（它更新更晚）；
   安装版 id=954 与仓库 id=954 是两条不同任务 → 安装版那条改存为 max+1；
   与仓库 UNIQUE(article_id, variant_no) 冲突的重复版本跳过并报告。
2. decisions：仓库为空，全量并入。
3. trend_watch / trend_samples：两库 watch id 对同一 article_id 完全对齐，
   共有行以安装版为准（它采样到 11-30），安装版独有 watch 及其采样并入。
4. outputs：只补仓库缺失的文件，绝不覆盖仓库已有文件。

不并入：mp_accounts / mp_proxies（仓库为最新且带全自动打标）、
alerts / renew_attempts（瞬态诊断数据，安装版那套已停摆）。

用法
----
    python tools/migrate_from_desktop.py          # dry-run，只报告
    python tools/migrate_from_desktop.py --apply  # 真正执行（先做在线备份）
"""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

REPO_DB = Path(r"D:\code\gzhzdfw\data\gzhzdfw.db")
REPO_OUT = Path(r"D:\code\gzhzdfw\outputs")
INST_HOME = Path(os.path.expandvars(r"%APPDATA%\gzhzdfw-desktop"))
INST_DB = INST_HOME / "data" / "gzhzdfw.db"
INST_OUT = INST_HOME / "outputs"

REWRITE_COLS = [
    "id", "article_id", "variant_no", "style", "src_title", "src_url", "src_author",
    "mode", "new_title", "digest", "swap_count", "image_count", "word_count", "status",
    "picked", "md_path", "html_path", "draft_media_id", "error", "created_at",
    "updated_at", "orig_score", "orig_level", "flavor_score", "tokens", "compliance",
    "theme", "dup", "my_links", "res_key", "account_id", "kind", "pushed_accounts",
    "src_chars", "src_kind", "facts", "facts_missing", "cover_url",
]
UPDATABLE = [c for c in REWRITE_COLS if c != "id"]
TREND_WATCH_COLS = [
    "id", "article_id", "res_key", "title", "author", "score", "band", "base_posts",
    "base_authors", "base_xianyu", "base_read", "ours_read", "samples",
    "registered_at", "last_sampled_at",
]
TREND_SAMPLE_COLS = [
    "id", "watch_id", "posts", "authors", "xianyu", "read_med", "new_posts",
    "new_authors", "d_xianyu", "hours", "rate", "sampled_at",
]
DECISION_COLS = [
    "id", "article_id", "title", "res_key", "score", "action", "factors", "reasons",
    "blocks", "variants", "style", "theme", "acted", "created_at", "account_id",
]


def table_cols(con: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in con.execute(f"PRAGMA table_info({table})")]


def rewrite_path(p: str | None) -> str:
    if not p:
        return p or ""
    inst_prefix = str(INST_OUT) + os.sep
    if p.startswith(inst_prefix):
        return str(REPO_OUT) + os.sep + p[len(inst_prefix):]
    return p


def backup_repo() -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dst = REPO_DB.with_name(f"{REPO_DB.name}.bak-merge-{stamp}")
    s = sqlite3.connect(str(REPO_DB), timeout=30)
    d = sqlite3.connect(str(dst))
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()
    return dst


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正写入（否则只 dry-run）")
    ap.add_argument("--no-file-copy", action="store_true", help="跳过 outputs 文件补齐")
    args = ap.parse_args()

    for p in (REPO_DB, INST_DB):
        if not p.exists():
            print(f"缺少数据库: {p}")
            return 2

    if args.apply:
        bak = backup_repo()
        print(f"已在线备份仓库库 → {bak}")

    now = time.time()
    repo = sqlite3.connect(str(REPO_DB), timeout=30)
    repo.row_factory = sqlite3.Row
    inst = sqlite3.connect(f"file:{INST_DB}?mode=ro", uri=True, timeout=30)
    inst.row_factory = sqlite3.Row

    summary: dict[str, int] = {}

    # ---------------- rewrite_tasks ----------------
    repo_ids = {r[0] for r in repo.execute("SELECT id FROM rewrite_tasks")}
    inst_ids = {r[0] for r in inst.execute("SELECT id FROM rewrite_tasks")}
    shared_ids = repo_ids & inst_ids
    inst_only = inst_ids - repo_ids
    repo_pairs = {(r[0], r[1]) for r in repo.execute("SELECT article_id, variant_no FROM rewrite_tasks")}
    # 撞号另存的目标 id 必须越过"仓库已有 + 将要插入"两段，否则会撞上 955..1687。
    next_id = max(repo_ids | inst_ids) + 1

    updated = conflicts = imported = renumbered = 0
    skipped: list[tuple[int, int, int]] = []
    plan_renumber: tuple[int, int] | None = None

    for tid in sorted(shared_ids):
        if tid == 954:
            # 两条不同任务撞号：仓库这条 11-18 新任务保持不动，安装版那条另存。
            plan_renumber = (954, next_id)
            continue
        row = inst.execute(f"SELECT {','.join(REWRITE_COLS)} FROM rewrite_tasks WHERE id=?", (tid,)).fetchone()
        d = dict(row)
        vals = [rewrite_path(d[c]) if c in ("md_path", "html_path") else d[c] for c in UPDATABLE]
        if args.apply:
            repo.execute(
                f"UPDATE rewrite_tasks SET {', '.join(c + '=?' for c in UPDATABLE)} WHERE id=?",
                (*vals, tid),
            )
        updated += 1

    for tid in sorted(inst_only):
        row = inst.execute(f"SELECT {','.join(REWRITE_COLS)} FROM rewrite_tasks WHERE id=?", (tid,)).fetchone()
        d = dict(row)
        pair = (d["article_id"], d["variant_no"])
        if pair in repo_pairs:
            conflicts += 1
            skipped.append((tid, d["article_id"], d["variant_no"]))
            continue
        vals = [rewrite_path(d[c]) if c in ("md_path", "html_path") else d[c] for c in REWRITE_COLS]
        if args.apply:
            repo.execute(
                f"INSERT INTO rewrite_tasks ({','.join(REWRITE_COLS)}) "
                f"VALUES ({','.join('?' * len(REWRITE_COLS))})", vals,
            )
        repo_pairs.add(pair)
        imported += 1

    if plan_renumber:
        old, new = plan_renumber
        row = inst.execute(f"SELECT {','.join(REWRITE_COLS)} FROM rewrite_tasks WHERE id=?", (old,)).fetchone()
        d = dict(row)
        d["id"] = new
        vals = [rewrite_path(d[c]) if c in ("md_path", "html_path") else d[c] for c in REWRITE_COLS]
        if args.apply:
            repo.execute(
                f"INSERT INTO rewrite_tasks ({','.join(REWRITE_COLS)}) "
                f"VALUES ({','.join('?' * len(REWRITE_COLS))})", vals,
            )
        renumbered = 1
        print(f"撞号处理: 安装版 id={old} (article {d['article_id']}, {d['status']}) → 新 id={new}")

    summary["rewrite_tasks.update"] = updated
    summary["rewrite_tasks.insert"] = imported
    summary["rewrite_tasks.renumber"] = renumbered
    summary["rewrite_tasks.skip_conflict"] = conflicts
    for s in skipped:
        print(f"  ! 跳过 unique 冲突: inst_id={s[0]} article={s[1]} variant={s[2]}")

    # ---------------- decisions ----------------
    repo_dec = repo.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
    inst_dec = inst.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
    dec_ids = {r[0] for r in repo.execute("SELECT id FROM decisions")}
    dec_insert = 0
    for row in inst.execute(f"SELECT {','.join(DECISION_COLS)} FROM decisions ORDER BY id"):
        d = dict(row)
        if d["id"] in dec_ids:
            continue
        if args.apply:
            repo.execute(
                f"INSERT INTO decisions ({','.join(DECISION_COLS)}) "
                f"VALUES ({','.join('?' * len(DECISION_COLS))})",
                [d[c] for c in DECISION_COLS],)
        dec_insert += 1
    summary["decisions.insert"] = dec_insert
    print(f"decisions: repo {repo_dec} 行, install {inst_dec} 行, 拟并入 {dec_insert} 行")

    # ---------------- trend_watch ----------------
    repo_w = {r["id"]: dict(r) for r in repo.execute(f"SELECT {','.join(TREND_WATCH_COLS)} FROM trend_watch")}
    inst_w = {r["id"]: dict(r) for r in inst.execute(f"SELECT {','.join(TREND_WATCH_COLS)} FROM trend_watch")}
    w_update = w_insert = 0
    w_conflict = 0
    for wid, d in inst_w.items():
        if wid in repo_w:
            r = repo_w[wid]
            if r["article_id"] != d["article_id"]:
                w_conflict += 1
                print(f"  ! trend_watch id={wid} article 不一致 repo={r['article_id']} inst={d['article_id']}，跳过")
                continue
            if args.apply:
                repo.execute(
                    f"UPDATE trend_watch SET {', '.join(c + '=?' for c in TREND_WATCH_COLS if c != 'id')} WHERE id=?",
                    (*[d[c] for c in TREND_WATCH_COLS if c != "id"], wid),
                )
            w_update += 1
        else:
            if args.apply:
                repo.execute(
                    f"INSERT INTO trend_watch ({','.join(TREND_WATCH_COLS)}) "
                    f"VALUES ({','.join('?' * len(TREND_WATCH_COLS))})",
                    [d[c] for c in TREND_WATCH_COLS],)
            w_insert += 1
    summary["trend_watch.update"] = w_update
    summary["trend_watch.insert"] = w_insert
    summary["trend_watch.skip"] = w_conflict

    # ---------------- trend_samples ----------------
    repo_s_ids = {r[0]: r[1] for r in repo.execute("SELECT id, watch_id FROM trend_samples")}
    s_update = s_insert = s_conflict = 0
    for row in inst.execute(f"SELECT {','.join(TREND_SAMPLE_COLS)} FROM trend_samples ORDER BY id"):
        d = dict(row)
        sid = d["id"]
        if sid in repo_s_ids:
            if repo_s_ids[sid] != d["watch_id"]:
                s_conflict += 1
                continue
            if args.apply:
                repo.execute(
                    f"UPDATE trend_samples SET {', '.join(c + '=?' for c in TREND_SAMPLE_COLS if c != 'id')} WHERE id=?",
                    (*[d[c] for c in TREND_SAMPLE_COLS if c != "id"], sid),
                )
            s_update += 1
        else:
            if args.apply:
                repo.execute(
                    f"INSERT INTO trend_samples ({','.join(TREND_SAMPLE_COLS)}) "
                    f"VALUES ({','.join('?' * len(TREND_SAMPLE_COLS))})",
                    [d[c] for c in TREND_SAMPLE_COLS],)
            s_insert += 1
    summary["trend_samples.update"] = s_update
    summary["trend_samples.insert"] = s_insert
    summary["trend_samples.skip"] = s_conflict

    if args.apply:
        # 两张 AUTOINCREMENT 表的序列必须抬到安装版最大值，否则新采样会撞旧 id。
        w_max = max(inst_w) if inst_w else 0
        s_max = inst.execute("SELECT MAX(id) FROM trend_samples").fetchone()[0] or 0
        for t, seq in (("trend_watch", w_max), ("trend_samples", s_max)):
            cur = repo.execute("SELECT seq FROM sqlite_sequence WHERE name=?", (t,)).fetchone()
            if cur is None:
                repo.execute("INSERT INTO sqlite_sequence(name, seq) VALUES (?,?)", (t, seq))
            elif cur[0] < seq:
                repo.execute("UPDATE sqlite_sequence SET seq=? WHERE name=?", (seq, t))
        repo.commit()

    # ---------------- outputs 文件补齐 ----------------
    copied = 0
    if not args.no_file_copy:
        inst_root = str(INST_OUT)
        for root, _dirs, files in os.walk(inst_root):
            for name in files:
                src = Path(root) / name
                rel = src.relative_to(INST_OUT)
                dst = REPO_OUT / rel
                if dst.exists():
                    continue
                if args.apply:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
                copied += 1
    summary["outputs.copy"] = copied

    print("\n== 迁移摘要 ==" + (" (dry-run，未写入)" if not args.apply else " (已写入)"))
    for k, v in summary.items():
        print(f"  {k:30s} {v}")
    print(f"  用时 {time.time() - now:.1f}s")

    repo.close()
    inst.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
