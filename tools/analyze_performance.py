"""高阅读复盘 —— 把真实阅读数据聚合成可执行的标题/结构结论。

数据来源（全部只读）：
  1. `data/memory.db`
     - `read_snapshots`：mp 后台已发表文章的累计阅读（按 msg_id 去重，取最新快照）
     - `examples`：redian 同行高阅读资源稿标题
  2. `data/gzhzdfw.db`
     - `rewrite_tasks`：本项目最近成稿，用来体检"标题是不是把资源名丢了"

用法：
    python tools/analyze_performance.py
    python tools/analyze_performance.py --md doc/高阅读分析-2026-10-27.md
    python tools/analyze_performance.py --days 120 --tasks 300
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import statistics
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline import titlecraft  # noqa: E402

#: 渠道映射与 `publishers/mp_stats.py` 保持同一份权威来源（微信后台前端
#: `mass_all.2432f04b.js` 的 `broadcastTags`）。7 个合法值，没有 3 / 8。
#: ★ 2026-11-19 修正：旧表把 7 当「公众号主页」、4/5 当「搜一搜A/B」、还臆造 3/8，
#:   导致「主页占 90% 流量」的错误结论。实测号 2：src7(搜一搜)=24795 是绝对主力。
CHANNELS = {
    0: "公众号消息", 1: "聊天", 2: "朋友圈", 4: "公众号主页",
    5: "其它", 6: "推荐", 7: "搜一搜",
}
ENTRY = titlecraft.ENTRY_RE
BRACKET = titlecraft.BRACKET_RE
EDITORIAL = titlecraft.EDITORIAL_RE
DATE_PREFIX = re.compile(r"^\s*\d{1,2}[月.\-]\d{1,2}")


def _ro(path: Path) -> sqlite3.Connection | None:
    if not path.exists():
        return None
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    return c


def _memory_db() -> Path:
    from pipeline.memory import memory_path

    return memory_path()


def _task_db() -> Path:
    from config.settings import settings

    return Path(settings.db_path)


# ---------------------------------------------------------------- 数据
def load_articles(days: int) -> list[dict]:
    """已发表文章：按 msg_id 去重，取**最新快照**的累计阅读与渠道明细。"""
    c = _ro(_memory_db())
    if c is None:
        return []
    rows = c.execute("""
        SELECT account_id, msg_id, item_idx, title, snap_date, total_reads,
               channels, ref_date
        FROM read_snapshots
        WHERE snap_date >= date('now', 'localtime', ?)
    """, (f"-{int(days)} day",)).fetchall()
    c.close()
    best: dict[tuple, dict] = {}
    for r in rows:
        key = (int(r["account_id"] or 0), str(r["msg_id"] or ""),
               int(r["item_idx"] or 1))
        cur = best.get(key)
        # 累计阅读只会增长；同一天有多条时取更大的那条
        if (cur is None or str(r["snap_date"]) > cur["snap"]
                or (str(r["snap_date"]) == cur["snap"] and int(r["total_reads"] or 0) > cur["reads"])):
            try:
                ch = json.loads(r["channels"] or "{}")
            except Exception:  # noqa: BLE001
                ch = {}
            best[key] = {
                "account_id": key[0],
                "title": str(r["title"] or ""),
                "reads": int(r["total_reads"] or 0),
                "channels": {int(k): int(v) for k, v in ch.items()},
                "ref_date": str(r["ref_date"] or ""),
                "snap": str(r["snap_date"] or ""),
            }
    out = list(best.values())
    out.sort(key=lambda x: -x["reads"])
    return out


def load_peers(limit: int = 20) -> list[dict]:
    c = _ro(_memory_db())
    if c is None:
        return []
    rows = c.execute(
        "SELECT title, read_num, category FROM examples ORDER BY read_num DESC LIMIT ?",
        (int(limit),)).fetchall()
    c.close()
    return [dict(r) for r in rows]


def load_tasks(limit: int) -> list[dict]:
    c = _ro(_task_db())
    if c is None:
        return []
    rows = c.execute("""
        SELECT id, src_title, new_title, account_id, word_count, image_count,
               status, orig_score, flavor_score
        FROM rewrite_tasks
        WHERE new_title <> ''
          AND COALESCE(kind, 'resource') = 'resource'
          AND status NOT IN ('failed', 'dup')
        ORDER BY id DESC LIMIT ?
    """, (int(limit),)).fetchall()
    c.close()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- 统计
def _med(vals: list[int]) -> float:
    return float(statistics.median(vals)) if vals else 0.0


def feature_table(arts: list[dict]) -> list[dict]:
    """标题特征 × 阅读表现。样本 <5 的组不展示提升倍数。"""
    feats = {
        "含动作词(入口/直达/附链接/自取)": lambda t: bool(ENTRY.search(t)),
        "带【】方括号标签": lambda t: bool(BRACKET.search(t)),
        "纯评测式(值不值得/怎么用/适合谁)": lambda t: bool(EDITORIAL.search(t)),
        "带日期前缀": lambda t: bool(DATE_PREFIX.match(t)),
        "标题 ≤20 字": lambda t: len(t) <= 20,
        "标题 21-30 字": lambda t: 21 <= len(t) <= 30,
    }
    out = []
    for name, fn in feats.items():
        yes = [a["reads"] for a in arts if fn(a["title"])]
        no = [a["reads"] for a in arts if not fn(a["title"])]
        lift = (_med(yes) / _med(no)) if yes and no and _med(no) > 0 else 0.0
        out.append({"name": name, "yes_n": len(yes), "yes_med": _med(yes),
                    "no_n": len(no), "no_med": _med(no), "lift": lift})
    return out


def top_coverage(arts: list[dict], n: int = 50) -> dict:
    """高阅读 TopN 的标题特征覆盖率 —— 比"中位阅读提升"更直观。"""
    top = arts[:n]
    m = len(top) or 1
    return {
        "n": len(top),
        "entry": sum(1 for a in top if ENTRY.search(a["title"])),
        "bracket": sum(1 for a in top if BRACKET.search(a["title"])),
        "editorial": sum(1 for a in top if EDITORIAL.search(a["title"])),
        "date": sum(1 for a in top if DATE_PREFIX.match(a["title"])),
        "len_med": _med([len(a["title"]) for a in top]),
        "entry_pct": 100.0 * sum(1 for a in top if ENTRY.search(a["title"])) / m,
        "editorial_pct": 100.0 * sum(1 for a in top if EDITORIAL.search(a["title"])) / m,
    }


def account_patterns(arts: list[dict]) -> list[dict]:
    """分账号找"本号内部成立"的标题规律，避免不同账号的受众差异互相干扰。"""
    feats = [
        ("含动作词", lambda t: bool(ENTRY.search(t))),
        ("带【】标签", lambda t: bool(BRACKET.search(t))),
        ("带日期前缀", lambda t: bool(DATE_PREFIX.match(t))),
        ("标题 21-30 字", lambda t: 21 <= len(t) <= 30),
    ]
    by = defaultdict(list)
    for a in arts:
        by[a["account_id"]].append(a)
    out = []
    for aid, items in sorted(by.items()):
        if len(items) < 10:
            continue
        for name, fn in feats:
            yes = [a["reads"] for a in items if fn(a["title"])]
            no = [a["reads"] for a in items if not fn(a["title"])]
            if len(yes) < 5 or len(no) < 5:
                continue
            ym, nm = _med(yes), _med(no)
            if nm > 0 and ym / nm >= 1.5:
                out.append({"account_id": aid, "name": name, "yes_n": len(yes),
                            "yes_med": ym, "no_n": len(no), "no_med": nm,
                            "lift": ym / nm})
    return out


def account_table(arts: list[dict]) -> list[dict]:
    by = defaultdict(list)
    for a in arts:
        by[a["account_id"]].append(a)
    rows = []
    for aid, items in sorted(by.items()):
        items.sort(key=lambda x: -x["reads"])
        rows.append({
            "account_id": aid, "n": len(items), "med": _med([x["reads"] for x in items]),
            "max": items[0]["reads"] if items else 0,
            "top": items[0]["title"] if items else "",
        })
    return rows


def channel_table(arts: list[dict]) -> list[dict]:
    tot: dict[int, int] = defaultdict(int)
    for a in arts:
        for k, v in a["channels"].items():
            tot[int(k)] += int(v)
    s = sum(tot.values()) or 1
    return [{"src": CHANNELS.get(k, str(k)), "reads": v,
             "pct": 100.0 * v / s}
            for k, v in sorted(tot.items(), key=lambda kv: -kv[1])]


def title_health(tasks: list[dict]) -> dict:
    """最近成稿的标题体检：资源名/动作词覆盖率。"""
    n = core_ok = entry_ok = long_ok = 0
    bad: list[tuple[str, str, list[str]]] = []
    for t in tasks:
        src = t["src_title"] or ""
        title = t["new_title"] or ""
        if not title:
            continue
        n += 1
        core = titlecraft.resource_name(src)
        has_core = titlecraft.core_present(title, core) if core else True
        core_ok += has_core
        entry_ok += bool(ENTRY.search(title))
        long_ok += len(title) <= titlecraft.MAX_CHARS
        issues = titlecraft.audit(title, src, None, require_entry=True)
        if issues and len(bad) < 12:
            bad.append((title, src, issues))
    return {
        "n": n,
        "core_pct": 100.0 * core_ok / n if n else 0.0,
        "entry_pct": 100.0 * entry_ok / n if n else 0.0,
        "len_pct": 100.0 * long_ok / n if n else 0.0,
        "bad": bad,
    }


# ---------------------------------------------------------------- 输出
def render_md(arts: list[dict], peers: list[dict], tasks: list[dict],
              days: int) -> str:
    lines = [
        f"# 高阅读复盘（最近 {days} 天）",
        "",
        "> 自动生成：`python tools/analyze_performance.py`。",
        "> 数据：mp 后台已发表阅读（按 msg_id 去重）+ redian 同行高阅读标题 + 本项目成稿。",
        "",
        "## 一、流量从哪来",
        "",
        "| 渠道 | 阅读 | 占比 |",
        "|---|---:|---:|",
    ]
    for r in channel_table(arts):
        lines.append(f"| {r['src']} | {r['reads']:,} | {r['pct']:.1f}% |")

    lines += ["", "## 二、分账号表现", "",
              "| 账号 | 篇数 | 阅读中位 | 最高 | 最高阅读标题 |",
              "|---:|---:|---:|---:|---|"]
    for r in account_table(arts):
        lines.append(f"| {r['account_id']} | {r['n']} | {r['med']:.0f} | "
                     f"{r['max']} | {r['top'][:34]} |")

    top15 = top_coverage(arts, 15)
    top50 = top_coverage(arts, 50)
    lines += ["", "## 三、标题特征与阅读（全部账号）", "",
              "### 高阅读标题的长相", "",
              "| 指标 | Top15 | Top50 |", "|---|---:|---:|",
              f"| 含动作词(入口/直达/附链接/自取) | {top15['entry']}/{top15['n']} "
              f"({top15['entry_pct']:.0f}%) | {top50['entry']}/{top50['n']} "
              f"({top50['entry_pct']:.0f}%) |",
              f"| 带【】方括号标签 | {top15['bracket']} | {top50['bracket']} |",
              f"| 带日期前缀 | {top15['date']} | {top50['date']} |",
              f"| **纯评测式**(值不值得/怎么用/适合谁) | {top15['editorial']} | "
              f"{top50['editorial']} |",
              f"| 标题长度中位 | {top15['len_med']:.0f} 字 | "
              f"{top50['len_med']:.0f} 字 |",
              "",
              "> 结论：越靠前的标题越集中地使用「资源名 + 动作词」；"
              "**高阅读里没有一篇是「值不值得/怎么用」这种认不出资源的评测标题**。", "",
              "### 全账号特征对比（会被账号受众差异干扰，只作参考）", "",
              "| 特征 | 有此特征 篇数/中位 | 无此特征 篇数/中位 | 提升 |",
              "|---|---:|---:|---:|"]
    for r in feature_table(arts):
        lift = f"{r['lift']:.1f}×" if r["yes_n"] >= 5 and r["no_n"] >= 5 and r["lift"] else "—"
        lines.append(f"| {r['name']} | {r['yes_n']} / {r['yes_med']:.0f} | "
                     f"{r['no_n']} / {r['no_med']:.0f} | {lift} |")

    pats = account_patterns(arts)
    if pats:
        lines += ["", "### 分账号成立的规律（本号内部对比，更可信）", "",
                  "| 账号 | 特征 | 有此 篇数/中位 | 无此 篇数/中位 | 提升 |",
                  "|---:|---|---:|---:|---:|"]
        for r in pats:
            lines.append(f"| {r['account_id']} | {r['name']} | {r['yes_n']} / "
                         f"{r['yes_med']:.0f} | {r['no_n']} / {r['no_med']:.0f} | "
                         f"{r['lift']:.1f}× |")

    lines += ["", "## 四、本号高阅读 Top 15", "",
              "| 阅读 | 账号 | 标题 |", "|---:|---:|---|"]
    for a in sorted(arts, key=lambda x: -x["reads"])[:15]:
        lines.append(f"| {a['reads']} | {a['account_id']} | {a['title'][:44]} |")

    if peers:
        lines += ["", "## 五、同行高阅读资源稿标题（redian）", "",
                  "| 阅读 | 类目 | 标题 |", "|---:|---|---|"]
        for p in peers[:15]:
            lines.append(f"| {int(p.get('read_num') or 0)} | {p.get('category') or ''} "
                         f"| {str(p.get('title') or '')[:44]} |")

    h = title_health(tasks)
    lines += ["", "## 六、当前成稿标题体检", "",
              f"最近 {h['n']} 条资源稿成稿：",
              "",
              f"- 含资源名：**{h['core_pct']:.0f}%**",
              f"- 含动作词（入口/直达/附链接/自取）：**{h['entry_pct']:.0f}%**",
              f"- 长度 ≤{titlecraft.MAX_CHARS} 字：**{h['len_pct']:.0f}%**",
              ""]
    if h["bad"]:
        lines.append("典型问题（标题 / 源标题 / 问题）：")
        lines.append("")
        for title, src, issues in h["bad"]:
            lines.append(f"- 「{title[:40]}」 ← 「{src[:34]}」：{'；'.join(issues)}")
        lines.append("")

    lines += ["## 七、结论（引擎已落地）", "",
              "1. **标题必须保留资源名 + 动作词**：公域流量（搜一搜 + 推荐）占绝大多数，"
              "认不出资源就没法被搜到、也没人点。"
              "`pipeline/titlecraft.py` 会在出稿后做确定性修补，并把本号规律注入 prompt。",
              "2. **同资源名不算撞车**：对标/跨平台撞车检查先剔除资源名再比，"
              "避免系统逼模型改掉最有搜索价值的词。",
              "3. **盘名必须和链接一致**：换链后按真实域名重写「夸克/百度/迅雷」，"
              "同一条链接全篇只留一处（`link_swap.normalize_labels`）。",
              "4. **封面不能再丢**：浏览器兜底建稿原先不认 `cover_url`，"
              "现在建稿后会回写并复查（`mp_draft._ensure_cover_after_create`）。",
              "5. **正文长度暂不硬改**：同行资源稿中位约 251 字、0 个 H2；"
              "我们约 900 字、3-4 个 H2。长度对完读率的影响需要 A/B，"
              "可先用 `EXPAND_MIN_CHARS` / `EXPAND_MAX_CHARS` 调，不在这轮拍脑袋改默认。",
              ""]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=120)
    ap.add_argument("--tasks", type=int, default=300)
    ap.add_argument("--md", default="", help="把报告写到这个 Markdown 文件")
    a = ap.parse_args()

    arts = load_articles(a.days)
    peers = load_peers(20)
    tasks = load_tasks(a.tasks)
    if not arts:
        print("没有阅读快照。先跑 `python main.py stats --import`。")
        return 1

    md = render_md(arts, peers, tasks, a.days)
    if a.md:
        p = Path(a.md)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(md, encoding="utf-8")
        print(f"已写入 {p}")
    else:
        print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
