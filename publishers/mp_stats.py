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
import re
import time
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

from core.log import log as _log
from publishers.mp_session import MP, MPAccount, _safe_json, fetch_root_token, session_from

STATS_URL = MP + "/misc/appmsganalysis"

#: `article_source` 的真实语义 —— 取自微信后台自己的前端代码
#: `statistics/mass_all/mass_all.2432f04b.js` 的 `broadcastTags`
#: （该页发起 `?action=get_article_list&article_source=this.broadcastSelect`，
#:  `broadcastSelect` 就是这张表的 value）。7 个合法值，**没有 3 / 8**。
#:   {label:"全部",value:K}   # K=9999(daily_v2)/99999999(旧版)，不是 3 或 8
#:   {label:"公众号消息",value:0} {label:"推荐",value:6} {label:"聊天",value:1}
#:   {label:"朋友圈",value:2} {label:"公众号主页",value:4}
#:   {label:"搜一搜",value:7} {label:"其它",value:5}
#:
#: ★ 2026-11-19 修正：旧表把 7 标成「公众号主页」、4/5 标成「搜一搜A/B」、还
#:   臆造了 3/8 两个不存在的值，导致所有渠道结论都错。实测号 2：src7=24795
#:   （景甜文 15241 靠搜一搜）、src6=2129（推荐）、src4=216（主页）；
#:   号 15 那 1260 阅读也是 src7=搜一搜，不是推荐池。
CHANNELS = {
    0: "公众号消息", 1: "聊天", 2: "朋友圈", 4: "公众号主页",
    5: "其它", 6: "推荐", 7: "搜一搜",
}
#: 只拉这 7 个真实值。旧代码 `range(0, 8)` 里 3 和 8 是空的，白打两次请求。
CHANNEL_SOURCES = (0, 1, 2, 4, 5, 6, 7)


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
    for src in CHANNEL_SOURCES:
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


_FRIEND_RE = re.compile(r"total_friend_cnt\s*[:=]\s*['\"]?(\d+)")


def fetch_friend_count(acct: MPAccount, s=None, token: str = "") -> int | None:
    """拉本号当前粉丝数（后台首页 `total_friend_cnt`）。

    粉丝量是"有没有推荐资格"的直接证据：0-2 粉的号无论标题怎么写都进不了
    推荐池和搜一搜。写进快照后，复盘时才能把"阅读低"和"当时只有 1 个粉丝"
    摆在一起看，避免再得出"换标题就能救"的错误结论。
    失败返回 None（不写库，避免用 0 冒充真实数据）。
    """
    try:
        if s is None:
            s = session_from(acct)
        tok = token or fetch_root_token(s) or acct.token
        r = s.get(MP + "/cgi-bin/home",
                  params={"t": "home/index", "lang": "zh_CN", "token": tok},
                  timeout=20)
        m = _FRIEND_RE.search(r.text or "")
        return int(m.group(1)) if m else None
    except Exception as e:  # noqa: BLE001
        _log(f"  ! 粉丝数拉取失败: {e}")
        return None


def channel_summary(rows: list[dict]) -> dict[int, int]:
    """各渠道总阅读（用于判断流量主要来自订阅消息还是推荐/搜索）。"""
    out: dict[int, int] = defaultdict(int)
    for r in rows:
        for src, n in r["channels"].items():
            out[int(src)] += int(n)
    return dict(sorted(out.items(), key=lambda kv: -kv[1]))


# ---------------------------------------------------------------------------
# 互动数据（点赞 / 在看 / 分享 / 留言）+ 单篇每日阅读序列
#
# ★ 2026-11-23 实测确认（号1，msg 2247483713_1，125KB HTML）：
#   这四项**没有 JSON 接口**，只在单篇详情页 `action=detailpage` 的 SSR HTML 里。
#   页面结构（`window.wx.cgiData` 是**JS 对象字面量**，key 不带引号，
#   但每个值都是严格 JSON，所以按 `名字:` 定位 + 括号配平 + json.loads 即可）：
#
#     window.wx.cgiData = {
#       trendSource: '', trendBroadcastVal: '', needScrollPart: '',
#       articleData:          { "title":.., "article_data_new": {
#                                 "like_cnt":1, "zaikan_cnt":0, "comment_cnt":0,
#                                 "share_uv":8, "read_uv":105, "collection_uv":3,
#                                 "follow_after_read_uv":2, "praise_money":0,
#                                 "avg_article_read_time":38,
#                                 "finished_read_pv_ratio":0.733 }, ... },
#       articleSummaryData:   { "list": [ {"ref_date":"2026-10-23",
#                                 "scene":9999,"read_user":20,"share_user":4}, ... ] },
#       detailData:           { "ages":[..], "genders":[..], "regions":[..] },
#     }
#
#   注意：列表接口的 total_read_uv 与详情页的 read_uv 口径不完全一致
#   （前者是各渠道 UV 之和，后者是详情页单篇口径），所以两套数都存，不互相覆盖。
#
#   `articleSummaryData.list` 是**单篇的每日阅读/分享序列**（scene 9999=全部渠道），
#   一次请求就能拿到整条衰减曲线，不用再按天反复采样。
# ---------------------------------------------------------------------------

