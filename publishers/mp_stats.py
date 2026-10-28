"""已发表文章的真实阅读数据（mp 后台「内容分析」）。

2026-10-26 打通：
    GET /misc/appmsganalysis?action=get_article_list
        &begin_timestamp=<ms>&end_timestamp=<ms>
        &article_source=<0..7>&offset=0&count=50
返回 `article_list[]`，每条含：
    msg_id / item_idx / title / ref_date / total_read_uv / read_uv_ratio
`article_source` 是阅读渠道（0 公众号消息、1 聊天、2 朋友圈、4/5 搜一搜、6 推荐、7 主页…）。
同一篇文章会在多个渠道各出现一次，**总阅读 = 各渠道 total_read_uv 之和**。

这是「本号数据 → 记忆系统」的采集入口：`main.py stats --import` 会把阅读数
写进 `pipeline/memory.py` 的 outcomes 表，随后自动生成 own_ 特征。
"""
from __future__ import annotations

import json
import time
from collections import defaultdict
from datetime import date, timedelta

from core.log import log as _log
from publishers.mp_session import (MP, MPAccount, _safe_json, fetch_root_token,
                                   session_from)

STATS_URL = MP + "/misc/appmsganalysis"
CHANNELS = {
    0: "公众号消息", 1: "聊天", 2: "朋友圈", 3: "其它", 4: "搜一搜A",
    5: "搜一搜B", 6: "推荐", 7: "公众号主页", 8: "其它",
}


def fetch_article_stats(acct: MPAccount, days: int = 30,
                        count: int = 50) -> list[dict]:
    """拉取最近 N 天已发表文章的阅读数，按文章聚合所有渠道。"""
    # ★ 接口要的是**秒**，而且 begin/end 必须按“天”对齐（和后台日期选择器一致）。
    #   传毫秒或 now-N 天的任意时刻会随机返回 ret=-2（实测 14~45 天全失败）。
    import datetime
    today = datetime.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    end_s = int(today.timestamp())
    start_s = end_s - int(days) * 86400
    s = session_from(acct)
    token = fetch_root_token(s) or acct.token
    if token:
        acct.token = token
    agg: dict[tuple, dict] = defaultdict(
        lambda: {"channels": defaultdict(int), "total": 0})
    for src in range(0, 8):
        offset = 0
        for _page in range(20):          # 防御性上限，避免接口异常时死循环
            try:
                r = s.get(STATS_URL, params={
                    "action": "get_article_list",
                    "begin_timestamp": start_s, "end_timestamp": end_s,
                    "article_source": str(src), "offset": str(offset),
                    "count": str(count), "token": token, "lang": "zh_CN",
                }, timeout=30)
                j = _safe_json(r.text) or {}
            except Exception as e:  # noqa: BLE001
                _log(f"  ! 阅读数据 source={src} 请求失败: {e}")
                break
            items = j.get("article_list") or []
            for it in items:
                key = (it.get("msg_id"), it.get("item_idx") or 1)
                row = agg[key]
                row["msg_id"] = it.get("msg_id")
                row["item_idx"] = it.get("item_idx") or 1
                row["title"] = it.get("title") or ""
                row["ref_date"] = it.get("ref_date") or ""
                n = int(it.get("total_read_uv") or 0)
                row["channels"][src] += n
                row["total"] += n
            nxt = int(j.get("next_offset") or 0)
            if not items or nxt <= offset:
                break
            offset = nxt
    out = []
    for row in agg.values():
        row["channels"] = dict(sorted(row["channels"].items()))
        out.append(row)
    out.sort(key=lambda x: (-x["total"], x["ref_date"]))
    return out


def channel_summary(rows: list[dict]) -> dict[int, int]:
    """各渠道总阅读（用于判断流量主要来自订阅消息还是推荐/搜索）。"""
    out: dict[int, int] = defaultdict(int)
    for r in rows:
        for src, n in r["channels"].items():
            out[int(src)] += int(n)
    return dict(sorted(out.items(), key=lambda kv: -kv[1]))


