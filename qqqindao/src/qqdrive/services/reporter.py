"""报告生成：把 `ChannelProfile` 渲染成人可读的 Markdown。"""

from __future__ import annotations

import datetime
from typing import Any

from qqdrive.services.analyzer import ChannelProfile


def render_markdown(profile: ChannelProfile, *,
                    raw_links: list[dict[str, Any]] | None = None) -> str:
    """渲染频道画像报告。"""
    p = profile
    out: list[str] = []
    w = out.append

    w(f"# 频道画像：{p.guild_name or p.guild_id}")
    w("")
    w(f"> 生成时间：{datetime.datetime.now():%Y-%m-%d %H:%M}　|　"
      f"样本：**{p.feeds_total}** 条帖子")
    w("")

    if not p.feeds_total:
        w("> ⚠️ 本地库没有该频道的数据，请先执行 `qqdrive collect`。")
        return "\n".join(out)

    # --- 结论先行 ---
    if p.insights:
        w("## 结论速览")
        w("")
        for it in p.insights:
            w(f"- {it}")
        w("")

    # --- 内容 ---
    w("## 内容特征")
    w("")
    w("| 维度 | 值 |")
    w("| --- | --- |")
    w(f"| 帖子类型 | {_fmt_dist(p.feed_type_dist)} |")
    w(f"| 标题长度（中位） | {p.title_len_median} 字 |")
    w(f"| 正文长度（中位） | {p.content_len_median} 字 |")
    w(f"| 带图率 | {p.with_image_ratio:.0%} |")
    w(f"| 独立作者 | {p.authors_total} 人 |")
    w(f"| 作者集中度 | {p.author_concentration:.0%} |")
    w("")

    if p.title_keywords:
        w("**标题高频词**：" + "、".join(
            f"{k}×{v}" for k, v in p.title_keywords.items()))
        w("")
    if p.title_prefixes:
        w("**标题模板前缀**：" + "、".join(
            f"`{k}`×{v}" for k, v in p.title_prefixes))
        w("")

    # --- 资源 ---
    lp = p.links
    w("## 资源链接")
    w("")
    w("| 指标 | 值 |")
    w("| --- | --- |")
    w(f"| 含线索的帖子 | {lp.posts_with_link} / {lp.posts_total} "
      f"({lp.posts_with_link / max(1, lp.posts_total):.0%}) |")
    w(f"| 线索总数 | {lp.total} |")
    w(f"| 已解析成分享链 | **{lp.resolved}** ({lp.resolvable_ratio:.0%}) |")
    w("")
    if lp.by_kind:
        w("**承载方式**：" + "、".join(f"{_kind_label(k)}×{v}" for k, v in lp.by_kind.items()))
        w("")
    if lp.by_pan:
        w("**网盘分布**：" + "、".join(f"{k}×{v}" for k, v in lp.pan_labels.items()))
        w("")

    # --- 时间与互动 ---
    w("## 时间与互动")
    w("")
    if p.peak_hours:
        w("**发布高峰**：" + "、".join(f"{h:02d}时×{c}" for h, c in p.peak_hours))
        w("")
    if p.time_span:
        a = datetime.datetime.fromtimestamp(p.time_span[0])
        b = datetime.datetime.fromtimestamp(p.time_span[1])
        w(f"**时间跨度**：{a:%Y-%m-%d %H:%M} ~ {b:%Y-%m-%d %H:%M}")
        w("")
    e = p.engagement
    if e:
        w(f"**互动**：点赞共 {e.get('prefer_total', 0):.0f}（均 {e.get('prefer_avg', 0):.2f}）"
          f"　评论共 {e.get('comment_total', 0):.0f}（均 {e.get('comment_avg', 0):.2f}）")
        w("")

    if p.top_authors:
        w("**活跃作者 Top5**")
        w("")
        w("| 作者 | 发帖 |")
        w("| --- | ---: |")
        for name, cnt in p.top_authors:
            w(f"| {name} | {cnt} |")
        w("")

    # --- 样本链接 ---
    if raw_links:
        w("## 已解析分享链（样本）")
        w("")
        w("| 网盘 | 分享链接 | 来源帖子 |")
        w("| --- | --- | --- |")
        for l in raw_links[:20]:
            w(f"| {l.get('pan_type', '-')} | {l.get('share_url', '-')} "
              f"| `{str(l.get('feed_id', ''))[:20]}` |")
        w("")

    return "\n".join(out)


def _fmt_dist(d: dict[str, int]) -> str:
    return "、".join(f"{k} {v}" for k, v in d.items()) or "-"


def _kind_label(kind: str) -> str:
    return {
        "hyperlink": "正文超链接",
        "kouling": "口令",
        "plain_url": "明文URL",
    }.get(kind, kind)