#: 一个 JSON 值块的最大扫描长度，防止异常页面把内存吃满
_MAX_JSON_CHARS = 400_000

#: 解析失败时必须显式返回 None 的字段（0 是合法真实值，不能用来表示"没采到"）
INTERACTION_FIELDS = ("like", "zaikan", "share", "comment")


def _json_block_after(html: str, name: str):
    """抠出 `name:` 后面那个配平的 `{...}` / `[...]`，并 json.loads 成对象。

    微信的 cgiData 是 JS 对象字面量（key 无引号），整体不是合法 JSON；
    但它的**每个值**都是严格 JSON，所以按名字定位后单独解析。
    """
    if not html:
        return None
    m = re.search(r"\b" + re.escape(name) + r"\s*:\s*", html)
    if not m:
        return None
    start = m.end()
    if start >= len(html) or html[start] not in "{[":
        return None
    opener = html[start]
    closer = "}" if opener == "{" else "]"
    depth = 0
    in_str = False
    quote = ""
    esc = False
    limit = min(len(html), start + _MAX_JSON_CHARS)
    for i in range(start, limit):
        ch = html[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == quote:
                in_str = False
            continue
        if ch in "\"'":
            in_str = True
            quote = ch
        elif ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(html[start:i + 1])
                except Exception:  # noqa: BLE001 - 结构变了就退化成 None
                    return None
    return None


def _int_or_none(v):
    """转 int；None/非数值返回 None（**绝不把缺失伪造为 0**）。"""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v)
    return None


def parse_interactions(html: str) -> dict:
    """从 detailpage 的 HTML 里抠出互动数据与单篇每日序列。

    返回：
        like / zaikan / share / comment：int 或 None（None = 没解析到，不是 0）
        read_uv / collection / follow_after_read / avg_read_time / finish_ratio
        daily：`[{"date": "2026-10-23", "scene": 9999, "read": 20, "share": 4}, ...]`
        raw：原始 articleData（存库备查，微信改结构时可离线重解析）
    """
    art = _json_block_after(html, "articleData") or {}
    new = art.get("article_data_new") or {}
    if not isinstance(new, dict):
        new = {}
    summary = _json_block_after(html, "articleSummaryData") or {}
    daily = []
    for it in (summary.get("list") or [])[:400]:
        if not isinstance(it, dict):
            continue
        daily.append({"date": it.get("ref_date") or "",
                      "scene": _int_or_none(it.get("scene")),
                      "read": _int_or_none(it.get("read_user")) or 0,
                      "share": _int_or_none(it.get("share_user")) or 0})
    ratio = new.get("finished_read_pv_ratio")
    return {
        "like": _int_or_none(new.get("like_cnt")),
        "zaikan": _int_or_none(new.get("zaikan_cnt")),
        "share": _int_or_none(new.get("share_uv")),
        "comment": _int_or_none(new.get("comment_cnt")),
        "read_uv": _int_or_none(new.get("read_uv")),
        "collection": _int_or_none(new.get("collection_uv")),
        "follow_after_read": _int_or_none(new.get("follow_after_read_uv")),
        "avg_read_time": _int_or_none(new.get("avg_article_read_time")),
        "finish_ratio": round(float(ratio), 4) if isinstance(ratio, (int, float)) else None,
        "daily": daily,
        "raw": art,
    }


def aggregate_daily(daily: list[dict]) -> dict[str, int]:
    """把单篇的 (日期, 渠道) 序列压成 {日期: 阅读数}（只算 scene=9999 的全部渠道）。

    scene=9999 是"全部渠道"的汇总行，和各来源行**重复计数**，所以只取它；
    没有 9999 时（老数据）才对所有来源求和。
    """
    total_rows = [d for d in daily if d.get("scene") == 9999]
    rows = total_rows or daily
    out: dict[str, int] = defaultdict(int)
    for d in rows:
        if d.get("date"):
            out[d["date"]] += int(d.get("read") or 0)
    return dict(sorted(out.items()))