def mark_imported(articles: int = 0, matched: int = 0,
                  history: int = 0, written: int = 0) -> None:
    """记录"今天已导入"，避免 cron 同一天重复拉 40 次接口。"""
    from pathlib import Path

    state = Path(__file__).resolve().parent.parent / "data" / "mp_stats_state.json"
    try:
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps({"last_import": time.time(),
                                     "articles": articles, "matched": matched,
                                     "history": history, "written": written},
                                    ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def import_stats(days: int = 30) -> dict:
    """采集所有在用号的阅读数据，匹配到本项目草稿后写入记忆。

    匹配不到的历史文章用负 task_id 入库 —— 仍然能学"这个号的类目/题材表现"，
    只是没有资源身份（res_key）。
    """
    from core import db
    from pipeline import memory
    from publishers import mp_store
    from sources.redian_source import norm_title

    out: list[dict] = []
    matched = history = articles = 0
    snap_date = date.today().isoformat()
    snaps: list[tuple] = []
    for acct in mp_store.list_enabled():
        rows = fetch_article_stats(acct, days=days)
        articles += len(rows)
        for r in rows:
            if r.get("msg_id"):
                snaps.append((snap_date, acct.id, int(r["msg_id"]), int(r["item_idx"]),
                              r["title"], r["ref_date"], int(r["total"]),
                              json.dumps(r["channels"], ensure_ascii=False), time.time()))
        by_title = {}
        for t in db.list_tasks(5000, account_id=acct.id, status="drafted"):
            by_title[norm_title(t["new_title"] or "")] = t
        for r in rows:
            t = by_title.get(norm_title(r["title"]))
            cat = memory.features(r["title"])["category"]
            if t:
                matched += 1
                out.append({"task_id": t["id"], "account_id": acct.id,
                            "title": r["title"], "read_num": r["total"],
                            "res_key": t["res_key"] or "", "category": cat})
            else:
                history += 1
                mid = int(r.get("msg_id") or 0)
                tid = -(mid * 10 + acct.id) if mid else -(
                    abs(hash(r["title"])) % 10 ** 12 + acct.id)
                out.append({"task_id": tid, "account_id": acct.id,
                            "title": r["title"], "read_num": r["total"],
                            "res_key": "", "category": cat})
    n = memory.record_outcomes(out) if out else 0
    if snaps:
        try:
            with memory._conn() as c:
                c.executemany(
                    "INSERT OR REPLACE INTO read_snapshots"
                    "(snap_date,account_id,msg_id,item_idx,title,ref_date,"
                    "total_reads,channels,ts) VALUES (?,?,?,?,?,?,?,?,?)", snaps)
                c.commit()
        except Exception as e:  # noqa: BLE001 - 快照失败不影响主流程
            _log(f"  ! 阅读快照写入失败: {e}")
    mark_imported(articles=articles, matched=matched, history=history, written=n)
    return {"articles": articles, "matched": matched, "history": history,
            "written": n}


def maybe_import(days: int = 30, max_age_h: float = 20.0) -> dict | None:
    """cron 每天调一次：距上次导入超过 max_age_h 才跑。"""
    import json
    from pathlib import Path

    state = Path(__file__).resolve().parent.parent / "data" / "mp_stats_state.json"
    try:
        last = float(json.loads(state.read_text(encoding="utf-8")).get("last_import") or 0)
    except Exception:  # noqa: BLE001
        last = 0.0
    if time.time() - last < max_age_h * 3600:
        return None
    return import_stats(days=days)


def save_snapshots(data: dict[int, list[dict]]) -> int:
    """把一次采集结果写成当天快照（同一天重复写会覆盖）。"""
    from pipeline import memory

    snap_date = date.today().isoformat()
    snaps = []
    for aid, rows in data.items():
        for r in rows:
            if not r.get("msg_id"):
                continue
            snaps.append((snap_date, int(aid), int(r["msg_id"]), int(r["item_idx"]),
                          r["title"], r["ref_date"], int(r["total"]),
                          json.dumps(r["channels"], ensure_ascii=False), time.time()))
    if snaps:
        try:
            with memory._conn() as c:
                c.executemany(
                    "INSERT OR REPLACE INTO read_snapshots"
                    "(snap_date,account_id,msg_id,item_idx,title,ref_date,"
                    "total_reads,channels,ts) VALUES (?,?,?,?,?,?,?,?,?)", snaps)
                c.commit()
        except Exception as e:  # noqa: BLE001
            _log(f"  ! 阅读快照写入失败: {e}")
    return len(snaps)


def trend(days: int = 14) -> dict:
    """从每日快照算"新增阅读"（今天累计 - 上次累计），用于看增长/衰减。"""
    from pipeline import memory

    cut = (date.today() - timedelta(days=max(1, days) - 1)).isoformat()
    with memory._conn() as c:
        rows = list(c.execute(
            "SELECT snap_date,account_id,msg_id,item_idx,title,total_reads "
            "FROM read_snapshots WHERE snap_date>=? "
            "ORDER BY account_id,msg_id,item_idx,snap_date", (cut,)))
    grouped: dict[tuple, list] = defaultdict(list)
    for r in rows:
        grouped[(r["account_id"], r["msg_id"], r["item_idx"])].append(r)

    daily: dict[int, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    gain: dict[tuple, dict] = {}
    for (aid, mid, idx), items in grouped.items():
        prev = 0
        for r in items:
            total = int(r["total_reads"] or 0)
            delta = max(0, total - prev)
            if delta:
                daily[aid][r["snap_date"]] += delta
                g = gain.setdefault((aid, r["title"]),
                                    {"account_id": aid, "title": r["title"],
                                     "gain": 0, "total": total})
                g["gain"] += delta
                g["total"] = max(g["total"], total)
            prev = max(prev, total)
    top = sorted(gain.values(), key=lambda x: -x["gain"])[:10]
    return {"daily": {k: dict(sorted(v.items())) for k, v in daily.items()},
            "gainers": top}
