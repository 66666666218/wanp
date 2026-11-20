"""出稿去重闸 —— 生成的草稿不能和历史稿"长得一样"

和「原创度检测」不是一回事:
  - originality 比的是**成稿 vs 原文**, 解决"抄别人";
  - dedup 比的是**成稿 vs 自己所有历史成稿**, 解决"自己抄自己"。

为什么自己抄自己也危险: 同一个资源全网都在发, 不同来源洗出来的稿子用词高度重合,
投到同一个号里就是重复发文; 分投到两个号, 平台同样能关联到同一主体。

★ **跨账号生效**: 默认把全部账号的历史稿都算进去。要允许一稿多号分发时,
  给 `cross_account=False`, 只比同一账号的历史。

两层判定, 先廉价后昂贵:
  1. 标题层: 归一标题完全相同 → 直接判重(不读任何文件);
     近似(默认 bigram Jaccard ≥0.75, 见 `DECIDE_TITLE_DUP_SIM`)也判重。
  2. 正文层: 12-gram 连续照搬率 + bigram Jaccard + 最长连续片段
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path

from config.settings import settings
from core import db
from pipeline import originality
from sources.redian_source import norm_title

# 阈值: 比 originality 的"安全线"更严 —— 自己的稿子雷同是纯损失, 没有收益
JACCARD_TH = 0.55
LONGEST_TH = 60


@dataclass
class DupHit:
    article_id: int
    variant_no: int
    title: str
    kind: str
    jaccard: float = 0.0
    longest: int = 0
    reason: str = ""

    def note(self) -> str:
        if self.reason == "title":
            return f"与已出稿 #{self.article_id} v{self.variant_no} 标题相同(归一后一致)"
        if self.reason == "title_near":
            return (f"与已出稿 #{self.article_id} v{self.variant_no} 标题几乎相同"
                    f"({self.jaccard:.0%})")
        return (f"与已出稿 #{self.article_id} v{self.variant_no} 撞车"
                f"(用词重合 {self.jaccard:.0%}, 最长连续 {self.longest} 字)")


def _bigrams(s: str) -> set[str]:
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _title_sim(a: str, b: str) -> float:
    """归一标题的 bigram Jaccard。空/过短的标题不给近似判定。

    ★ 不做"剥掉共同资源名前缀"的处理: 试过, 反而更差 ——
      「…直达入口，测完想给老友发条消息」vs「…直达入口」剥完只剩
      「测完想给老友发条消息」对「空」, 无从判断; 而直接比整句时
      相似度只有 0.5 左右, 天然分得开。整句 Jaccard 已经够准:
      实测最近 400 篇成稿里 ≥0.75 的同资源跨号标题 573 对全是
      "同一句话换个尾巴（附链接/自取）", 真正改写过的都在 0.5 以下。
    """
    if len(a) < 8 or len(b) < 8:
        return 0.0
    A, B = _bigrams(a), _bigrams(b)
    if not A or not B:
        return 0.0
    return len(A & B) / len(A | B)


# 读文本的缓存: 一次出多版会反复比对同一批历史稿, 每次都读盘浪费
_TXT: dict[str, tuple[float, str]] = {}
_TXT_MAX = 1200
#: 后台请求线程可能同时触发查重
_lock = threading.Lock()


def _load_text(path: str) -> str:
    try:
        m = Path(path).stat().st_mtime
    except OSError:
        return ""
    with _lock:
        hit = _TXT.get(path)
    if hit and hit[0] == m:
        return hit[1]
    try:
        t = Path(path).read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        return ""
    with _lock:
        if len(_TXT) > _TXT_MAX:
            _TXT.clear()
        _TXT[path] = (m, t)
    return t


def _history(exclude_article_id: int | None, exclude_task_id: int | None,
             cross_account: bool, account_id: int | None,
             exclude_account_id: int | None = None) -> list:
    rows = db.list_tasks(1000)
    out = []
    for r in rows:
        if exclude_article_id is not None and r["article_id"] == exclude_article_id:
            # ★ 只有"同一个号的多版"才是正常行为。同一篇文章铺到**别的号**时,
            #   那些成稿必须继续参与比对 —— 否则一个爆款铺 10 个号时, 10 个号
            #   互相看不见, 标题会写成一样(实测 11-17 有 27 对标题归一后完全相同)。
            if (exclude_account_id is None
                    or int(r["account_id"] or 0) == int(exclude_account_id)):
                continue
        if exclude_task_id is not None and r["id"] == exclude_task_id:
            continue
        if r["status"] not in ("rewritten", "drafted"):
            continue
        if not cross_account and account_id is not None:
            if int(r["account_id"] or 0) != int(account_id):
                continue
        out.append(r)
    return out


def find(
    text: str,
    title: str = "",
    *,
    exclude_article_id: int | None = None,
    exclude_task_id: int | None = None,
    cross_account: bool = True,
    account_id: int | None = None,
    title_sim: float | None = None,
    jaccard_th: float = JACCARD_TH,
    longest_th: int = LONGEST_TH,
) -> DupHit | None:
    """找最像的一条历史稿。没有就返回 None。

    exclude_article_id: 同一篇的**同一个号**多版之间不算撞车(那是正常的多版)。
        ★ 同一篇铺到别的号时仍要参与比对 —— 详见 `_history` 的注释。
    title_sim: 标题近似阈值, None = 用 settings.decide_title_dup_sim, 0 = 只拦完全相同。
    """
    rows = _history(exclude_article_id, exclude_task_id, cross_account,
                    account_id, exclude_account_id=account_id)
    if not rows:
        return None

    # 1) 标题层: 零成本, 先挡掉
    if title.strip():
        nt = norm_title(title)
        if nt:
            # 近似阈值: 传 None 用配置默认(settings.decide_title_dup_sim), 0 = 只查完全相同
            sim_th = (settings.decide_title_dup_sim if title_sim is None
                      else max(0.0, float(title_sim)))
            near: tuple[float, object] | None = None
            for r in rows:
                rt = norm_title(r["new_title"] or "")
                if rt == nt or norm_title(r["src_title"] or "") == nt:
                    return DupHit(article_id=r["article_id"], variant_no=r["variant_no"],
                                  title=r["new_title"] or r["src_title"],
                                  kind=r["kind"] or "resource", reason="title")
                if sim_th > 0 and rt:
                    s = _title_sim(nt, rt)
                    if s >= sim_th and (near is None or s > near[0]):
                        near = (s, r)
            if near is not None:
                s, r = near
                return DupHit(article_id=r["article_id"], variant_no=r["variant_no"],
                              title=r["new_title"] or r["src_title"],
                              kind=r["kind"] or "resource", reason="title_near",
                              jaccard=s)

    # 2) 正文层
    if not text.strip():
        return None
    best: DupHit | None = None
    for r in rows:
        p = r["md_path"]
        if not p:
            continue
        old = _load_text(p)
        if not old:
            continue
        o = originality.check(text, old)
        if best is None or o.jaccard > best.jaccard:
            best = DupHit(article_id=r["article_id"], variant_no=r["variant_no"],
                          title=r["new_title"] or r["src_title"],
                          kind=r["kind"] or "resource",
                          jaccard=o.jaccard, longest=o.longest_hit, reason="text")
    if best is None:
        return None
    if best.jaccard >= jaccard_th or best.longest >= longest_th:
        return best
    return None


def clear_cache() -> None:
    with _lock:
        _TXT.clear()