def detailpage_url(msg_id: int, item_idx: int, ref_date: str, new_ver: bool = True) -> str:
    """单篇详情页 URL（参数取自后台前端 `mass_all.js` 的 detailUrl 拼装）。"""
    d = (ref_date or "").replace("/", "-")
    url = (f"{STATS_URL}?action=detailpage&msgid={int(msg_id)}_{int(item_idx)}"
           f"&publish_date={d}&type=int")
    return url + ("&pageVersion=1" if new_ver else "")


def fetch_article_interactions(acct: MPAccount, rows: list[dict],
                               limit: int = 0, min_interval: float = 2.0,
                               probe_path: str = "") -> dict[tuple, dict]:
    """逐篇拉互动数据（点赞/在看/分享/留言）。

    ⚠ 这个接口是 **SSR 页面**，比列表接口重得多，而且微信对 mp 后台有频控
    （`ret=200013`）。因此：
      * `limit` 限制本次最多拉多少篇（0=不限，但调用方一般只给最近几篇）；
      * 每篇之间 sleep `min_interval` 秒；
      * 一旦遇到频控/登录失效就**立即中止**，已拿到的照常返回。

    `probe_path` 非空时，把第一篇的原始 HTML 写到这个路径，用于校准解析器。

    返回 `{(msg_id, item_idx): parse_interactions() 的结果}`。
    """
    s = session_from(acct)
    token = fetch_root_token(s) or acct.token
    if token:
        acct.token = token
    out: dict[tuple, dict] = {}
    todo = [r for r in rows if r.get("msg_id")]
    if limit and limit > 0:
        todo = todo[:limit]
    for i, r in enumerate(todo):
        if i:
            time.sleep(max(0.0, min_interval))
        url = detailpage_url(int(r["msg_id"]), int(r.get("item_idx") or 1),
                             r.get("ref_date") or "")
        try:
            resp = s.get(url, params={"token": token, "lang": "zh_CN"}, timeout=30)
            html = resp.text or ""
        except Exception as e:  # noqa: BLE001
            _log(f"  ! 互动数据请求失败 {r.get('title', '')[:20]}: {e}")
            continue
        if i == 0 and probe_path:
            try:
                from pathlib import Path
                Path(probe_path).parent.mkdir(parents=True, exist_ok=True)
                Path(probe_path).write_text(html, encoding="utf-8")
                _log(f"  · 已保存 detailpage 原始 HTML → {probe_path}")
            except Exception as e:  # noqa: BLE001
                _log(f"  ! 保存探针文件失败: {e}")
        # 登录失效 / 频控：立刻停，别把剩下几十篇也打成无效请求
        if '"ret":200013' in html or '"ret":200003' in html or "请重新登录" in html:
            _log("  ! 互动数据采集中止：会话失效或被频控(200003/200013)")
            break
        res = parse_interactions(html)
        got = [k for k in INTERACTION_FIELDS if res.get(k) is not None]
        if got:
            out[(int(r["msg_id"]), int(r.get("item_idx") or 1))] = res
        else:
            _log(f"  · 未解析出互动字段 {r.get('title', '')[:20]} ({len(html)}B)")
    return out


def _state_path() -> Path:
    """状态文件跟 **数据目录** 走，而不是代码目录。

    ★ 2026-11-23 修正：旧实现用 `Path(__file__).parent.parent / "data"`，
      开发时恰好等于数据目录，看起来没问题；但打包成 exe 后 `__file__`
      指向 PyInstaller 的临时解压目录（每次启动都不同），状态文件写完就丢，
      表现为 cron **每天都判定"该导入了"**，白白多发 40 次接口请求。
      现在与 `pipeline.memory.memory_path()` 同口径：取 `settings.db_path` 的父目录。
    """
    from config.settings import settings

    return Path(settings.db_path).parent / "mp_stats_state.json"


