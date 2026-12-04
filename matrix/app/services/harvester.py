# -*- coding: utf-8 -*-
"""采集编排(L3)—— 调 L1 适配器,落库去重。

★ 两条纪律(沿用 redian,别丢):
1. 采集**硬失败必须抛**,不能返回 0 条冒充"今天没人发资源"。
2. 搜索词**必须带"网盘/资料/资源"限定词**,裸词命中率实测 0%。
"""
from __future__ import annotations

import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.base import get_adapter
from app.db.models import PanLink, SourcePost
from app.db.models import Target
from app.infra.domains import classify_forum
from app.services.pan_codes import code_for_link
from config.settings import Settings, get_settings
from vendor._compat import SNIPPET_MAX, get_logger
from vendor.pan_urls import kind_of

logger = get_logger(__name__)


def _row_title(row: dict, snippet: str) -> str:
    """采集行标题。

    ★ 为什么需要这个函数(2026-10-18 真号采集才发现):**三平台 vendor
    都不发射 `title` 键** —— 贴吧把标题拼进 `snippet`(`" ".join([title,
    excerpt])`)、知乎也是(`f"{title} {body}"` 再截断),而 harvester
    从来没写过 `title` 列。结果是 `SourcePost.title` 在模型里躺了很久、
    零写入点 —— 纪律⑬说的假配置:接线或删除,没有"留着以后可能用"。

    口径:平台给了就用;没给就从 snippet 截前 64 字 —— 因为两家的 snippet
    都是**标题在前**,前 64 字就是标题本体(不是编造,是既有信息的投影)。
    """
    t = str(row.get("title") or "").strip()
    return t[:128] if t else snippet[:64]


def _ensure_target(db: Session, platform: str, row: dict) -> Target | None:
    """从采集结果沉淀目标位(吧名 / 话题)。**别人在哪发,我们就去哪逛**。"""
    key = (row.get("forum_name") or "").strip()
    if not key:
        return None
    t = db.scalars(select(Target).where(Target.platform == platform,
                                        Target.key == key)).first()
    if t is None:
        # ★ 入库即打领域标签(2026-11-04 领域错配治理):plan() 的领域闸
        #   依赖 Target.domain,新吧不标就永远落"通配",闸门形同虚设。
        t = Target(platform=platform, kind="forum", key=key,
                   domain=classify_forum(key) if platform == "tieba" else "")
        db.add(t)
        db.flush()
    return t


def _row_links(r: dict) -> list[str]:
    """一行的盘链列表 —— 入库循环与 hit_rate 统计**共用同一份口径**。

    vendor 形状不统一:贴吧只发射 `pan_link`(单数,适配器再补出 `pan_links`),
    知乎/微博两个键都给(`pan_links` 是全量列表)。表达式与入库循环逐字一致:
    `pan_links` 非空就用全量,否则回落到 `[pan_link]`,空串不算链。

    ★ 为什么值得单开一个函数(2026-10-24 夜审第 4 轮):统计以前自己写
      `r.get('pan_link')` 只数单数键 —— 今天三家 vendor 都同刻设两个键,
      数字不会错;但哪天某个 vendor 改成只发射 `pan_links`(那正是知乎/
      微博已有的形状),链接照常入库、hit_rate 静默读 0%(判据接不到信号,
      第 ⑤ 条)。口径分两份必漂移,收成单一来源(P0-1 同款纪律)。
    """
    links = r.get("pan_links") or ([r["pan_link"]] if r.get("pan_link") else [])
    return [x for x in links if x]


