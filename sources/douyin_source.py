"""抖音热转素材源 —— 从 redian 的 `douyin_leads` 读"转发多 + 有我方盘链"的资源。

## 为什么值得接（2026-10-22 定量）

公众号侧拿不到阅读数（三条路全断，见 `pipeline/heat.py` 顶部），而抖音的
`share_count` 是**直接可得的真实热度信号**：

    748 条线索 · 693 条有转发数(1 ~ 94393, 均值 1189) · 439 条带我方盘链
    且还在更新(10-22 当天新增 20 条, 10-21 25 条)

更关键的是**两边是同一批资源在传播**：《高性价比人生指南》抖音 23137 转，
同一天公众号候选池里它也排在第 4/5 名。也就是说抖音的转发数可以直接
当作公众号选题的"真实受欢迎度"旁证。

## 与 redian 主源的区别（必须知道）

| | redian (公众号) | 本模块 (抖音) |
|---|---|---|
| 正文 | 有（66% 是摘要，需实时抓 mp） | **完全没有**，只有标题+关键词 |
| 盘链 | 原链 + 我方链 | 只有我方链（`our_url`），没有原链 |
| 热度 | read_num（单次快照，不可靠） | share_count（真实，可直接比） |
| 标题 | 较干净 | **很脏**：谐音防屏蔽、#话题、乱码 |

所以这里产出的 Candidate 走 **expand（扩写）** 模式，而且提示词必须强调
"没有原文，不许编造内容细节"—— 详见 `runner.py` 里对非 mp 源的处理。

## id 号段

`douyin_leads.id` 是 28~779，和 redian 的 article_id(1~2618) **重叠**，
直接拿来会串数据（一条抖音素材可能被当成某个公众号文章"已出过稿"）。
所以统一加 `ID_BASE = 800000` 偏移，和 extra_sources 的 900000 段也错开。
"""
from __future__ import annotations

import re
from datetime import datetime

from sources.redian_source import Candidate, connect_redian, resource_key

#: 号段偏移 —— 见模块 docstring
ID_BASE = 800000

#: 默认只吃转发数达到这个门槛的。500 是实测的"确实有人在传"分界线：
#: 中位转发数 1189，低于 500 的基本是刚发还没扩散的。
MIN_SHARES = 500

#: 抖音为了防屏蔽，把"复制…口令"写成谐音。这些字单独出现没有意义，
#: 混在标题里会直接毁掉标题可读性（实测几乎每条热转素材都带）。
_MASK_WORDS = re.compile(r"咐置|叩苓|搻|亝|侬未娃|未娃无|无忛|𠮷")

#: `#话题标签` 及其连带的空格
_HASHTAG = re.compile(r"#[^\s#]+")

#: 🔴 标题里可能混着外站网址（实测有 `https://xxx.github.io/howtolivebetter/`）。
#: 必须去掉 —— 稿子里只允许出现我们自己的网盘链接，这是变现入口。
_URL = re.compile(r"https?://\S+")

#: 竖线/波浪号之类的装饰分隔符
_DECOR = re.compile(r"[丨|｜/／\\~～]+")

#: 连续空白/换行
_WS = re.compile(r"\s+")

#: 标题里常见的引导语，只在开头出现时去掉
_LEAD = re.compile(
    r"^(?:最近爆火的|最近比较爆火的|最近很火的|最近热门的|爆火的|"
    r"你们都在找的|大家都在找的|好多人问的|求的|分享一个)")


def _drop_filler_lines(raw: str, keyword: str) -> str:
    """去掉开头的"防屏蔽替换行"。

    实测样本: `亝七五及三并闭侬未娃无忛\\n《左道陈家村》1-68集全集...`
    —— 第一行是整句被替换成的无意义字，真标题在第二行。
    判据: 短(<20字)、不含书名号、不含关键词 → 认定是填充行丢掉。
    """
    lines = [x.strip() for x in str(raw or "").split("\n") if x.strip()]
    while len(lines) > 1 and len(lines[0]) < 20 \
            and "《" not in lines[0] and (not keyword or keyword not in lines[0]):
        lines.pop(0)
    return " ".join(lines)


def clean_title(raw: str, keyword: str = "", limit: int = 60) -> str:
    """把抖音标题洗成能当素材用的标题。

    ★ 要处理的脏东西（都来自实测样本）:
      ① `咐置取人生指南叩苓｜...` —— "复制…口令"的谐音防屏蔽写法；
      ② `#高性价比人生指南 #github ...` —— 一长串话题标签，去了不影响信息；
      ③ 整条标题可能是"口令文本"（keyword 就是"咐置"），洗完全是空的
         —— 这时候退回 keyword，再不行就返回空串让调用方跳过；
      ④ 标题里混着外站网址 —— 必须删，稿子里只能有我们自己的网盘链接。
    """
    kw = str(keyword or "").strip()
    t = _drop_filler_lines(raw, kw)
    t = _MASK_WORDS.sub("", t)
    t = _HASHTAG.sub(" ", t)
    t = _URL.sub(" ", t)          # 外站链接直接删, 不留占位
    t = _DECOR.sub(" ", t)
    t = _WS.sub(" ", t).strip(" 　.,，。:：;；-—_")
    t = _LEAD.sub("", t).strip()

    # 洗不出东西（纯口令/纯标签）→ 退回关键词
    if len(t) < 6:
        t = kw
        if t in ("咐置", "夸克口令", "链接自取可直接打开", "口令"):
            return ""
    if len(t) < 6:
        return ""
    return t[:limit].strip()