def _read_state() -> dict:
    try:
        data = json.loads(_state_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - 没有状态文件就是"从没跑过"
        return {}


def _write_state(**fields) -> None:
    """合并写入状态（不覆盖其它键，阅读导入和互动采集各用各的键）。"""
    st = _read_state()
    st.update(fields)
    try:
        p = _state_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def mark_imported(articles: int = 0, matched: int = 0,
                  history: int = 0, written: int = 0) -> None:
    """记录"今天已导入"，避免 cron 同一天重复拉 40 次接口。"""
    _write_state(last_import=time.time(), articles=articles, matched=matched,
                 history=history, written=written)


def _backfill_ours_read(reads: list[tuple[int, int]]) -> int:
    """把已发表文章的真实阅读数回填到 `trend_watch.ours_read`。

    ★ 2026-11-25 修通：这条链路以前是断的。
      `import_stats` 把阅读数写进 `memory.outcomes`（用于记忆统计），
      但 `trend_watch.ours_read` **没有任何写入点** —— 全库 71 条 watch
      的 ours_read 恒为 0。于是「我们出过的稿子到底跑到多少」这个最关键的
      闭环数据一直是空的，任何"什么题材容易爆"的结论都无从验证。

    ★ 为什么用 `article_id` 而不是二次按标题匹配：`import_stats` 已经用
      `norm_title` 把后台标题匹配到了草稿，`outcomes.task_id` 与
      `rewrite_tasks.id` 实测 52/52 全部对得上；再从 task 拿 `article_id`
      与 `trend_watch.article_id` 对齐，是一条不会因标题改写而断的硬链路。

    reads: [(article_id, 该篇在某个号的阅读数), ...]
    返回更新了几行。读不到 trend_watch（旧库）时静默返回 0。
    """
    from core import db

    if not reads:
        return 0
    try:
        with db.connect() as c:
            n = 0
            for aid, total in reads:
                # 同一篇可能被多个号发过（不同号不同阅读），取最高 ——
                # 我们要回答的是"这个题材最好能跑到多少"，不是某个号的均值。
                # 只在**真的变高**时计数，否则每天导入都报"回填 N 条"是噪声。
                cur = c.execute(
                    "UPDATE trend_watch SET ours_read=? "
                    "WHERE article_id=? AND COALESCE(ours_read,0) < ?",
                    (int(total), int(aid), int(total)))
                n += cur.rowcount
            c.commit()
            return n
    except Exception as e:  # noqa: BLE001 - 回填失败不能拖垮阅读导入
        _log(f"  ! trend_watch 回填失败: {e}")
        return 0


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
    #: (article_id, 阅读数) —— 给 `_backfill_ours_read` 用。匹配草稿时顺手记，
    #: 不再二次按标题对齐（标题会被平台改写，article_id 不会）。
    reads: list[tuple[int, int]] = []
    #: 顺手把每号的列表结果带回去，让 `maybe_interactions` 复用 ——
    #: `fetch_article_stats` 每号要打 7 次渠道接口，13 个号就是 91 次。
    #: cron 里紧接着还要按同一份列表挑互动篇目，不复用就是白白翻倍请求量。
    rows_by_acct: dict[int, list[dict]] = {}
    for acct in mp_store.list_enabled():
        rows = fetch_article_stats(acct, days=days)
        rows_by_acct[acct.id] = rows
        articles += len(rows)
        friends = fetch_friend_count(acct)
        for r in rows:
            if r.get("msg_id"):
                snaps.append((snap_date, acct.id, int(r["msg_id"]), int(r["item_idx"]),
                              r["title"], r["ref_date"], int(r["total"]),
                              json.dumps(r["channels"], ensure_ascii=False),
                              friends, time.time()))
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
                if int(t["article_id"] or 0) > 0:
                    reads.append((int(t["article_id"]), int(r["total"])))
            else:
                history += 1
                mid = int(r.get("msg_id") or 0)
                tid = -(mid * 10 + acct.id) if mid else -(
                    abs(hash(r["title"])) % 10 ** 12 + acct.id)
                out.append({"task_id": tid, "account_id": acct.id,
                            "title": r["title"], "read_num": r["total"],
                            "res_key": "", "category": cat})
    n = memory.record_outcomes(out) if out else 0
    # ★ 顺手回填 trend_watch.ours_read（2026-11-25）：这条链路以前完全没有写入点，
    #   全库 71 条 watch 的 ours_read 恒为 0，闭环数据一直是空的。
    #   复用上面已匹配好的 article_id，不额外打接口、不再按标题二次对齐。
    ours = _backfill_ours_read(reads)
    if snaps:
        try:
            with memory._conn() as c:
                # 用 UPSERT 而不是 INSERT OR REPLACE：互动采集可能先于本函数跑，
                # REPLACE 会把已采到的 like_cnt 等列重置成 NULL（详见 _SNAP_UPSERT_READ）。
                c.executemany(_SNAP_UPSERT_READ, snaps)
                c.commit()
        except Exception as e:  # noqa: BLE001 - 快照失败不影响主流程
            _log(f"  ! 阅读快照写入失败: {e}")
    mark_imported(articles=articles, matched=matched, history=history, written=n)
    return {"articles": articles, "matched": matched, "history": history,
            "written": n, "trend_ours": ours, "rows": rows_by_acct}


def maybe_import(days: int = 30, max_age_h: float = 20.0) -> dict | None:
    """cron 每天调一次：距上次导入超过 max_age_h 才跑。"""
    try:
        last = float(_read_state().get("last_import") or 0)
    except Exception:  # noqa: BLE001
        last = 0.0
    if time.time() - last < max_age_h * 3600:
        return None
    return import_stats(days=days)


#: 快照写入用的 UPSERT 语句。
#:
#: ★ 必须用 `ON CONFLICT ... DO UPDATE` 而不是 `INSERT OR REPLACE`：
#:   REPLACE 的语义是"删掉旧行、再插一行新的"，**没出现在列清单里的列会被重置成
#:   默认值（NULL）**。阅读导入和互动采集是两次独立写入，谁后跑就把对方的数据抹掉。
#:   实测：先 `stats --interactions` 采到 like=5，再跑一次普通 `stats`（落快照不带互动）
#:   → like 变成 NULL，采集白做。ON CONFLICT 只更新显式列出的列，其它列原样保留。
#:
#: `total_friend_cnt` / 互动列用 COALESCE：新值是 NULL 表示"这次没拿到"，保留旧值；
#: 新值是 0 表示"真的是 0"，正常覆盖（0 不是 NULL）。粉丝数拉取失败时同理。
_SNAP_UPSERT_READ = (
    "INSERT INTO read_snapshots"
    "(snap_date,account_id,msg_id,item_idx,title,ref_date,"
    "total_reads,channels,total_friend_cnt,ts) "
    "VALUES (?,?,?,?,?,?,?,?,?,?) "
    "ON CONFLICT(snap_date,account_id,msg_id,item_idx) DO UPDATE SET "
    "title=excluded.title, ref_date=excluded.ref_date, "
    "total_reads=excluded.total_reads, channels=excluded.channels, "
    "total_friend_cnt=COALESCE(excluded.total_friend_cnt, total_friend_cnt), "
    "ts=excluded.ts")

_SNAP_UPSERT_WITH_INTERACTIONS = (
    "INSERT INTO read_snapshots"
    "(snap_date,account_id,msg_id,item_idx,title,ref_date,"
    "total_reads,channels,total_friend_cnt,ts,"
    "like_cnt,zaikan_cnt,share_cnt,comment_cnt,interaction_raw,daily_reads) "
    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
    "ON CONFLICT(snap_date,account_id,msg_id,item_idx) DO UPDATE SET "
    "title=excluded.title, ref_date=excluded.ref_date, "
    "total_reads=excluded.total_reads, channels=excluded.channels, "
    "total_friend_cnt=COALESCE(excluded.total_friend_cnt, total_friend_cnt), "
    "ts=excluded.ts, "
    "like_cnt=COALESCE(excluded.like_cnt, like_cnt), "
    "zaikan_cnt=COALESCE(excluded.zaikan_cnt, zaikan_cnt), "
    "share_cnt=COALESCE(excluded.share_cnt, share_cnt), "
    "comment_cnt=COALESCE(excluded.comment_cnt, comment_cnt), "
    "interaction_raw=COALESCE(excluded.interaction_raw, interaction_raw), "
    "daily_reads=COALESCE(excluded.daily_reads, daily_reads)")


def save_snapshots(data: dict[int, list[dict]],
                   friends: dict[int, int] | None = None,
                   interactions: dict[int, dict[tuple, dict]] | None = None) -> int:
    """把一次采集结果写成当天快照（同一天重复写会覆盖阅读列）。

    `friends` 是可选的 {账号id: 粉丝数}，由调用方（`main.py stats`）顺带传入，
    避免这里再为每个号多发一次 home 请求。

    `interactions` 是可选的 {账号id: {(msg_id, item_idx): parse_interactions()}}。
    **互动数缺失时写 NULL 而不是 0**：没采到和"真的是 0 个赞"是两回事。
    本批没带互动数据时，数据库里已有的互动列**原样保留**（见 `_SNAP_UPSERT_*`）。
    """
    from pipeline import memory

    snap_date = date.today().isoformat()
    friends = friends or {}
    interactions = interactions or {}
    snaps = []
    for aid, rows in data.items():
        fcnt = friends.get(int(aid))
        it_map = interactions.get(int(aid)) or {}
        for r in rows:
            if not r.get("msg_id"):
                continue
            key = (int(r["msg_id"]), int(r["item_idx"]))
            it = it_map.get(key) or {}
            raw = it.get("raw")
            daily = aggregate_daily(it.get("daily") or [])
            snaps.append((snap_date, int(aid), key[0], key[1],
                          r["title"], r["ref_date"], int(r["total"]),
                          json.dumps(r["channels"], ensure_ascii=False), fcnt,
                          time.time(),
                          it.get("like"), it.get("zaikan"), it.get("share"),
                          it.get("comment"),
                          json.dumps(raw, ensure_ascii=False) if raw else None,
                          json.dumps(daily, ensure_ascii=False) if daily else None))
    if snaps:
        try:
            with memory._conn() as c:
                c.executemany(_SNAP_UPSERT_WITH_INTERACTIONS, snaps)
                c.commit()
        except Exception as e:  # noqa: BLE001
            _log(f"  ! 阅读快照写入失败: {e}")
    return len(snaps)


def save_interactions(account_id: int,
                      items: dict[tuple, dict],
                      meta: dict[tuple, dict] | None = None) -> int:
    """把互动数据写进**当天已有的快照行**（不覆盖阅读数）。

    互动数据是单独一次采集（逐篇 detailpage），可能发生在阅读快照之后；
    所以用 UPDATE 而不是 INSERT OR REPLACE，避免把该行的 total_reads 覆盖成空。

    当天还没有该篇的快照行时（例如先跑 `stats --interactions` 再跑普通 stats），
    退化为只写互动列的 INSERT。此时用 `meta`（{(msg_id,item_idx): 文章行}）
    补上 title / ref_date —— 否则会写出一条 title 为空、阅读数为 0 的"幽灵行"，
    污染互动报表和标题规律统计。`total_reads` 写 **NULL**（不知道就是不知道，
    不能写 0 冒充"读数为零"）。
    """
    from pipeline import memory

    if not items:
        return 0
    snap_date = date.today().isoformat()
    meta = meta or {}
    n = 0
    try:
        with memory._conn() as c:
            for (mid, idx), it in items.items():
                raw = it.get("raw")
                raw_json = json.dumps(raw, ensure_ascii=False) if raw else None
                daily = aggregate_daily(it.get("daily") or [])
                daily_json = json.dumps(daily, ensure_ascii=False) if daily else None
                cur = c.execute(
                    "UPDATE read_snapshots SET like_cnt=?, zaikan_cnt=?, "
                    "share_cnt=?, comment_cnt=?, interaction_raw=?, daily_reads=? "
                    "WHERE snap_date=? AND account_id=? AND msg_id=? AND item_idx=?",
                    (it.get("like"), it.get("zaikan"), it.get("share"),
                     it.get("comment"), raw_json, daily_json,
                     snap_date, int(account_id), int(mid), int(idx)))
                if cur.rowcount == 0:
                    src = meta.get((int(mid), int(idx))) or {}
                    c.execute(
                        "INSERT INTO read_snapshots"
                        "(snap_date,account_id,msg_id,item_idx,title,ref_date,"
                        "total_reads,ts,like_cnt,zaikan_cnt,share_cnt,comment_cnt,"
                        "interaction_raw,daily_reads) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (snap_date, int(account_id), int(mid), int(idx),
                         src.get("title"), src.get("ref_date"), None, time.time(),
                         it.get("like"), it.get("zaikan"), it.get("share"),
                         it.get("comment"), raw_json, daily_json))
                n += 1
            c.commit()
    except Exception as e:  # noqa: BLE001
        _log(f"  ! 互动数据写入失败: {e}")
    return n


