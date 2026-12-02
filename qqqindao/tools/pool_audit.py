"""审计投放池：哪些频道在发、来源是什么、发得怎么样。

    python tools/pool_audit.py                  # 只读：列出投放池
    python tools/pool_audit.py --all            # 连"仅同步发现"的也列出来
    python tools/pool_audit.py --sync G1 G2     # 把 G1/G2 降级成 sync（移出投放池）
    python tools/pool_audit.py --sync-file x.txt   # 一行一个 guild_id
    python tools/pool_audit.py --restore G1     # 反悔：改回 self（重新进投放池）

为什么要这个工具（2026-10-17）：
    多号之后 `sync_joined()` 取的是**各账号云端列表的并集**，里面混着各账号
    自己的个人订阅（相亲交友群、C 语言技术群……）。它们从没走过我方加入动作，
    却被并进了投放池 —— 拿一个名额换一次 `当前暂无权限`。
    今天那 2 条黑名单就是这么来的：
        84269661635401615  cpdD处对象扩列交友聊天群
        71059801639571581  编程集聚地-C语言C++

`join_source` 三档：
    self  我方 `join-guild` 成功（prospector 纳新 / join_pool.py）→ 投放
    sync  只在某个号的云端列表里看到                              → **不投放**
    ''    本列上线前的历史数据                                    → 视同可信，投放

⚠️ `--sync` 只改标签、不动 `joined`，随时可以 `--restore` 反悔。
   **默认 dry-run**，要真改得加 `--apply`。
"""

from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from qqdrive.core.config import load_config                       # noqa: E402
from qqdrive.store.repository import (                            # noqa: E402
    JOIN_SOURCE_SELF, JOIN_SOURCE_SYNC, Store,
)

_LABEL = {JOIN_SOURCE_SELF: "self 我方加入",
          JOIN_SOURCE_SYNC: "sync 仅同步发现",
          "": "''   历史(视同可信)"}


def _survival(store: Store) -> dict[str, tuple[int, int]]:
    """每个频道 (存活, 总数)。"""
    rows = store._conn.execute(  # noqa: SLF001 —— 只读统计，不值得为它加方法
        """SELECT p.guild_id,
                  SUM(CASE WHEN s.alive=1 THEN 1 ELSE 0 END),
                  COUNT(*)
             FROM publish_record p
             LEFT JOIN publish_survival s ON s.feed_id=p.feed_id
            GROUP BY p.guild_id""").fetchall()
    return {str(r[0]): (int(r[1] or 0), int(r[2] or 0)) for r in rows}


def main() -> None:
    args = sys.argv[1:]
    show_all = "--all" in args
    apply = "--apply" in args
    demote: list[str] = []
    restore: list[str] = []
    if "--sync" in args:
        i = args.index("--sync")
        demote = [a for a in args[i + 1:] if not a.startswith("--")]
    if "--restore" in args:
        i = args.index("--restore")
        restore = [a for a in args[i + 1:] if not a.startswith("--")]
    if "--sync-file" in args:
        p = Path(args[args.index("--sync-file") + 1])
        demote += [ln.strip() for ln in p.read_text(encoding="utf-8").splitlines()
                   if ln.strip() and not ln.startswith("#")]

    cfg = load_config()
    store = Store(cfg.store.db_path)
    try:
        if demote or restore:
            todo = ([(g, JOIN_SOURCE_SYNC) for g in demote]
                    + [(g, JOIN_SOURCE_SELF) for g in restore])
            print(f"{'执行' if apply else '预览（加 --apply 才真改）'}："
                  f"{len(todo)} 个频道改来源\n")
            hit = 0
            for gid, to in todo:
                row = store._conn.execute(  # noqa: SLF001
                    "SELECT name, joined, join_source FROM channel WHERE guild_id=?",
                    (gid,)).fetchone()
                if not row:
                    print(f"  ⚠️ {gid}  库里没有这个频道，跳过")
                    continue
                hit += 1
                print(f"  {gid}  {row[0] or '(无名)'}  "
                      f"joined={row[1]}  {row[2] or '(空)'} → {to or '(空)'}")
                if apply:
                    store.set_join_source(gid, to)
            print(f"\n{'✅ 已改' if apply else '可改'} {hit} 个。"
                  f"（`pool_channel_ids()` 只放行非 sync 的）")
            if not apply:
                print("⚠️ 这只是预览，什么都没改。确认无误再加 --apply。")
            return

        pool = store.pool_channel_ids()
        joined = store.joined_guild_ids()
        surv = _survival(store)
        cfg_allow = set(cfg.publish.allowed_set)
        ledger = store.allowed_guild_ids()

        rows = store._conn.execute(  # noqa: SLF001
            "SELECT guild_id,name,joined,join_source,member_count,joined_at,join_error "
            "FROM channel WHERE joined=1 ORDER BY join_source, member_count DESC"
        ).fetchall()

        src_cnt = Counter(str(r[3] or "") for r in rows)
        print(f"护栏 allowed = {len(cfg_allow | ledger | pool)} 个"
              f"（config {len(cfg_allow)} ∪ 台账 {len(ledger)} ∪ 可投放 {len(pool)}）")
        print(f"joined（任一账号在）= {len(joined)}；其中可投放 {len(pool)}、"
              f"被 sync 排掉 {len(joined) - len(pool)}")
        for k, v in src_cnt.items():
            print(f"   {_LABEL.get(k, k)}: {v}")
        print()

        shown = 0
        for gid, name, _j, src, members, _jat, jerr in rows:
            src = str(src or "")
            if src == JOIN_SOURCE_SYNC and not show_all:
                continue
            shown += 1
            alive, tot = surv.get(str(gid), (0, 0))
            rate = f"{alive}/{tot}" if tot else "—"
            marks = []
            if gid in cfg_allow:
                marks.append("白名单")
            if gid in pool:
                marks.append("投放")
            if jerr:
                marks.append(f"join_err:{str(jerr)[:20]}")
            print(f"  {gid:>20}  {str(name or '(无名)')[:22]:<22} "
                  f"{_LABEL.get(src, src)[:2]:<4} 人{members or 0:>7}  存活 {rate:>7}"
                  f"  {' '.join(marks)}")
        print(f"\n共列出 {shown} 个" + ("" if show_all else "（加 --all 看被 sync 排掉的）"))

        # 只发过一个版块、且存活 0 的 —— 最像"发错地方"的候选
        dead = [(g, n) for g, n, _j, s, _m, _ja, _e in rows
                if str(s or "") != JOIN_SOURCE_SYNC
                and surv.get(str(g), (0, 0))[1] >= 3
                and surv.get(str(g), (0, 0))[0] == 0]
        if dead:
            print(f"\n💀 存活率 0%（发过 ≥3 条）的频道 {len(dead)} 个 —— 可考虑降级：")
            for g, n in dead:
                print(f"   --sync {g}    # {n}")
    finally:
        store.close()


if __name__ == "__main__":
    main()
