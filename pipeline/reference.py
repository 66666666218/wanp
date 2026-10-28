"""把跨平台同行素材提炼成"可执行的写作参考"。

`sources/reference.py` 负责取数据（抖音/B站/微博/小红书），这里负责：

1. 只保留与候选**同类**的内容（`sources.reference.relevant`）；
2. 渲染成 prompt 里的一段话 —— 给角度、标题信息密度、展开顺序，**不给原句**；
3. 出稿后做标题撞车检查（与 `pipeline/benchmark.py` 同一套阈值）。

★ 两条硬约束（与对标模块一致）：
  - 示例标题必须脱敏：与本号原文共有的 ≥6 字片段替换成「资源名」；
  - 撞车阈值 8 字：成稿标题与任一参考标题连续重合 ≥8 字 → 触发重写。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from pipeline import benchmark
from pipeline.originality import _longest_common
from sources import reference as src

#: 与对标标题撞车同一口径
CLASH_CHARS = 8

PLATFORM_ORDER = ("douyin", "bilibili", "weibo", "xiaohongshu")
PLATFORM_LABEL = src.PLATFORM_LABEL


@dataclass
class RefProfile:
    posts: list = field(default_factory=list)
    by_platform: dict[str, int] = field(default_factory=dict)
    latest: dict[str, str] = field(default_factory=dict)
    stale: set[str] = field(default_factory=set)
    days: int = 14
    query: str = ""

    @property
    def enough(self) -> bool:
        return bool(self.posts)

    def summary(self) -> str:
        if not self.by_platform:
            return "无同类数据"
        parts = []
        for k in PLATFORM_ORDER:
            n = self.by_platform.get(k)
            if n:
                parts.append(f"{PLATFORM_LABEL.get(k, k)} {n}"
                             + ("(旧)" if k in self.stale else ""))
        for k, n in self.by_platform.items():
            if k not in PLATFORM_ORDER:
                parts.append(f"{PLATFORM_LABEL.get(k, k)} {n}")
        return " / ".join(parts)


def profile(cd, days: int = 14, limit: int = 12) -> RefProfile:
    """收集与这条候选同类的跨平台内容。取不到就返回空 profile。"""
    try:
        r = src.list_reference(query=cd.title, days=days, limit=limit)
    except Exception:  # noqa: BLE001 - 参考是锦上添花, 绝不能拖垮出稿
        return RefProfile(days=days, query=cd.title or "")
    return RefProfile(posts=r.posts, by_platform=r.by_platform,
                      latest=r.latest, stale=r.stale,
                      days=days, query=cd.title or "")


def _mask(title: str, own: str) -> str:
    try:
        return benchmark._mask_shared(title, own or "")
    except Exception:  # noqa: BLE001
        return title or ""


def render(p: RefProfile) -> str:
    """渲染成注入 prompt 的文本。没有同类数据时返回空串（宁可不给, 也不给噪声）。"""
    if not p or not p.posts:
        return ""

    lines = [f"【跨平台同行参考】近 {p.days} 天抓到 {len(p.posts)} 条同类内容"
             f"（只参考写法，严禁照搬）："]
    for platform in PLATFORM_ORDER:
        posts = [x for x in p.posts if x.platform == platform]
        if not posts:
            continue
        label = PLATFORM_LABEL.get(platform, platform)
        top = max(posts, key=lambda x: x.heat)
        heat = f"（最高 {top.heat_label}）" if top.heat_label else ""
        old = "，数据较旧" if platform in p.stale else ""
        lines.append(f"- {label} {len(posts)} 条{heat}{old}")
        seen: set[str] = set()
        for post in posts[:2]:
            t = _mask(post.title, p.query)
            if len(t) > 48:
                t = t[:48] + "…"
            if t and t not in seen:
                seen.add(t)
                lines.append(f"  · {t}")

    if p.stale:
        parts = [f"{PLATFORM_LABEL.get(k, k)} 停在 {p.latest.get(k) or '未知日期'}"
                 for k in sorted(p.stale)]
        lines.append("注：" + "；".join(parts)
                     + " —— 只参考选题角度，不要当成当下的热度。")

    lines.append("要学：它们选的切入角度、标题的信息密度、正文「是什么/适合谁/怎么用」的展开顺序。"
                 "不要学：原句、夸张程度、账号标识；任何连续 5 字以上片段都不许复用，"
                 "标题必须自己重新组织。")
    return "\n".join(lines)


def title_clash(new_title: str, p: RefProfile,
                threshold: int = CLASH_CHARS,
                ignore: str | None = None) -> tuple[str, int]:
    """成稿标题是否与跨平台参考标题撞车。返回 (最像的片段, 最长连续字数)。

    ★ 这里用**未脱敏的原始标题**比对：prompt 里给的是脱敏版，但真正要防的是
      "模型从示例里学走一个实际存在的标题片段"。
    ignore: 资源名。同一个资源在抖音/B站/公众号本来就会用同一个名字，
      资源名重合是事实，不是抄；剔除后再比才有意义。
    """
    if not p or not p.posts or not new_title:
        return "", 0

    def _strip(text: str) -> str:
        return (text or "").replace(ignore, "") if ignore else (text or "")

    best, best_n = "", 0
    for post in p.posts:
        n, seg = _longest_common(_strip(new_title), _strip(post.title))
        if n > best_n:
            best, best_n = seg, n
    return (best, best_n) if best_n >= threshold else ("", best_n)