#: `interaction_raw` 里除四大互动外还有几个**内容质量**信号，
#: 它们不进"互动率"（不是用户主动行为），但决定"这篇到底有没有被读完"。
#: 用 SQLite 的 `json_extract` 直接从库里读，微信改了字段名只需改这张表。
_RAW_QUALITY_FIELDS = {
    "finished_read_pv_ratio": "finish_ratio",   # 完读率：最硬的"内容有没有干货"指标
    "collection_uv": "collection",              # 收藏：用户想留着以后用
    "follow_after_read_uv": "follow_after",     # 读完涨粉：内容值得关注
    "avg_article_read_time": "avg_read_time",   # 平均阅读秒数
}


def interaction_report(account_id: int = 0, days: int = 30) -> list[dict]:
    """按账号汇总最近的互动率（点赞+在看+分享+留言 相对 阅读）。

    只统计**采集到互动数**的快照（like_cnt 非 NULL），否则会把
    "没采到"混进分母，把互动率拉低成假数字。

    除互动率外还带出三个解读必需的上下文：
      * `finish_ratio` / `collection` / `follow_after` / `avg_read_time`：
        从 `interaction_raw` 直接 json_extract，不用重爬；
      * `friends`：当时粉丝数。**互动率必须配粉丝量看** —— 0–2 粉的号即使
        互动率 8%，绝对量也只有个位数，不能据此判断"内容好"。
    """
    from pipeline import memory

    cut = (date.today() - timedelta(days=max(1, days) - 1)).isoformat()
    quality = ", ".join(
        f"json_extract(interaction_raw,'$.article_data_new.{k}') AS {v}"
        for k, v in _RAW_QUALITY_FIELDS.items())
    # ★ 必须按篇去重：同一篇每天都会落一行快照，30 天窗口里最多 30 行。
    #   旧实现直接 SELECT 全部行 → 一篇文在报表里出现 26 次（实测），
    #   既让"排行"全是同一篇，又把互动率的分母算错。
    #   这里取**每篇最近一次采到互动数的快照**（阅读和互动来自同一行，口径一致）。
    sql = ("WITH ranked AS ("
           " SELECT account_id, title, total_reads, like_cnt, zaikan_cnt,"
           " share_cnt, comment_cnt, ref_date, total_friend_cnt, daily_reads, "
           f"{quality}, "
           " ROW_NUMBER() OVER (PARTITION BY account_id,msg_id,item_idx"
           "                    ORDER BY snap_date DESC) AS rn"
           " FROM read_snapshots WHERE snap_date>=? AND like_cnt IS NOT NULL")
    args: list = [cut]
    if account_id:
        sql += " AND account_id=?"
        args.append(int(account_id))
    sql += (") SELECT * FROM ranked WHERE rn=1 ORDER BY total_reads DESC")
    with memory._conn() as c:
        rows = list(c.execute(sql, tuple(args)))
    out = []
    for r in rows:
        if r["total_reads"] is None:
            continue          # 只知道互动、不知道阅读（先采互动后落阅读快照），算不出率
        reads = int(r["total_reads"] or 0)
        inter = sum(int(r[k] or 0) for k in
                    ("like_cnt", "zaikan_cnt", "share_cnt", "comment_cnt"))
        ratio = r["finish_ratio"]
        try:
            daily = json.loads(r["daily_reads"] or "{}")
        except Exception:  # noqa: BLE001 - 老行没有这列/结构变了就当没曲线
            daily = {}
        out.append({"account_id": int(r["account_id"]), "title": r["title"],
                    "ref_date": r["ref_date"], "reads": reads,
                    "like": int(r["like_cnt"] or 0),
                    "zaikan": int(r["zaikan_cnt"] or 0),
                    "share": int(r["share_cnt"] or 0),
                    "comment": int(r["comment_cnt"] or 0),
                    "interactions": inter,
                    "rate": round(inter / reads, 4) if reads else None,
                    "friends": (int(r["total_friend_cnt"])
                                if r["total_friend_cnt"] is not None else None),
                    "finish_ratio": round(float(ratio), 3)
                    if isinstance(ratio, (int, float)) else None,
                    "collection": r["collection"],
                    "follow_after": r["follow_after"],
                    "avg_read_time": r["avg_read_time"],
                    "daily": daily})
    return out