def harvest(db: Session, platform: str, keywords: list[str], cookie: str = "",
            limit: int = 20, account=None,
            st: Settings | None = None) -> dict:
    """采集一轮并落库。返回统计。

    ★ 幂等:`source_posts` 按 `(platform, origin_url)` 去重,
      `pan_links` 按 `origin_url` 去重 —— 同一条链**不会重复转存**。

    ★ `account`:带登录态采集(知乎/微博必须)时**必须传**,
      这样请求才走该号的指纹与出口。匿名采集(贴吧)传 None。
    ★ 采集强度读 `collect_pages` / `collect_rn` —— 这两个参数以前定义了
      却在适配器里被硬编码成 1 / 20,等于白定义。
    """
    st = st or get_settings()
    adapter = get_adapter(platform)
    rows = adapter.search(keywords, cookie=cookie, limit=limit, account=account,
                          pages=st.collect_pages, rn=st.collect_rn)

    n_new_post = n_new_link = n_unsupported = 0
    forums: set[str] = set()
    for r in rows:
        url = (r.get("url") or "").strip()
        if not url:
            continue
        forum = str(r.get("forum_name") or "").strip()
        if forum:
            forums.add(forum)
        # ★ 正文只算这一次(2026-10-19 冒烟抓到):以前 `snippet` 只在"新帖"
        #   分支里赋值,老帖走 else 时它**根本没定义** —— 下面取提取码一用它
        #   就 `NameError`。而这条路径只有"重采已有的帖"才会走到,
        #   平时一轮全采到新帖时完全看不见(第一轮全绿、第二轮必炸)。
        snippet = str(r.get("snippet") or "")[:SNIPPET_MAX]
        sp = db.scalars(select(SourcePost).where(SourcePost.platform == platform,
                                                 SourcePost.origin_url == url)).first()
        if sp is None:
            sp = SourcePost(platform=platform, origin_url=url,
                            author_uid=str(r.get("uid") or ""),
                            author_name=str(r.get("name") or "")[:128],
                            title=_row_title(r, snippet),
                            snippet=snippet,
                            keyword=str(r.get("keyword") or ""),
                            publish_at=int(r.get("publish_at") or 0),
                            metrics=json.dumps(r.get("metrics") or {},
                                               ensure_ascii=False),
                            forum_name=forum)
            db.add(sp)
            db.flush()
            n_new_post += 1
            _ensure_target(db, platform, r)
        else:
            # ★ 正文**变长就更新**(2026-10-19):vendor 原来截 255 字,
            #   提取码几乎都在其后,于是链接采到了、码没采到。
            #   放宽到 1200 后,只有"重新采一次"才能把老帖的正文补全 ——
            #   否则老帖永远是残缺的,码永远补不回来。
            if len(snippet) > len(sp.snippet or ""):
                sp.snippet = snippet
                db.add(sp)

        for link in _row_links(r):
            k = kind_of(link)
            if k == "unsupported":
                # ★ 三家之外直接丢弃,不入库重试(开发文档 6.5)
                n_unsupported += 1
                continue
            exists = db.scalars(select(PanLink).where(
                PanLink.origin_url == link)).first()
            if exists is None:
                # ★ 提取码**必须在这里取**(2026-10-19):它在帖子正文里
                #   ("提取码:ab12"),等转存那一刻已经没有正文了 ——
                #   以前 `_transfer_baidu` 传空串给 `extract_pwd`,
                #   所有带码的百度链都报"分享页解析失败",看着像链接失效。
                db.add(PanLink(origin_url=link, kind=k, status="pending",
                               src_pwd=(code_for_link(snippet, link) or "")[:16],
                               source_post_id=sp.id))
                n_new_link += 1
            else:
                # ★ 来源帖回填(2026-10-31):老链没记过来源帖的,重采时把
                #   关联补上 —— 补上才能走"标题匹配自有资源直接建链"这条路。
                if exists.source_post_id is None:
                    exists.source_post_id = sp.id
                    db.add(exists)
                if not (exists.src_pwd or "") and k in ("baidu", "quark"):
                    # 老行补码(以前采进来的没有这一列;正文补全后这里能救回来)
                    # ★ 夸克一起补(2026-10-24 夜审第 1 轮):夸克分享同样可以设
                    #   提取码,只补百度救不回已经躺在库里的夸克行 —— 而
                    #   `code_for_link` 以前只认百度 `/s/1`,夸克行永远是空码,
                    #   转存 stoken 401 反复重试。迅雷不补:转存未接入、
                    #   探活未接,src_pwd 没有读取点(接入时连这条一起加)。
                    code = code_for_link(snippet, link) or ""
                    if code:
                        exists.src_pwd = code[:16]
                        db.add(exists)

    db.commit()
    n_refreshed = _refresh_target_stats(db, platform, forums)
    stat = {"platform": platform, "rows": len(rows),
            "new_posts": n_new_post, "new_links": n_new_link,
            "unsupported": n_unsupported, "targets_refreshed": n_refreshed,
            # ★ 与入库循环同源(_row_links):两种 vendor 形状都算命中,
            #   不许统计自己另写一套只数单数键(第 4 轮)。
            "hit_rate": f"{(sum(1 for r in rows if _row_links(r)) / len(rows) * 100):.0f}%"
            if rows else "n/a"}
    logger.info("采集完成:%s", stat)
    return stat


def _refresh_target_stats(db: Session, platform: str, forums: set[str]) -> int:
    """★ 采集后重算目标位的 engagement / competition(待办④写入点,2026-10-18)。

    `score_target` 一直在读这两个字段(合计 45% 权重),但以前**没有任何
    地方写它们** —— 与 survival_rate 第 5 轮接线前同款:字段在模型里,
    权重在公式里,值恒为 -1,实际是恒定中性分。信号就在采集行里:
    `metrics.comment_count`(平均回复)和 forum 下的采集帖数(密度)。

    口径(0-10 量纲,与模型注释对齐):
    - `engagement` = 该吧**全部采集帖**的平均回复数,clamp [0, 10]。
      平均而不是本轮:互动水平是吧的属性,不是一轮采样的属性。
    - `competition` = 采集帖数 / 5,clamp [0, 10](5 帖 = 1 分,25 帖 = 5 分)。
      "同领域帖子密度"只能以"我们采到过多少"近似 —— 第一版校准,
      真实采集量级回流后再调除数(记为待办,不冒充精确)。

    ⚠️ 只刷**本轮出现过的吧**:全表聚合每轮都跑一遍是浪费,而没被本轮
    采到的吧数据也没变。`-1`(从未采集)分支保留:老库的目标位要等下一轮
    采集才拿到真值,在那之前中性分是对的(见 strategist.score_target)。
    """
    n = 0
    for forum in sorted(forums):
        t = db.scalars(select(Target).where(Target.platform == platform,
                                            Target.key == forum)).first()
        if t is None:
            continue
        posts = db.scalars(select(SourcePost).where(
            SourcePost.platform == platform,
            SourcePost.forum_name == forum)).all()
        if not posts:
            continue
        replies = 0
        for p in posts:
            try:
                m = json.loads(p.metrics or "{}")
            except (TypeError, ValueError):
                m = {}
            replies += int(m.get("comment_count") or 0)
        t.engagement = round(min(replies / len(posts), 10.0), 3)
        t.competition = round(min(len(posts) / 5.0, 10.0), 3)
        db.add(t)
        n += 1
    db.commit()
    return n
