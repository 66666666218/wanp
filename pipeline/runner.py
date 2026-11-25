"""流水线编排: 选题 → 抓全文 → 换链 → 洗稿(可多版) → 配图保障 → 排版 → 出稿 → (可选)投草稿"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from config.settings import settings
from core import db
from core.constants import MIN_DRAFT_CHARS
from core.db import Task
from core.log import log as _log
from pipeline import (
    aiflavor,
    benchmark,
    compliance,
    cover_pick,
    dedup,
    egress,
    facts,
    filters,
    formatter,
    link_swap,
    originality,
    quality,
    reference,
    titlecraft,
)
from pipeline.formatter import DEFAULT_THEME, count_images, ensure_images, theme_names
from pipeline.rewriter import Section, deai_polish, rewrite, variant_plan
from publishers import dispatch as draft_sink
from publishers import mp_draft
from sources.mp_fetcher import Article, FetchError, fetch_article
from sources.redian_source import Candidate, list_candidates


def _outputs() -> Path:
    p = Path(settings.output_dir)
    p.mkdir(parents=True, exist_ok=True)
    return p


# 视觉型选题: 图是内容本身, 必须多配
VISUAL_HINTS = ("壁纸", "头像", "图片", "素材", "图纸", "表情包", "海报", "插画",
                "封面", "照片", "背景图", "截图", "图集", "手帐", "拼豆", "简笔画")

# 文档型选题: 原文通常是 PDF/表格/文件列表的截图, 只配 2 张会显得空。
# ★ 实测: 一篇「高中数学公式资料」原文有 6 张图, 老策略只用了 3 张 ——
#   这类帖子的图就是"这份资料长什么样"的证明, 少放等于自降可信度。
DOC_HINTS = ("资料", "文档", "模板", "pdf", "教程", "清单", "表格", "合集",
             "真题", "答案", "讲义", "电子版", "可打印")


def target_images(text: str, avail: int) -> int:
    """按选题类型动态决定配图数。

    壁纸/素材这类图文, 图本身就是内容, 只配 2 张等于没配;
    文档类 3-4 张(证明资料真实存在);
    其余普通资源类保持 2-3 张, 避免图多字少显得空。
    """
    if avail <= 0:
        return 0
    low = (text or "").lower()
    want = settings.min_images
    if any(h in text for h in VISUAL_HINTS):
        want = max(want, 3)
        if avail >= 10:
            want = 6          # 图集型: 铺满 6 张
        elif avail >= 5:
            want = 4
    elif any(h in low for h in DOC_HINTS):
        want = max(want, 4 if avail >= 4 else avail)
    return min(want, avail)


_PH_RE = re.compile(r"\[\[LINK:\s*\d+\s*\]\]")


def dup_check(text: str, article_id: int,
              jaccard_th: float = 0.5, hit_th: int = 40) -> tuple[str, float]:
    """与自己**已出过的稿**比对, 返回 (提示文案, 最高重合度)。

    实现已收敛到 `pipeline.dedup` —— 那里还负责标题层判重与跨账号比对。
    保留这个函数是为了调用方(调度/测试)不用跟着改。
    """
    hit = dedup.find(text, "", exclude_article_id=article_id,
                     jaccard_th=jaccard_th, longest_th=hit_th)
    if hit is None:
        return "", 0.0
    return hit.note(), hit.jaccard


def _rotate(images: list[str], offset: int) -> list[str]:
    """按版本错开配图起始位: 同一篇的三版若共用同一批图, 视觉上就分不出来了。"""
    if not images or not offset:
        return images
    k = offset % len(images)
    return images[k:] + images[:k]


_CARD_DIRTY = re.compile(r"^[\s#>*\-·、0-9.一二三四五六七八九十]+")


def _card_entries(out, limit: int = 4) -> list[str]:
    """从成稿里取小节标题, 作为"内容速览"卡的条目。

    只用稿件已有的结构, 不新增任何事实 —— 这张卡是正文内容的视觉化,
    不是让模型编"这份资料能帮你月入过万"之类的卖点。
    """
    lines: list[str] = []
    for s in out.sections:
        if s.type != "heading":
            continue
        t = _CARD_DIRTY.sub("", (s.text or "").strip()).strip()
        if not t or t in lines:
            continue
        lines.append(t[:24])
        if len(lines) >= limit:
            break
    if len(lines) < 2:
        # 没小节(短稿常见): 退回列表要点
        for s in out.sections:
            if s.type != "list":
                continue
            for it in s.items:
                t = _CARD_DIRTY.sub("", (it or "").strip()).strip()
                if t and t not in lines:
                    lines.append(t[:24])
                if len(lines) >= limit:
                    break
        if len(lines) < 2:
            return []
    return lines


def _fallback_cards(out, key: str) -> list[str]:
    """原文 0 图时, 用成稿自己的小节生成一张"内容速览"卡。

    ★ 为什么必须有: 抖音/外站源**没有原图**(redian 才有), 之前正文 0 图直投,
      草稿里是一整屏干文字, 与本项目"配图强制"的原则自相矛盾。
      卡里只放稿件已有的小节标题, 编造风险为零。
    失败(没装 Pillow / 取不到小节)返回空列表, 上层退回"无图"老行为。
    """
    lines = _card_entries(out)
    if not lines:
        return []
    try:
        from core.cover import make_card
    except Exception:  # noqa: BLE001
        return []
    p = _outputs() / "_cards" / key / "01_内容速览.jpg"
    got = make_card(out.title, lines, p, "内容速览")
    return [got] if got else []


#: 定点修复时的"软匹配"归一: 全角 → 半角(1:1 映射, 长度不变, 偏移可直接回原文)。
_FOLD = str.maketrans({
    "：": ":", "，": ",", "。": ".", "！": "!", "？": "?", "；": ";",
    "（": "(", "）": ")", "“": '"', "”": '"', "‘": "'", "’": "'", "　": " ",
})


def _match_span(hay: str, needle: str) -> tuple[int, int] | None:
    """在 hay 里找 needle, 容忍空白和全半角标点差异。

    ★ 为什么不能只用 `needle in hay`: 定点润色是模型返回"原句 → 新句",
      只要模型把中文逗号写成英文逗号、或改了空格, 精确匹配就静默失效,
      日志里还只显示"成功了 N 句", 看起来像修了、其实没修。
    归一后仍按字符 1:1 映射回原文偏移, 所以替换不会吞掉相邻文字。
    """
    if not hay or not needle:
        return None
    i = hay.find(needle)
    if i >= 0:
        return i, i + len(needle)

    # 归一: 先全角转半角(长度不变), 再按"非空白字符"建立索引
    folded = hay.translate(_FOLD)
    target = _WS_RE.sub("", needle.translate(_FOLD))
    if not target:
        return None
    idx = [k for k, ch in enumerate(folded) if not ch.isspace()]
    compact = "".join(folded[k] for k in idx)
    j = compact.find(target)
    if j < 0:
        return None
    return idx[j], idx[j + len(target) - 1] + 1


_WS_RE = re.compile(r"\s+")


def _replace_span_all(text: str, old: str, new: str) -> tuple[str, int]:
    """把 text 里所有能匹配到 old 的片段换成 new, 返回 (新文本, 换了几处)。

    匹配走 `_match_span`(容忍全半角/空白差异)。上限 20 处是防御性的:
    若模型返回的新句里又包含原句, 逐次替换可能来回打转。
    """
    out, pos, n = text, 0, 0
    while n < 20:
        span = _match_span(out[pos:], old)
        if not span:
            break
        a, b = pos + span[0], pos + span[1]
        out = out[:a] + new + out[b:]
        pos = a + len(new)
        n += 1
        if old and old in new:
            break
    return out, n


def _apply_polish(out, mapping: dict[str, str]) -> int:
    """把定点重写的结果套回稿件。

    安全底线: 重写后的句子如果丢了网盘链接占位符, 这一句宁可保持原样——
    链接是这篇稿唯一的变现入口, 不能为了"去AI味"把它弄丢。
    """
    applied, missed = 0, 0
    for old, new in mapping.items():
        if _PH_RE.findall(old) != _PH_RE.findall(new):
            continue
        hit = False
        for s in out.sections:
            if s.text:
                s.text, n = _replace_span_all(s.text, old, new)
                hit = hit or n > 0
            if s.items:
                new_items = []
                for item in s.items:
                    fixed, n = _replace_span_all(item, old, new)
                    new_items.append(fixed)
                    hit = hit or n > 0
                s.items = new_items
        if hit:
            applied += 1
        else:
            missed += 1
    if missed:
        _log(f"    · 定点修复 {missed} 句未能对齐(模型改了标点/措辞), 已跳过")
    return applied


def theme_plan(n: int, theme: str = "auto") -> list[str]:
    """多版出稿时按版本轮换排版主题, 让候选之间连视觉都能区分。

    theme="auto" → 依次取 green/blue/warm 循环; 显式指定则所有版本统一。
    """
    names = theme_names()
    if theme and theme != "auto":
        return [theme if theme in names else DEFAULT_THEME] * max(n, 1)
    return [names[i % len(names)] for i in range(max(n, 1))]


def _safe_name(s: str, n: int = 28) -> str:
    keep = [c for c in s if c not in '\\/:*?"<>|\n\r\t']
    name = "".join(keep).strip()
    # ★ 只滤字符还不够: 标题恰好是 "." / ".." 时, Path(outputs) / ".." 会逃出输出目录。
    #   概率低, 但一行判断就能堵住, 没有理由留口子。
    if name in ("", ".", ".."):
        return "untitled"
    return name[:n]


def _restore(out, placeholders: dict[str, str]) -> None:
    for s in out.sections:
        s.text = link_swap.restore_placeholders(s.text, placeholders)
        s.items = [link_swap.restore_placeholders(i, placeholders) for i in s.items]
    out.title = link_swap.restore_placeholders(out.title, placeholders)
    out.digest = link_swap.restore_placeholders(out.digest, placeholders)


def _enforce_links(out, mine: list[str]) -> tuple[int, list[str]]:
    """出稿前把稿件里**所有不是我们的**网盘链接换成我们的。

    为什么在出稿阶段做, 而不是留到投放时再查:
      投放时才发现 → 用户已经挑好稿、点了投递, 结果报错, 稿子作废、token 白花。
      链接没换干净是**数据问题**, 不是稿子写坏了, 能在出稿时自动归一就不该炸。

    返回 (换掉几处, 换完仍残留的)。仍残留只会在"一条我方链接都没有"时出现。
    """
    total = 0
    out.title, n1, r1 = link_swap.enforce(out.title, mine)
    total += n1
    remain: list[str] = list(r1)
    out.digest, n2, r2 = link_swap.enforce(out.digest, mine)
    total += n2
    remain += [u for u in r2 if u not in remain]
    for s in out.sections:
        if s.text:
            s.text, n, r = link_swap.enforce(s.text, mine)
            total += n
            remain += [u for u in r if u not in remain]
        if s.items:
            new_items = []
            for it in s.items:
                fixed, n, r = link_swap.enforce(it, mine)
                new_items.append(fixed)
                total += n
                remain += [u for u in r if u not in remain]
            s.items = new_items
    return total, remain


def _normalize_links(out) -> int:
    """校正盘名标签、去掉重复链接（见 link_swap.normalize_labels）。

    必须在 `_enforce_links` 之后跑：那时正文里的链接已经全部是我们自己的，
    盘名才可以根据真实域名来写，否则会把原文的盘名当成目标盘名。
    """
    seen: set[str] = set()
    changed = 0
    for s in out.sections:
        if s.text:
            s.text, n = link_swap.normalize_labels(s.text, seen)
            changed += n
            s.text, n = link_swap.clean_dangling_links(s.text)
            changed += n
        if s.items:
            items = []
            for it in s.items:
                fixed, n = link_swap.normalize_labels(it, seen)
                changed += n
                fixed, n = link_swap.clean_dangling_links(fixed)
                changed += n
                items.append(fixed)
            s.items = items
    return changed


def _fix_body_names(out, core: str) -> int:
    """统一正文里的资源称呼（把「整句标题」收敛成资源名）。见 titlecraft.clean_body_names。"""
    if not core:
        return 0
    changed = 0
    for s in out.sections:
        if s.text:
            s.text, n = titlecraft.clean_body_names(s.text, core)
            changed += n
        if s.items:
            items = []
            for it in s.items:
                fixed, n = titlecraft.clean_body_names(it, core)
                changed += n
                items.append(fixed)
            s.items = items
    return changed


def _first_pass_rewrites(plan, *, cd, sw, art, mode, min_images, bench_note,
                         no_source: bool, extra_instruction: str,
                         concurrency: int, ref_note: str = "") -> list:
    """并发跑多版的**首次**洗稿, 返回与 plan 同序的 RewriteOutput / Exception。

    ★ 只并发第一次调用。原创度不过关的重写、定点润色仍然按版本串行 ——
      那些是低频分支, 并发反而让日志和 token 归属更难看清。
    ★ 洗稿耗时几乎全在等 LLM, 3 版并发能把单篇 wall clock 从 ~3T 压到 ~T。
    """
    from concurrent.futures import ThreadPoolExecutor

    def one(item):
        vstyle, temp = item
        return rewrite(
            title=cd.title, content=sw.text, placeholders=sw.placeholders,
            image_count=len(art.images), mode=mode, style=vstyle,
            extra_instruction=extra_instruction,
            temperature=None if temp is None else round(temp, 2),
            min_images=min_images,
            bench_note=bench_note,
            origin=cd.origin,
            no_source=no_source,
            ref_note=ref_note,
        )

    n = min(max(1, int(concurrency or 1)), len(plan))
    if n <= 1:
        out = []
        for item in plan:
            try:
                out.append(one(item))
            except Exception as e:  # noqa: BLE001 - 单版失败由调用方按版本处理
                out.append(e)
        return out

    results: list = [None] * len(plan)
    with ThreadPoolExecutor(max_workers=n, thread_name_prefix="rewrite") as ex:
        futs = {ex.submit(one, item): i for i, item in enumerate(plan)}
        for f, i in futs.items():
            try:
                results[i] = f.result()
            except Exception as e:  # noqa: BLE001
                results[i] = e
    return results


def _preflight(cd: Candidate, account_id: int, allow_blocked: bool) -> tuple[int, bool]:
    """出稿前置闸: 号归一 → 内容红线 → 出口隔离。

    返回 (归一后的 account_id, 是否继续)。False = 这篇不该出稿, 调用方直接 `return []`。
    ★ 这三道都必须放在**抓 mp 之前**, 否则会白花 token 写一篇注定不能发的稿。
    """
    # ★ account_id=0(CLI"没指定")归一成默认号的真实 id: 任务归属、防重投登记、
    #   按号进度全部落真号, 不停留影子号 0(与 decider.apply / dispatch 同步归一)。
    if not account_id:
        account_id = draft_sink._target_id(0)
    # 0) 内容红线: 影视/短剧/文档搬运一律不出稿(见 pipeline/filters.py)
    #    ★ 必须在这里也拦一道 —— `main.py run` / `douyin --run` 走的是 batch(),
    #      直接拿候选列表, **根本不经过 decider**, 所以只在 decider 拦会被绕过。
    ban = filters.blocked_reason(cd.title)
    if ban and not allow_blocked:
        _log(f"  ✗ 跳过(内容红线): {ban} —— {cd.title[:44]}")
        return account_id, False
    # 0.1) 出口隔离: 多个在用号共用本机 IP 时按 EGRESS_GUARD 决定拦/提示。
    #      ★ 放在这里而不是只放 push_draft: `main.py run` 不投递时也会白花 token
    #        写一篇注定不能发的稿; 出稿前就挡掉更省。
    ok, egress_why = egress.guard(account_id, force=allow_blocked)
    if not ok:
        _log(f"  ✗ 跳过(出口隔离): {egress_why}")
        return account_id, False
    if egress_why and settings.egress_guard != "off":
        _log(f"  ! 出口隔离提示: {egress_why}")
    return account_id, True


def _load_article(cd: Candidate, min_chars: int) -> tuple[Article, bool, bool]:
    """抓原文并判定两个安全基准。返回 (art, no_source, basis_ok)。

    no_source: 抓取失败/降级后仍没有正文 —— 提示词必须禁止编造具体细节。
    basis_ok : 原文是否够长够全(仅 mp 全文且 ≥阈值), 决定 safe 能否自动投放。
    """
    # 1) 抓全文
    #    ★ 默认实时抓 mp —— 但 redian 已经采集过一次了, 能不能直接吃它的?
    #      实测: wechat_articles.content 2472 篇里 66% 不足 200 字, 是摘要不是全文,
    #      拿它洗稿信息量不够、原创度基准也偏短。所以默认不复用。
    #      打开 REUSE_REDIAN_CONTENT=1 后, content 达到 REUSE_MIN_CHARS 就直接用,
    #      一次 mp 请求都不发。代价是原创度分数会偏高(比对的是摘要不是完整原文)。
    if settings.reuse_redian_content and len(cd.content or "") >= settings.reuse_min_chars:
        art = Article(url=cd.url, title=cd.title, author=cd.author,
                      text=cd.content, source="redian缓存", word_count=len(cd.content))
        _log(f"  · 复用 redian 已采集正文 {art.word_count} 字(未访问 mp, "
             f"原创度基准偏短分数会偏高)")
    elif cd.origin and cd.origin != "redian":
        # ★ 非公众号源(抖音等): 根本没有"文章页"可抓, 硬抓只会超时+报错。
        #   直接用候选自带的素材卡。这类源没有原文, 只能写资源导购, 不许编内容细节
        #   —— 约束写在 prompts/rewrite.py 的 EXPAND 提示词里(靠 cd.origin 区分)。
        art = Article(url=cd.url, title=cd.title, author=cd.author,
                      text=cd.content, source=cd.origin, word_count=len(cd.content))
        _log(f"  · 非公众号源({cd.origin}), 使用素材卡 {art.word_count} 字, 不抓 mp")
    else:
        try:
            art = fetch_article(cd.url)
        except FetchError as e:
            art = Article(url=cd.url, title=cd.title, author=cd.author,
                          text=cd.content, source="redian", word_count=len(cd.content))
            _log(f"  ! 抓取降级到 redian 摘要: {e}")

    if art.word_count < min_chars:
        art.text = (art.text + "\n" + (cd.content or "")).strip()
        art.word_count = len(art.text)
    _log(f"  正文 {art.word_count} 字 / 原文图 {len(art.images)} 张 / 源 {art.source}")

    # 1.5) 原文是否可信 —— 两个独立的安全判断, 都不能省:
    #   no_source: 抓取失败/降级后仍没有正文。以前这种稿子照样按"有原文"扩写,
    #              模型只凭标题就能编出参数和画面。必须让提示词知道"没有原文"。
    #   basis_ok : 原创度是"成稿 vs 原文"的比对。原文只有 200 字摘要时,
    #              照搬率天然偏低, 判 safe 只是"比得少", 不是"抄得少"。
    #              这种 safe 不能作为自动投放的依据(见 scheduler.auto_pick_best)。
    no_source = art.word_count < settings.min_source_chars
    if no_source:
        _log(f"  ! 正文仅 {art.word_count} 字, 视为没有原文: 提示词将禁止编造具体细节")
    basis_ok = (art.source == "mp" and art.word_count >= settings.orig_basis_min_chars)
    if not basis_ok and not no_source:
        _log(f"  · 原创度基准不可信(来源 {art.source}, {art.word_count} 字): "
             f"只有 mp 全文且 ≥{settings.orig_basis_min_chars} 字, "
             f"判出的 safe 才允许自动投放")
    return art, no_source, basis_ok


def _swap_links(cd: Candidate, art: Article, mine_list: list[str]):
    """把原文里的网盘链接换成我方占位符。返回 swap 结果(sw)。

    ★ 我方链接先过"是不是真链接"的筛: redian 的 my_pan_urls 里混着
      "⚠️源分享已被封(41031),未转存" 这类报错文本(实测 23 条), 拿它去替换
      会把别人的链接换成一段报错文字, 稿子直接废掉。
    mine_list 已在入口校验并保留(没有我方链接的稿不会走到这里)。
    """
    sw = link_swap.swap(art.text, art.html, cd.pan_urls, mine_list, use_placeholder=True)
    if not sw.placeholders and mine_list:
        sw.placeholders["[[LINK:0]]"] = mine_list[0]
    _log(f"  换链 {sw.replaced} 处 → 占位符 {len(sw.placeholders)} 个")
    if sw.leftover:
        if not mine_list:
            # 有别人的链、我方一条可用链接都没有 → 发出去就是给别人引流, 直接不出稿
            raise RuntimeError(
                f"正文里有 {len(sw.leftover)} 个他人网盘链接({sw.leftover[0][:60]}), "
                f"但我方没有可用链接, 已拒绝出稿(发出去等于替别人引流)"
            )
        _log(f"  ! 正文残留 {len(sw.leftover)} 个他人网盘链, 将在出稿前强制换成我方链接")
    if sw.notes:
        _log(f"  · 另有 {len(sw.notes)} 个未登记盘链已被兜底换成我方链接, 建议核对该资源是否对得上")
    return sw


def _build_context(cd: Candidate, sw, account_id: int, extra_instruction: str) -> dict:
    """构建洗稿提示词的全部上下文(对标 / 跨平台参考 / 同资源 / 记忆 / 标题工艺)。

    返回 dict, 由 process 解包使用。抽出来只为把"提示词素材收集"与"逐版出稿"
    两条关注点分开 —— 本函数没有任何写库副作用。
    """
    # 默认按原文字数自动选模式由调用方决定, 这里只负责素材。
    # 2.5) 对标画像: 同类内容在市场上是什么标题/多长/几个号在发
    bprof = benchmark.profile(cd)
    bench_note = benchmark.render(bprof)
    if bprof.enough:
        who = ("号: " + "、".join(bprof.bench_names[:3])) if bprof.bench_names else ""
        _log(f"  对标: 同类 {bprof.n_peers} 篇 / {bprof.n_benchmarks} 个对标号"
             f"{f' / 同源 {bprof.n_same_res} 篇' if bprof.n_same_res else ''}"
             f"{' / 阅读中位 ' + str(bprof.read_p50) if bprof.read_known else ' / 无阅读数'}"
             + (f" · {who}" if who else ""))
    else:
        _log(f"  对标: 同类仅 {bprof.n_peers} 篇, 样本不足, 不注入参考")

    # 2.6) 跨平台同行参考(抖音/B站/微博/小红书): 只进 prompt, 不参与打分。
    #      ★ 数据新鲜度差异很大(抖音/B站活跃, 微博停在 10-01), 旧数据会在
    #        ref_note 里明确标注"数据较旧", 不假装是当下热度。
    refprof = reference.profile(cd, days=settings.reference_days,
                                limit=settings.reference_limit)
    ref_note = reference.render(refprof)
    if refprof.enough:
        _log(f"  跨平台参考: {refprof.summary()}")
    else:
        _log("  跨平台参考: 无同类数据, 不注入")

    # 2.7) 同资源允许多号发时, 给模型看"别的号已经用过的标题", 强制差异化。
    #      只给标题/摘要, 不给正文 —— 避免诱发照抄。跨号文字去重仍然开着。
    same_note = ""
    try:
        prev_same = db.same_resource_history(cd.res_key, cd.title, account_id)
    except Exception:  # noqa: BLE001
        prev_same = []
    if prev_same:
        titles = "；".join(f"「{(r['new_title'] or '')[:30]}」" for r in prev_same[:3])
        same_note = (
            "【同资源已在其它号发过】已用标题：" + titles +
            "。本次必须换一个完全不同的标题、开头和段落结构；"
            "不得复用上面的标题，也不得出现与其连续 10 字以上相同的句子；"
            "换一个切入角度（价格 / 使用场景 / 避坑 / 对比等）。"
        )
        _log(f"  同资源已在其它号发过 {len(prev_same)} 次 → 强制差异化标题/正文")
    # ★ 数据记忆：把同类高阅读标题的句式/节奏带进 prompt（只学模式，禁止照抄）。
    try:
        from pipeline import memory as _memory
        mem_hint = _memory.prompt_hints(cd.title, cd.pan_urls)
    except Exception:  # noqa: BLE001 - 记忆失败不能拖垮出稿
        mem_hint = ""
    # ★ 标题工艺（2026-10-27）：约 90% 的阅读来自公众号主页，读者只看标题决定点不点。
    #   资源稿的标题必须保留资源名 + 动作词，否则模型会写成"值不值得/适合谁"
    #   这类评测标题，主页列表里根本认不出是什么资源。
    is_resource = bool(cd.pan_urls or cd.my_pan_urls or sw.placeholders)
    tcore = titlecraft.resource_name(cd.title) if is_resource else ""
    tprof = titlecraft.profile(account_id) if is_resource else titlecraft.TitleProfile()
    title_hint = ""
    if is_resource:
        title_hint = titlecraft.render_hint(account_id, cd.title, tprof,
                                           require_entry=True)
        if tprof.n:
            _log(f"  标题规律: {tprof.summary()}")
    base_extra = (extra_instruction + "\n" + same_note + "\n" + mem_hint
                  + "\n" + title_hint).strip()
    return {"bprof": bprof, "bench_note": bench_note,
            "refprof": refprof, "ref_note": ref_note,
            "tcore": tcore, "tprof": tprof, "is_resource": is_resource,
            "base_extra": base_extra}


def _resolve_cover(*, art, cookie_acct, can_local_img, cd, no, tcore, is_resource,
                   out, d, slug) -> str:
    """出稿封面: 只允许"能和本文对应"的来源。

      ① 原文封面（mp 页 msg_cdn_url，天然就是这篇文章的封面）
      ①.5 原文封面裁成 2.35:1 后重新上传（去边、统一比例）
      ② 同资源 / 高相似文章封面（不跨类目）
      ③ 本地按标题生成封面并上传 CDN
    ★ 不再从成品 HTML 抠"正文首图"当封面：实测首图常是关注横幅/网盘二维码/
      从别处借来的配图，和文章对不上。
    """
    cover = art.cover
    if cover.startswith(("http://", "https://")) and cookie_acct:
        # ★ 判据是**真实像素比例**，不是来源域名：qpic 里也有 1:1 方图，
        #   qlogo 才全是合格横图。方图裁成 2.35:1 只剩中间一条（保留 43%），
        #   不如按标题重新生成 —— 后者封面上的字一定和本文对得上。
        from pipeline import image_pick
        prepared = image_pick.prepare_cover(cookie_acct, cover)
        if not prepared:
            _log(f"  · v{no} 原封面非 2.35:1 且裁切损失过大, 改按标题生成")
            cover = ""
        else:
            if prepared != cover:
                _log(f"  · v{no} 封面已按 2.35:1 裁切并上传")
            cover = prepared
    if cover and not cover.startswith(("http://", "https://")) and not can_local_img:
        _log(f"  · v{no} 本地封面无法上传, 改为借同题材 CDN 封面")
        cover = ""
    if not cover and settings.cover_borrow:
        picked = cover_pick.best_cover(
            cd, days=settings.cover_borrow_days,
            limit=settings.cover_borrow_limit,
            min_read=settings.cover_borrow_min_read,
            allow_category=False)
        if picked.ok:
            cover = picked.url
            _log(f"  · v{no} 封面: {picked.note}")
    if not cover:
        # 最后兜底：本地生成一张 2.35:1 的品牌封面；cookie 路线先传 CDN。
        # 标题用**资源名**而不是整句标题 —— 900x383 的封面上塞不下 30 个字，
        # 塞满的结果是把 "WinDynamicDesktop" 和 "Tiny11 Builder" 拦腰截断。
        from core.cover import make_cover
        cover_title = (tcore if is_resource and 3 <= len(tcore) <= 18
                       else out.title) or out.title
        cp = make_cover(cover_title, d / f"{slug}_cover.jpg", out.digest[:20])
        if cp and cookie_acct:
            try:
                data = Path(cp).read_bytes()
            except Exception:  # noqa: BLE001
                data = b""
            r = mp_draft.upload_cdn_image(cookie_acct, data, Path(cp).name) if data else None
            if r and r.ok:
                cover = r.media_id
                _log(f"  · v{no} 已生成并上传封面（2.35:1）")
            else:
                _log(f"  · v{no} 封面生成成功但上传失败 → 投放时会借同号已有封面")
        elif cp:
            cover = str(cp)
            _log(f"  · v{no} 已生成封面: {Path(cp).name}")
    return cover


def _draft_route(account_id: int) -> tuple[bool, object]:
    """这个号走哪条投放路线 —— 决定本地图能不能直接落地。

    cookie 路线也能传本地图（新接口 /cgi-bin/uploadimg2cdn），只是要多一步
    "先上传拿 CDN URL"；官方路线可直接用本地路径。返回 (can_local_img, cookie_acct)。
    ★ 纯读：route_of / mp_store.get 都只查库，不改状态。
    """
    can_local_img = draft_sink.route_of(account_id) != "cookie"
    cookie_acct = None
    if not can_local_img:
        from publishers import mp_store

        cookie_acct = mp_store.get(int(account_id))
    return can_local_img, cookie_acct


def _ensure_body_images(*, out, cd, no: int, vimages: list[str],
                        min_images: int, cookie_acct) -> tuple[list[str], object, int, str]:
    """保证正文有图: 原文图 → 借图 → 速览卡。返回 (vimages, out, added, warn)。

    ★ 速览卡的 key 必须带版本号: 三版共用同一个文件名会互相覆盖，
      实测 0 图选题出多版时 v1 的 HTML 最终显示的是 v3 的卡。
    ★ 目标数不能超过手上真有的图数, 否则会报"低于目标 N 张"的假告警。
      重写重试(attempt=1)时 vimages 已经是上一轮生成的卡, 不夹这一下就会
      拿配置值去比, 日志里凭空多一条警告。
    """
    want_n = min_images or settings.min_images
    if not vimages and cookie_acct and settings.body_image_borrow:
        # 原文 0 图：先从同资源/同类高阅读文章借图（下载→去水印→上传 CDN）
        from pipeline import image_pick

        borrowed = image_pick.borrow_body_images(
            cookie_acct, cd, limit=settings.body_image_borrow_limit)
        if borrowed:
            vimages = borrowed
            _log(f"  · v{no} 原文无图 → 借到 {len(borrowed)} 张正文图(已去水印)")
    if not vimages:
        cards = _fallback_cards(out, f"{cd.article_id}_{cd.origin or 'src'}_v{no}")
        if cards and cookie_acct:
            # cookie 路线：先把本地卡传到微信 CDN（uploadimg2cdn），
            # 拿到的外链和原文 CDN 图一样能直接进正文。
            uploaded = []
            for cp in cards:
                try:
                    data = Path(cp).read_bytes()
                except Exception:  # noqa: BLE001
                    continue
                r = mp_draft.upload_cdn_image(cookie_acct, data, Path(cp).name)
                if r.ok:
                    uploaded.append(r.media_id)
            if uploaded:
                vimages = uploaded
                _log(f"  · v{no} 原文无图 → 已生成并上传 {len(uploaded)} 张速览卡")
            else:
                _log(f"  · v{no} 速览卡上传失败 → 本篇无正文图")
        elif cards:
            vimages = cards
            _log(f"  · v{no} 原文无图 → 已生成 {len(cards)} 张内容速览卡")
    if vimages:
        want_n = min(want_n, len(vimages))
    out, added, warn = ensure_images(out, vimages, want_n)
    return vimages, out, added, warn


def _apply_title_craft(*, out, cd, account_id: int, tprof, no: int,
                       slot: int) -> None:
    """标题校准 + 正文资源称呼统一。就地改 out。

    ★ 提示词约束是"软"的，模型经常把资源名/动作词写丢，这里做确定性修补；
      slot 随重试递增，避免两版标题一样。
    """
    fixed_title, t_issues = titlecraft.apply(
        out.title, cd.title, account_id, tprof, slot=slot, require_entry=True)
    if t_issues:
        _log(f"  · v{no} 标题校准({'; '.join(t_issues)}) → 「{fixed_title}」")
        out.title = fixed_title


def _write_variant(*, out, vimages: list[str], vtheme: str, cd: Candidate,
                   no: int) -> tuple[Path, str, str]:
    """排版 + 落盘。返回 (输出目录, slug, html)。

    ★ 封面不在这里算：它需要原文/账号路线等上下文，由调用方随后解析并按 Task 落库，
      投放时直接复用，不再从 HTML 首图猜（否则会配错图）。
    """
    md = formatter.to_markdown(out, vimages)
    html = formatter.to_html(out, vimages, vtheme)
    prev = formatter.preview_html(out, vimages, vtheme)

    slug = f"v{no}_{cd.article_id}_{int(time.time())}"
    d = _outputs() / _safe_name(out.title)
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{slug}.md").write_text(md, encoding="utf-8")
    (d / f"{slug}.html").write_text(html, encoding="utf-8")
    (d / f"{slug}_preview.html").write_text(prev, encoding="utf-8")
    return d, slug, html


@dataclass
class _RunCtx:
    """一次出稿（跨多版、跨重试）共享的不可变上下文 + 少量可变状态。

    ★ 纯数据容器：抽出来是为了让"洗稿重试"和"质检报告"两段不必各自拖着
      十几个参数；不引入任何新的控制流。
    """
    cd: Candidate
    sw: object                      # link_swap.swap 的结果（含 placeholders）
    art: Article
    mine_list: list[str]
    account_id: int
    mode: str
    min_images: int
    bench_note: str
    ref_note: str
    base_extra: str
    no_source: bool
    basis_ok: bool
    is_resource: bool
    tcore: str
    tprof: object
    refprof: object
    bprof: object
    cookie_acct: object
    # ↓ 可变状态：首版/重试之间要保留（正文图、骨架压缩 token 余额）
    vimages: list[str] = field(default_factory=list)
    pre_left: int = 0


@dataclass
class _RewriteResult:
    out: object
    orig: object
    flavor: object
    dup_hit: object
    title_ban: str | None
    draft_text: str
    added: int
    warn: str


def _rewrite_with_retry(ctx: _RunCtx, *, vstyle: str, temp, i: int,
                        slot: int, first_out) -> _RewriteResult:
    """洗稿 + 闸门, 不过关自动重写一次。返回最后一次的产出与质检结果。

    ★ 闸门顺序不能改: 标题校准 → 成稿标题红线 → 跨平台/对标撞车 → 配图 →
      链接归一 → 原创度 → AI 味 → 历史去重。每一步都依赖前一步的产物。
    ★ 重试只针对"真的不合格"，attempt==1 时无条件 break —— 否则模型怎么改都
      不过关时会无限循环烧 token。
    ★ i 是**全局版本号**(`base_no + 槽位`, 只用于日志/落库/slug)，slot 是**本轮
      plan 内的下标**(从 1 开始)。`first_out` 是按本轮 plan 排列的，必须用 slot 取，
      绝不能拿全局版本号当索引 —— 见下面 2026-11-24 事故注释。
    """
    cd, sw, art = ctx.cd, ctx.sw, ctx.art
    vimages = ctx.vimages
    out, orig, added, warn = None, None, 0, ""
    title_ban: str | None = None
    dup_hit = None
    draft_text = ""
    for attempt in range(2):
        extra = ctx.base_extra
        if attempt == 1:
            extra = (extra + " " if extra else "") + (
                "【重要】上一版不过关, 必须彻底重来: "
                "换一套完全不同的句式、段落组织与切入角度; "
                "不允许出现任何与原文连续 10 字以上相同的句子; "
                "也不许和自己以往发过的稿子用同一套说法与举例顺序; "
                "标题必须完全另起, 不得沿用原文或任何同类文章的标题写法与句式; "
                "标题里不要出现页数、电子书、资料包、PDF搬运等会被判为文档搬运的词。"
            )
        if attempt == 0 and first_out:
            # ★ 2026-11-24 事故: 这里原来写的是 `first_out[i - 1]`, 而调用方传进来的
            #   i 是 `base_no + 槽位`。`base_no = next_variant_no(article_id) - 1`,
            #   也就是**历史最大版本号**。文章失败一次 → 下次 base_no 变大 →
            #   i 越界 → IndexError('list index out of range') → 这版直接判失败 →
            #   版本号再变大 …… 形成死循环：任何重试过的文章**永远出不了稿**，
            #   每轮还照烧一遍 LLM token。
            #   实测：麦穗(article 14326) variant_no 滚到 8、duangduang(13228) 滚到 18，
            #   连续 20 条任务全是同一个错误。
            #   first_out 只有 len(plan)(2~3) 项，索引必须是本轮槽位 slot-1。
            out = first_out[slot - 1]
            if isinstance(out, Exception):
                raise out
        else:
            out = rewrite(
                title=cd.title, content=sw.text, placeholders=sw.placeholders,
                image_count=len(art.images), mode=ctx.mode, style=vstyle,
                extra_instruction=extra,
                temperature=None if temp is None else round(temp + 0.15 * attempt, 2),
                min_images=ctx.min_images,
                bench_note=ctx.bench_note,
                origin=cd.origin,
                no_source=ctx.no_source,
                ref_note=ctx.ref_note,
            )
        if ctx.pre_left:
            # 骨架压缩的 token 记到第一个成功的版本上, 不能凭空消失
            out.tokens += ctx.pre_left
            ctx.pre_left = 0
        _restore(out, sw.placeholders)
        # ★ 标题校准：模型经常把资源名/动作词写丢。提示词约束是"软"的，
        #   这里做一道确定性修补；重试时换一个后缀，避免两版标题一样。
        if ctx.is_resource:
            _apply_title_craft(out=out, cd=cd, account_id=ctx.account_id,
                               tprof=ctx.tprof, no=i, slot=(i - 1) + attempt)
            nname = _fix_body_names(out, ctx.tcore)
            if nname:
                _log(f"  · v{i} 正文资源称呼统一为「{ctx.tcore}」({nname} 处)")
        # ★ 源标题放行不等于成稿标题放行: 模型会把原文里的"388页"写进新标题,
        #   于是选题阶段没命中"文档搬运", 成稿却已经是搬运类标题。
        #   必须在出稿前用同一套红词再扫一遍新标题。
        title_ban = filters.blocked_reason(out.title)
        # 与跨平台参考标题撞车 —— 模型刚看过抖音/B站/微博的示例标题,
        # 很容易顺手沿用其中一段; 与对标号撞车同理, 必须回检。
        # ignore=tcore: 资源名是真相，不是撞车。不剔除的话，系统会逼模型
        # 把「演唱会座位模拟器」改掉，等于主动放弃搜索入口。
        ref_seg, ref_n = reference.title_clash(out.title, ctx.refprof,
                                               ignore=ctx.tcore)
        # 原文 0 图(抖音等外站源): 用稿件自己的小节生成一张速览卡垫底,
        # 否则正文全程无图。必须在 ensure_images 之前塞进 vimages。
        vimages, out, added, warn = _ensure_body_images(
            out=out, cd=cd, no=i, vimages=vimages,
            min_images=ctx.min_images, cookie_acct=ctx.cookie_acct)
        # 出稿前最后一道: 任何不是我们的网盘链接就地换成我们的
        fixed, remain = _enforce_links(out, ctx.mine_list)
        if fixed:
            _log(f"  · v{i} 强制归一 {fixed} 处非我方网盘链接 → 全部换成我方链接")
        # 盘名校正/重复链接清理：必须在换链之后做（按真实域名写盘名）
        nlabel = _normalize_links(out)
        if nlabel:
            _log(f"  · v{i} 修正 {nlabel} 处盘名标签/重复链接")
        if remain:
            raise RuntimeError(
                f"正文里仍有 {len(remain)} 个不是你的网盘链接({remain[0][:60]}), "
                f"且我方没有可用链接 —— 发出去等于替别人引流, 已拒绝出稿"
            )

        draft_text = _draft_plain(out)
        orig = originality.check(draft_text, art.text)
        # ★ 基准不可信时不能给 safe: redian 摘要是 200 字, 成稿 1000 字,
        #   12-gram 照搬率的分子天然很小。这不是"原创度高", 是"没得比"。
        #   降级为 review 后, scheduler.auto_pick_best 不会自动投放它。
        if not ctx.basis_ok and orig.level == "safe":
            orig.level = "review"
            _log(f"  · v{i} 原创度基准不可信({art.source}, {art.word_count} 字), "
                 f"不足以判 safe → 降级为 review(需人工确认)")
        flavor = aiflavor.check(draft_text)
        # 与自己全部历史稿比对 —— 撞车就重写一次, 不是只提示
        # 注: cross_account 由 CROSS_ACCOUNT_DEDUP 控制(默认跨账号也比,
        #     自己抄自己哪怕发在不同号, 平台照样能关联到同一主体)
        dup_hit = dedup.find(draft_text, out.title,
                             exclude_article_id=cd.article_id, account_id=ctx.account_id,
                             cross_account=settings.cross_account_dedup)
        # 与对标号标题撞车 —— dedup 只比"自己发过的", 比不到"别人发过的",
        # 这个盲区只能在这里补: 模型刚看过对标标题, 很容易顺手写成一样的
        clash_seg, clash_n = benchmark.title_clash(out.title, ctx.bprof,
                                                   ignore=ctx.tcore)
        if ((orig.level != "risk" and dup_hit is None
             and clash_n < benchmark.CLASH_CHARS
             and ref_n < reference.CLASH_CHARS and not title_ban)
                or attempt == 1):
            if clash_n >= benchmark.CLASH_CHARS:
                _log(f"  ! v{i} 标题仍与对标号有 {clash_n} 字重合({clash_seg}), "
                     f"已到重试上限, 出稿后建议人工改标题")
            if ref_n >= reference.CLASH_CHARS:
                _log(f"  ! v{i} 标题仍与跨平台参考有 {ref_n} 字重合({ref_seg}), "
                     f"已到重试上限, 出稿后建议人工改标题")
            break
        why: list[str] = []
        if orig.level == "risk":
            why.append(f"原创度 {orig.score} 分(疑似照搬)")
        if title_ban:
            why.append(f"成稿标题命中内容红线({title_ban})")
        if ref_n >= reference.CLASH_CHARS:
            why.append(f"标题与跨平台参考重合 {ref_n} 字「{ref_seg}」")
        if dup_hit is not None:
            why.append(dup_hit.note())
        if clash_n >= benchmark.CLASH_CHARS:
            why.append(f"标题与对标号重合 {clash_n} 字「{clash_seg}」")
        _log(f"  ! v{i} {' / '.join(why)}, 自动重写一次")

    ctx.vimages = vimages
    return _RewriteResult(out=out, orig=orig, flavor=flavor, dup_hit=dup_hit,
                          title_ban=title_ban, draft_text=draft_text,
                          added=added, warn=warn)


def _draft_plain(out) -> str:
    """成稿正文的纯文本拼接（章节正文 + 条目）。质检全部基于它。"""
    return " ".join([s.text for s in out.sections]
                    + [x for s in out.sections for x in s.items])


def _polish_and_report(ctx: _RunCtx, *, out, draft_text: str, flavor, comp,
                       orig, t: Task, no: int) -> tuple[str, object, object]:
    """定点修复 AI 味/合规词 + 打印质检报告 + 事实核对。返回 (draft_text, flavor, comp)。

    ★ 整篇重写会把写好的段落改坏, 所以只把命中的那几句交给模型改,
      一次调用同时修两类问题。
    ★ 事实核对只对 mp 全文做: redian 摘要/外站素材卡本身就是残缺的,
      拿它当基准会把"原文没写到的正常信息"误报成编造。
    """
    # 3.5) 定点修复(AI味 + 合规极限词)
    fix: list = []
    if flavor.level != "clean" and flavor.hard_count:
        fix += aiflavor.locate(draft_text, limit=8)
    if not comp.ok:
        fix += compliance.locate(draft_text, limit=8)
    seen_fix: set[str] = set()
    fix = [s for s in fix if not (s.sentence in seen_fix or seen_fix.add(s.sentence))]
    if fix:
        mapping, tk = deai_polish(fix)
        applied = _apply_polish(out, mapping)
        if applied:
            out.tokens += tk
            draft_text = _draft_plain(out)
            flavor = aiflavor.check(draft_text)
            comp = compliance.check(draft_text)
            _log(f"  · v{no} 定点修复 {applied}/{len(fix)} 句 → "
                 f"{aiflavor.report(flavor)} | {compliance.report(comp)}")

    _log(f"  · v{no} {originality.report(orig)} | {aiflavor.report(flavor)} | "
         f"{compliance.report(comp)}")
    # 3.6) 事实核对: 成稿里的规格/书名/提取码, 原文里到底有没有。
    #      只告警不自动改 —— 要人判断是"原文没写全"还是"模型编的"。
    if ctx.art.source == "mp" and not ctx.no_source:
        fc = facts.check(draft_text, (ctx.art.text or "") + "\n" + (ctx.cd.title or ""))
        if fc.checked:
            t.facts = ",".join(fc.unknown)
            t.facts_missing = ",".join(fc.missing)
        if fc.unknown or fc.missing:
            _log(f"  ! v{no} {facts.report(fc)} —— 投草稿前请人工确认")
    if flavor.level == "heavy":
        _log(f"  ! v{no} AI 味偏重, 建议人工润色后再发")
    qn = quality.check(out)
    if qn:
        _log(f"  ! v{no} 结构提示: {quality.report(qn)}")
    if not comp.ok:
        _log(f"  ! v{no} 合规提醒(发布前必须处理): {compliance.report(comp)}")
    return draft_text, flavor, comp


def process(
    cd: Candidate,
    variants: int = 1,
    style: str = "auto",
    push: bool = False,
    extra_instruction: str = "",
    min_chars: int = 120,
    theme: str = "auto",
    force_mode: str = "auto",
    account_id: int = 0,
    allow_blocked: bool = False,
) -> list[Task]:
    """处理一篇; variants>1 时出多版供挑选(文字风格 + 排版主题双重区分)。返回每版对应的 Task。"""
    # 0) 前置闸: 号归一 / 内容红线 / 出口隔离
    account_id, keep = _preflight(cd, account_id, allow_blocked)
    if not keep:
        return []
    # 0.5) 没有我方链接的资源稿直接拒绝 —— 发出去等于替别人引流, 也白花 token。
    #      ★ decider 已经用 blocks 拦了, 但 `main.py run` / `batch()` 不经过 decider;
    #        这里必须再兜一道, 而且要在抓 mp 之前就拦, 省一次请求。
    mine_list = link_swap.mine_links(cd.my_pan_urls)
    if not mine_list:
        if cd.my_pan_urls:
            _log(f"  ! redian 的 my_pan_urls 有值但不是可用链接"
                 f"({cd.my_pan_urls[0][:40]}), 按无链接处理")
        raise RuntimeError(
            "没有我方可用网盘链接(redian 的 my_pan_urls 为空或全是报错文本), "
            "已拒绝出稿; 请先在 redian 完成转存"
        )
    # 1) 抓全文 + 原文可信度判定
    art, no_source, basis_ok = _load_article(cd, min_chars)

    # 2) 换链 → 占位符
    sw = _swap_links(cd, art, mine_list)

    # 默认按原文字数自动选模式; 显式指定 force_mode 时以用户为准
    mode = force_mode if force_mode in ("rewrite", "expand") else (
        "rewrite" if art.word_count >= 800 else "expand")
    min_images = target_images(art.text, len(art.images))
    if min_images != settings.min_images:
        _log(f"  配图策略: 按选题类型上调 → 目标 {min_images} 张"
             f"(原文可用 {len(art.images)} 张)")
    # 2.5~2.7) 提示词上下文: 对标 / 跨平台参考 / 同资源 / 记忆 / 标题工艺
    ctx = _build_context(cd, sw, account_id, extra_instruction)
    bprof = ctx["bprof"]
    bench_note = ctx["bench_note"]
    refprof = ctx["refprof"]
    ref_note = ctx["ref_note"]
    tcore = ctx["tcore"]
    tprof = ctx["tprof"]
    is_resource = ctx["is_resource"]
    base_extra = ctx["base_extra"]

    plan = variant_plan(variants, lead=style) if variants > 1 else [(style, None)]
    tplan = theme_plan(len(plan), theme)
    base_no = db.next_variant_no(cd.article_id) - 1

    # ---- 多版并发: 先把首次洗稿并行跑掉, 再逐版做闸门/排版/落盘 ----
    first: list = []
    pre_left = 0
    conc = settings.variant_concurrency
    if len(plan) > 1 and conc > 1:
        # 骨架压缩只该做一次: 三版共用同一份要点。不预热的话三个线程会各压一遍,
        # 既多花 token, 又把"按内容缓存"的意义抵消掉。
        if (settings.skeleton_enabled and mode == "expand"
                and len(sw.text or "") >= settings.skeleton_min_chars):
            try:
                from pipeline import rewriter as _rw

                _brief, pre_left = _rw._skeleton_brief(cd.title, sw.text, mode)
            except Exception:  # noqa: BLE001 - 预热失败不影响正常调用
                pre_left = 0
        _log(f"  · {len(plan)} 版并发洗稿(并发数 {min(conc, len(plan))})")
        first = _first_pass_rewrites(
            plan, cd=cd, sw=sw, art=art, mode=mode, min_images=min_images,
            bench_note=bench_note, no_source=no_source,
            extra_instruction=base_extra, concurrency=conc,
            ref_note=ref_note)

    # ★ 本地图能不能落地, 取决于这个号走哪条投放路线。
    can_local_img, cookie_acct = _draft_route(account_id)
    # 跨版本共享的上下文；vimages / pre_left 在版本之间是有状态的（按版错图、
    # 骨架 token 只记一次），所以放在同一个容器里逐版传递。
    run = _RunCtx(
        cd=cd, sw=sw, art=art, mine_list=mine_list, account_id=account_id,
        mode=mode, min_images=min_images, bench_note=bench_note,
        ref_note=ref_note, base_extra=base_extra, no_source=no_source,
        basis_ok=basis_ok, is_resource=is_resource, tcore=tcore, tprof=tprof,
        refprof=refprof, bprof=bprof, cookie_acct=cookie_acct,
        pre_left=pre_left,
    )

    tasks: list[Task] = []
    for i, (vstyle, temp) in enumerate(plan, 1):
        no = base_no + i
        vtheme = tplan[i - 1]
        # 多版共用同一批图会让几版"看起来一样", 按版本错开起始图
        vimages = _rotate(art.images, i - 1)
        t = Task(article_id=cd.article_id, variant_no=no, style=vstyle, theme=vtheme, mode=mode,
                 account_id=account_id, kind="resource",
                 src_title=cd.title, src_url=cd.url, src_author=cd.author,
                 src_chars=0 if no_source else art.word_count,
                 src_kind=art.source or "")
        db.upsert_task(t)
        try:
            # 3) 洗稿 + 闸门(不过关自动重写一次)
            # no=全局版本号(日志/落库/slug)，i=本轮 plan 内下标(first_out 索引用)
            r = _rewrite_with_retry(run, vstyle=vstyle, temp=temp, i=no,
                                    slot=i, first_out=first)
            # 重试一次后新标题仍踩内容红线 → 这一版直接判失败, 不落盘也不投放。
            # 宁可少一版, 也不要把"文档搬运"标题送进草稿箱。
            if r.title_ban:
                raise RuntimeError(
                    f"成稿标题仍命中内容红线: {r.title_ban} —— 已拒绝出稿, 请换标题重跑")
            out, orig, added, warn = r.out, r.orig, r.added, r.warn
            dup_hit = r.dup_hit
            draft_text = r.draft_text
            # 3.5~3.6) 定点修复 + 质检报告 + 事实核对
            draft_text, flavor, comp = _polish_and_report(
                run, out=out, draft_text=draft_text,
                flavor=r.flavor, comp=compliance.check(draft_text),
                orig=orig, t=t, no=no)
            n_img = count_images(out)
            if added:
                _log(f"  · v{no} 补插配图 {added} 张 → 共 {n_img} 张")
            if warn:
                _log(f"  ! v{no} {warn}")

            # 4) 空壳防护: LLM 偶发返回空 sections, 必须在补链接/出稿之前拦住,
            #    否则"只有一行获取地址"的稿子会被当成正常稿投进草稿箱
            if len(out.sections) == 0 or sum(len(s.text) for s in out.sections) < MIN_DRAFT_CHARS:
                raise RuntimeError(
                    f"洗稿结果为空/过短(sections={len(out.sections)}, "
                    f"正文 {sum(len(s.text) for s in out.sections)} 字), 已判失败"
                )

            # 4.5) 去重硬闸: 重写一次仍然和历史稿雷同 → 直接判重, 不落盘也不投放。
            #      以前只是打一行警告, 结果是"提示了但照样投出去", 等于没拦。
            if dup_hit is not None:
                t.new_title = out.title
                t.word_count = len(draft_text)
                t.dup = f"{dup_hit.article_id}:{dup_hit.jaccard:.2f}"
                t.status = "dup"
                t.error = dup_hit.note()
                _log(f"  ✗ v{no} {dup_hit.note()} —— 判重, 不出稿")
                db.upsert_task(t)
                tasks.append(t)
                continue

            # 5) 链接自检 —— 用归一化比对, 否则 "https://pan.quark.cn/s/x" 被模型
            #    写成 "pan.quark.cn/s/x" 时会误判成"链接丢了", 文末又补一遍(重复)
            joined = _draft_plain(out)
            present = {link_swap.pan_identity(u) for u in link_swap.find_pan_links(joined)}
            missing = [u for u in sw.placeholders.values()
                       if u and link_swap.pan_identity(u) not in present]
            if missing:
                # 用 `[获取]` 前缀走 CTA 卡, 与模型正常写出的获取方式视觉一致;
                # 否则同一篇里会出现"一张醒目卡 + 一行裸链接"两种样式。
                out.sections.append(Section(
                    type="paragraph", text="[获取] 获取地址：" + " ".join(missing)))
                _log(f"  ! v{no} {len(missing)} 个链接未出现, 已补文末")

            d, slug, html = _write_variant(
                out=out, vimages=vimages, vtheme=vtheme, cd=cd, no=no)

            # ---- 封面: 只允许"能和本文对应"的来源 ----
            cover = _resolve_cover(
                art=art, cookie_acct=cookie_acct, can_local_img=can_local_img,
                cd=cd, no=no, tcore=tcore, is_resource=is_resource,
                out=out, d=d, slug=slug)

            t.new_title = out.title
            t.digest = out.digest
            # ★ 封面落库: 投放时直接复用, 不再从 HTML 首图猜(否则会配错图)。
            t.cover_url = cover or ""
            t.swap_count = sw.replaced
            t.image_count = n_img
            t.word_count = len(draft_text)
            t.orig_score = orig.score if orig else 0
            t.orig_level = (orig.level if orig else "")
            t.flavor_score = flavor.score if flavor else 0
            t.tokens = out.tokens
            t.compliance = comp.level
            # 记下我方链接, 投草稿前用它审计正文里有没有混进别人的盘链
            t.my_links = "\n".join(dict.fromkeys(u for u in sw.placeholders.values() if u))
            t.res_key = cd.res_key
            t.md_path = str(d / f"{slug}.md")
            t.html_path = str(d / f"{slug}.html")
            t.status = "rewritten"
            _log(f"  ✓ v{no} [{vstyle}/{formatter.theme_label(vtheme)}] {out.title} "
                 f"— {len(draft_text)}字 / {n_img}图 / {out.tokens}tok")

            if push:
                res = draft_sink.push_draft(
                    title=out.title, html=html, digest=out.digest,
                    cover=cover,
                    my_links=[u for u in sw.placeholders.values() if u],
                    account_id=account_id,
                    source=str(d / f"{slug}.html"),
                    article_id=int(cd.article_id or 0),
                )
                t.draft_media_id = res.media_id
                t.status = "drafted"
                # ★ 任务归属号回写成**真实投放号**: account_id 传 0(CLI 默认值)时
                #   push_draft 落到默认号, 不回写的话下面的 mark_pushed 登记的是 0,
                #   防重复投按真实号反查永远查不到 → 同一篇反复投进同一个号。
                #   scheduler.auto_pick_best 早就这么干了(UPDATE account_id=res.account_id),
                #   这里对齐。
                if res.account_id:
                    t.account_id = res.account_id
                _log(f"    ✓ {res.message}")

        except Exception as e:  # noqa: BLE001
            t.status = "failed"
            t.error = str(e)[:500]
            _log(f"  ✗ v{no} 失败: {e}")

        db.upsert_task(t)
        # ★ 投放成功后必须登记到 `pushed_accounts`。`dispatch.push_draft` 只**读**这个字段
        #   做防重复、从不写 —— 原先 runner/scheduler/nurture 三条自动路径全都没登记,
        #   于是 `cron --push` 每轮都查不到"已投过", 会把同一篇再投进同一个号。
        #   放在 upsert 之后是因为要拿 t.id。
        if t.draft_media_id and t.id:
            try:
                db.mark_pushed(t.id, t.account_id, t.draft_media_id, t.html_path)
            except Exception as e:  # noqa: BLE001
                _log(f"  ! 登记已投失败(不影响草稿本身, 但下轮可能重复投): {e}")
        tasks.append(t)

    # 多版之间互相比对: 三版长得一样就失去"供挑选"的意义
    if len(tasks) > 1:
        _warn_similar_versions(tasks)
    return tasks


def _warn_similar_versions(tasks: list[Task], threshold: float = 0.55) -> None:
    """版本两两比对用词重合度, 过高的提示(提示即可, 不自动重跑, 避免 token 浪费)。"""
    import itertools
    from pathlib import Path as _P

    texts: dict[int, str] = {}
    for t in tasks:
        if t.status == "rewritten" and t.md_path and _P(t.md_path).exists():
            texts[t.variant_no] = _P(t.md_path).read_text(encoding="utf-8")
    for a, b in itertools.combinations(sorted(texts), 2):
        o = originality.check(texts[a], texts[b])
        if o.jaccard >= threshold:
            _log(f"  ! v{a} 与 v{b} 用词重合 {o.jaccard:.0%}, 两版区分度不足, "
                 f"建议调高 temperature 或换风格重跑")


def batch(
    days: int = 7,
    limit: int = 3,
    keyword: str = "",
    only_swapped: bool = True,
    variants: int = 1,
    style: str = "auto",
    push: bool = False,
    extra_instruction: str = "",
    theme: str = "auto",
    force_mode: str = "auto",
    account_id: int = 0,
) -> list[Task]:
    done = db.processed_ids()
    cds = list_candidates(days=days, only_swapped=only_swapped, keyword=keyword,
                          limit=limit, exclude_ids=done)
    if not cds:
        _log("没有符合条件的候选(可能都已处理完)")
        return []
    # 内容红线预过滤: 在抓全文之前就剔掉, 省一次 mp 请求, 也让日志一眼看清
    kept = [c for c in cds if not filters.blocked_reason(c.title)]
    if len(kept) < len(cds):
        _log(f"  内容红线剔除 {len(cds) - len(kept)} 条(影视/短剧/文档搬运)")
    cds = kept
    if not cds:
        _log("候选全部命中内容红线, 本次不出稿")
        return []
    all_t: list[Task] = []
    for i, cd in enumerate(cds, 1):
        _log(f"\n[{i}/{len(cds)}] {cd.title[:40]} (评分 {cd.score})")
        all_t += process(cd, variants=variants, style=style, push=push,
                         extra_instruction=extra_instruction, theme=theme,
                         force_mode=force_mode, account_id=account_id)
        time.sleep(1.0)
    return all_t


def batch_douyin(
    min_shares: int = 500,
    days: int = 14,
    limit: int = 3,
    variants: int = 1,
    style: str = "auto",
    push: bool = False,
    account_id: int = 0,
) -> list[Task]:
    """抖音热转素材出稿 —— 与 `batch()` 唯一区别是候选来自 `sources/douyin_source.py`。

    ★ 为什么值得单独开一条: 公众号侧拿不到阅读数, 而抖音的 share_count 是真实热度
      (748 条线索里 693 条有转发数, 最高 9.4 万)。于是这里的选品逻辑是
      "转发最多 + 有我方盘链 + 还没写过", 比公众号侧的分数可靠得多。

    ★ 这类素材**没有原文**(只有标题+关键词), 走 expand 扩写, 提示词里会显式声明
      "不许编造视频内容"(见 prompts/rewrite.py::_source_warning)。
    """
    from sources import douyin_source as dy

    done = db.processed_ids()
    cds = dy.list_candidates(min_shares=min_shares, days=days, limit=limit,
                             exclude_ids=done)
    if not cds:
        _log("抖音源没有符合条件的候选(转发不达标 / 没有我方链 / 都写过了)")
        return []
    # 内容红线: 抖音这边命中率很高(实测 43 条里 22 条是短剧/影视,
    # 且大量标题只有剧名没有"短剧"二字, 靠"1-68集/第N季/无雾"这类特征抓)
    kept = [c for c in cds if not filters.blocked_reason(c.title)]
    if len(kept) < len(cds):
        _log(f"  内容红线剔除 {len(cds) - len(kept)} 条(影视/短剧为主)")
    cds = kept
    if not cds:
        _log("抖音候选全部命中内容红线, 本次不出稿")
        return []

    all_t: list[Task] = []
    for i, cd in enumerate(cds, 1):
        _log(f"\n[{i}/{len(cds)}] {cd.title[:40]} ({cd.repost} 转)")
        try:
            all_t += process(cd, variants=variants, style=style, push=push,
                             account_id=account_id)
        except Exception as e:  # noqa: BLE001 - 一篇失败不该让整批停
            _log(f"  ✗ 这条跳过: {e}")
            continue
        time.sleep(1.0)
    return all_t