def decay_profile(account_id: int = 0, days: int = 30) -> dict:
    """汇总单篇每日阅读序列，回答"文章一般在第几天起量、第几天死"。

    只统计**采到 daily_reads** 的篇目（老行没有这列，不能用 0 冒充）。
    返回:
        `by_day`  : {第几天: 中位阅读}，第 0 天 = 发布当天
        `peak_day`: 峰值日的分布 {第几天: 篇数}
        `samples` : 参与统计的篇数
    """
    import statistics as _stats

    from pipeline import memory

    cut = (date.today() - timedelta(days=max(1, days) - 1)).isoformat()
    sql = ("WITH ranked AS ("
           " SELECT ref_date, daily_reads,"
           " ROW_NUMBER() OVER (PARTITION BY account_id,msg_id,item_idx"
           "                    ORDER BY snap_date DESC) AS rn"
           " FROM read_snapshots WHERE snap_date>=? AND daily_reads IS NOT NULL")
    args: list = [cut]
    if account_id:
        sql += " AND account_id=?"
        args.append(int(account_id))
    sql += ") SELECT * FROM ranked WHERE rn=1"
    with memory._conn() as c:
        rows = list(c.execute(sql, tuple(args)))

    by_day: dict[int, list[int]] = defaultdict(list)
    peaks: dict[int, int] = defaultdict(int)
    samples = 0
    for r in rows:
        try:
            daily = json.loads(r["daily_reads"] or "{}")
            base = date.fromisoformat((r["ref_date"] or "").replace("/", "-"))
        except Exception:  # noqa: BLE001
            continue
        series = {}
        for d, n in daily.items():
            try:
                series[(date.fromisoformat(d) - base).days] = int(n or 0)
            except Exception:  # noqa: BLE001
                continue
        if not series:
            continue
        samples += 1
        for offset, n in series.items():
            if offset >= 0:
                by_day[offset].append(n)
        peak = max(series, key=lambda k: series[k])
        if peak >= 0:
            peaks[peak] += 1
    return {
        "samples": samples,
        "by_day": {k: int(_stats.median(v)) for k, v in sorted(by_day.items()) if v},
        "peak_day": dict(sorted(peaks.items())),
    }