def _fmt_shares(n: int) -> str:
    n = int(n or 0)
    return f"{n / 10000:.1f} 万" if n >= 10000 else str(n)


def _row_to_candidate(r) -> Candidate | None:
    """一行 douyin_leads → Candidate。返回 None 表示这条素材不可用。"""
    (lid, title_raw, author, keyword, our_url, dy_url,
     shares, found_at, publish_at, kind) = r

    title = clean_title(title_raw, keyword)
    if not title:
        return None
    our_url = (our_url or "").strip()
    if not our_url.startswith("http"):
        return None

    # ★ 没有正文（抖音是视频）。把可得的事实做成一段"素材卡"，而不是编一段假正文。
    #   提示词那边也要看到"无原文"这件事，否则模型会自由发挥。
    summary = (f"这个资源在抖音被 {_fmt_shares(shares)} 次转发"
               f"（{kind or 'video'} 类内容，作者 {author or '未知'}）。"
               f"搜索关键词是「{keyword or title}」。")
    content = (
        f"【素材来源】抖音，转发 {int(shares or 0)} 次\n"
        f"【原始标题】{str(title_raw or '').strip()[:300]}\n"
        f"【搜索关键词】{keyword or '(无)'}\n"
        f"【作者】{author or '(未知)'}\n"
        f"【获取方式】网盘，链接见文末\n"
        f"【说明】这是短视频，**没有文章原文**。只能据以上信息写资源介绍。\n"
    )

    return Candidate(
        article_id=ID_BASE + int(lid),
        title=title,
        url=dy_url or "",
        author=str(author or ""),
        content=content,
        publish_at=str(publish_at or found_at or "")[:19],
        pan_urls=[],                      # 抖音线索没有原盘链，只有我方链
        my_pan_urls=[our_url],
        read_num=0,
        repost=int(shares or 0),          # 借这个字段带转发数，便于上游排序/展示
        res_key=resource_key(our_url),
        origin="douyin",
    )


def dedupe(rows, exclude_ids: set[int] | None = None,
           limit: int = 20) -> list[Candidate]:
    """原始行 → 去重后的候选（纯函数，便于单测）。

    ★ **按资源去重**：同一个资源常被多个号在同一天发（《高性价比人生指南》一天 5 条），
      不去重就会对同一个网盘资源写 5 篇几乎一样的稿。按 res_key 只留转发最高的那条
      —— 传入的 rows 必须已按 share_count 降序。
    ★ 标题去重是第二道：不同盘链但标题一模一样，说明是同一个人转存了两次。
    """
    out: list[Candidate] = []
    seen: set[str] = set()
    seen_titles: set[str] = set()
    skip = exclude_ids or set()
    for r in rows:
        cd = _row_to_candidate(r)
        if cd is None or cd.article_id in skip:
            continue
        if cd.res_key and cd.res_key in seen:
            continue
        if cd.title in seen_titles:
            continue
        seen.add(cd.res_key or cd.title)
        seen_titles.add(cd.title)
        out.append(cd)
        if len(out) >= limit:
            break
    return out


def list_candidates(min_shares: int = MIN_SHARES, days: int = 14,
                    limit: int = 20, only_swapped: bool = True,
                    exclude_ids: set[int] | None = None) -> list[Candidate]:
    """按转发数从高到低取抖音素材（去重规则见 `dedupe`）。"""
    sql = ("SELECT id, title, author, keyword, our_url, url, share_count, "
           "found_at, publish_at, kind FROM douyin_leads "
           "WHERE share_count >= ? AND found_at >= date('now', ?)")
    if only_swapped:
        sql += " AND our_url <> '' AND our_url IS NOT NULL"
    sql += " ORDER BY share_count DESC"

    try:
        with connect_redian() as c:
            rows = list(c.execute(sql, (int(min_shares), f"-{int(days)} day")))
    except Exception:  # noqa: BLE001 - 读不到就是没有候选, 不能把调用方打挂
        return []
    return dedupe(rows, exclude_ids=exclude_ids, limit=limit)


def stats() -> dict:
    """给 `main.py check` / 诊断用：这个源到底有多少可用素材。"""
    try:
        with connect_redian() as c:
            row = c.execute(
                "SELECT count(*), "
                "sum(CASE WHEN share_count>0 THEN 1 ELSE 0 END), "
                "sum(CASE WHEN our_url<>'' AND our_url IS NOT NULL THEN 1 ELSE 0 END), "
                "max(found_at) "
                "FROM douyin_leads").fetchone()
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}
    total, with_shares, with_our, latest = row
    return {
        "ok": True,
        "total": int(total or 0),
        "with_shares": int(with_shares or 0),
        "with_our_url": int(with_our or 0),
        "latest": str(latest or "")[:10],
    }