def _interaction_done_today(account_id: int) -> set[tuple[int, int]]:
    """今天已经采到互动数的篇目，用于增量去重。

    `like_cnt IS NOT NULL` 就是"采过了"的证据（缺失写 NULL 不写 0），
    所以去重直接查库，不依赖进程内状态 —— 手动跑过 `stats --interactions`
    之后 cron 也不会重复请求同一篇。
    """
    from pipeline import memory

    try:
        with memory._conn() as c:
            rows = list(c.execute(
                "SELECT msg_id,item_idx FROM read_snapshots "
                "WHERE snap_date=? AND account_id=? AND like_cnt IS NOT NULL",
                (date.today().isoformat(), int(account_id))))
        return {(int(r["msg_id"]), int(r["item_idx"])) for r in rows}
    except Exception:  # noqa: BLE001 - 查不到就当没采过
        return set()


def maybe_interactions(days: int = 3, limit: int = 0,
                       min_interval: float = 2.0,
                       max_age_h: float = 20.0,
                       rows_by_acct: dict[int, list[dict]] | None = None) -> dict | None:
    """cron 每天调一次：补拉最近 N 天新发布文章的互动数。

    ★ 为什么只补 N 天而不是全量：
      详情页是 SSR（约 125KB/篇）+ 微信频控，全量拉会把号打成 `200013`。
      而实测阅读峰值普遍出现在**发布后第 2 天**（推荐池爆发），
      盯住最近 N 天（默认 3，覆盖 Day0~Day2 的爬坡期）就够。

    ★ 为什么可以直接跳过已采的：
      `read_snapshots.like_cnt IS NOT NULL` 表明这篇今天已经采过，
      跨进程、跨命令都成立，不用额外的状态文件。

    `rows_by_acct` 可直接传入 `import_stats()` 返回的 `rows`，避免 cron 里
    为同一批文章再打一遍 7×N 个渠道接口（13 个号 ≈ 91 次请求）。

    返回 None 表示「距上次不到 max_age_h，今天不跑」；否则返回
    `{accounts, fetched, saved}`。一个号都没成功时**不写状态**，下轮自动重试。
    """
    st = _read_state()
    try:
        last = float(st.get("last_interactions") or 0)
    except Exception:  # noqa: BLE001
        last = 0.0
    if time.time() - last < max_age_h * 3600:
        return None

    from publishers import mp_store

    days = max(1, days)
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    stat = {"accounts": 0, "fetched": 0, "saved": 0}
    cached = rows_by_acct or {}
    for acct in mp_store.list_enabled():
        if acct.id in cached:
            # 复用刚导入时拉到的列表。注意 days 窗口由 cutoff 再筛一遍，
            # 所以即便导入用了 30 天、这里只要 3 天，也只是多筛不多请求。
            rows = list(cached[acct.id])
        else:
            try:
                rows = fetch_article_stats(acct, days=days)
            except Exception as e:  # noqa: BLE001 - 单个号失败不拖垮其它号
                _log(f"  ! 号{acct.id} 阅读列表拉取失败: {e}")
                continue
        stat["accounts"] += 1
        done = _interaction_done_today(acct.id)
        todo = []
        for r in rows:
            if not r.get("msg_id"):
                continue
            key = (int(r["msg_id"]), int(r.get("item_idx") or 1))
            if key in done:
                continue
            if (r.get("ref_date") or "").replace("/", "-") < cutoff:
                continue
            todo.append(r)
        if not todo:
            continue
        items = fetch_article_interactions(
            acct, todo, limit=limit, min_interval=min_interval)
        stat["fetched"] += len(items)
        meta = {(int(r["msg_id"]), int(r.get("item_idx") or 1)): r for r in todo}
        stat["saved"] += save_interactions(acct.id, items, meta=meta)
    if not stat["accounts"]:
        return stat
    _write_state(last_interactions=time.time(),
                 interaction_fetched=int(stat["fetched"]))
    return stat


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
