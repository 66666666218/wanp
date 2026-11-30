"""养号稿 —— 纯原创、正能量、不带任何网盘链接

为什么需要它
------------
一个号如果只发"资源帖"，平台侧的账号画像就是纯营销号，权重会掉、推荐会缩。
养号稿补的是"正常创作者"的内容底色：有人味、有观点、不推销、不导流。

三条硬约束（生成后逐条校验，不满足就换方向重生成）
--------------------------------------------------
1. **正文不许出现任何链接 / 二维码 / 联系方式 / 网盘关键词** —— 有一条就作废；
2. 不许有收益承诺、诱导关注分享（复用 compliance）；
3. 不能和自己历史稿（**跨账号**）雷同（复用 pipeline.dedup）。

频率由 `NURTURE_INTERVAL_DAYS` 控制（默认 3 天一篇），`status()` 负责回答"今天该不该出"。
"""
from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from config.settings import settings
from core import db
from core.cover import make_cover
from core.log import log as _log
from pipeline import aiflavor, compliance, dedup, filters, formatter
from pipeline.rewriter import RewriteError, RewriteOutput, Section, _extract_json, call_llm
from pipeline.runner import theme_plan


def _outputs() -> Path:
    p = Path(settings.output_dir)
    p.mkdir(parents=True, exist_ok=True)
    return p


def _safe_name(s: str, n: int = 28) -> str:
    keep = [c for c in s if c not in '\\/:*?"<>|\n\r\t']
    return ("".join(keep).strip() or "untitled")[:n]

# ---------------------------------------------------------------- 方向池
# 每个方向是一句话的"立意"，不是标题 —— 让模型自己找具体切口，避免篇篇长得像模板。
DIRECTIONS: list[tuple[str, str]] = [
    ("生活", "把一件很小的事坚持做下去，会悄悄改变一个人"),
    ("生活", "慢下来不是躺平，是给自己留出喘气的地方"),
    ("生活", "一个人的房间，藏着他对待生活的方式"),
    ("生活", "把日子过成自己的节奏，而不是别人的时间表"),
    ("职场", "把手头的事做干净，是一种很稀缺的能力"),
    ("职场", "被否定之后，怎么把情绪和事情分开处理"),
    ("职场", "真正的专业，是把复杂的事说得让人听懂"),
    ("职场", "不急着证明自己，先把基本功练厚"),
    ("成长", "读过的书不会立刻有用，但会在某天接住你"),
    ("成长", "承认自己普通，是变好的第一步"),
    ("成长", "与其焦虑十年后，不如把今天的事做完"),
    ("成长", "习惯的力量：每天二十分钟的复利"),
    ("人情", "对陌生人保持一点善意，成本很低"),
    ("人情", "和父母好好说话，是成年人的必修课"),
    ("人情", "朋友之间最舒服的关系，是不必时刻联系"),
    ("人情", "认真道谢和道歉，都不丢人"),
    ("城市", "清晨的菜市场，藏着一座城市最真实的温度"),
    ("城市", "楼下的修鞋摊，和那些不肯将就的手艺人"),
    ("城市", "下班路上的一点风景，够撑过一整周"),
    ("自然", "换季的时候，身体和心情都需要一点过渡"),
    ("自然", "养一盆植物，学会等待一件慢的事"),
    ("自然", "散步这件事，治好了很多想不通的问题"),
    ("手艺", "把一件东西修好，比买新的更让人踏实"),
    ("手艺", "认真做一顿饭，是成本最低的自我照顾"),
]

# 节气/节日彩蛋：到点自动插到候选最前面，比通用话题更有"当期感"
_SEASONAL: list[tuple[str, str, tuple[int, int]]] = [
    ("时节", "换季了，给生活做一点减法", (3, 15)),
    ("时节", "天冷了，人更需要一点热乎气", (11, 10)),
    ("时节", "新的一年，先从小事开始", (1, 1)),
    ("时节", "年中回头看：哪些事其实不值得焦虑", (6, 20)),
]

# ---------------------------------------------------------------- 硬约束校验
_FORBIDDEN = [
    (re.compile(r"https?://|www\.", re.I), "网址"),
    (re.compile(r"(?:pan|yun)\.(?:quark|baidu|xunlei|aliyundrive|123pan)\.", re.I), "网盘域名"),
    (re.compile(r"(加|扫)(我|一下)?\s*(微信|威信|vx|VX|QQ|群)"), "引导加好友"),
    (re.compile(r"(回复|后台发|私信)\s*[「\"']?[^\s，。]{0,12}[」\"']?\s*(获取|领取|拿)"), "关键词回复导流"),
    (re.compile(r"(提取码|网盘|云盘|资源包|下载地址|二维码)"), "资源/下载类字眼"),
    (re.compile(r"(点击|戳)\s*(下方|下面|阅读原文|链接)"), "导流点击"),
    (re.compile(r"\b(1[3-9]\d{9})\b"), "手机号"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), "邮箱"),
]


def check_clean(text: str) -> list[str]:
    """返回命中的违规项描述，空列表 = 干净。"""
    hits: list[str] = []
    for pat, label in _FORBIDDEN:
        if pat.search(text or ""):
            hits.append(label)
    return hits


@dataclass
class NurtureResult:
    task: db.Task | None = None
    message: str = ""
    direction: str = ""


def _row(r, key: str, default=None):
    """sqlite3.Row 用 []；测试里的 SimpleNamespace 用属性 —— 两种都认。"""
    try:
        return r[key]
    except (TypeError, KeyError, IndexError):
        return getattr(r, key, default)


def _seasonal_direction(now: datetime | None = None) -> tuple[str, str] | None:
    now = now or datetime.now()
    for cat, d, (m, day) in _SEASONAL:
        # 节令前后 5 天内算"当期"
        delta = abs((now.month - m) * 30 + (now.day - day))
        if delta <= 5:
            return cat, d
    return None


SYSTEM = """你是一位在公众号写了八年的中文作者，擅长写有细节、有温度、不说教的生活随笔。

写作要求：
1. 第一人称或身边的人和事，必须落到**具体的场景、动作、对话、数字**上；
2. 观点要克制，先讲事再讲理，结尾不喊口号、不总结"人生道理"；
3. 语言口语化，句子长短交错，不堆四字成语，不用"赋能/闭环/底层逻辑"这类词；
4. 不要写成鸡汤模板，不要用"愿你""共勉""点赞转发"这类结尾；
5. 全文严禁出现：任何网址、二维码、微信号、QQ、手机号、邮箱、网盘、下载、"回复关键词"、品牌推广；
6. 不要提自己是 AI，也不要解释写作思路。

只输出 JSON，不要任何多余文字：
{"title": "标题，18-26字，具体不生硬", "digest": "摘要，40-60字",
 "sections": [{"type":"paragraph","text":"正文段落"}]}

sections 里可以出现 {"type":"heading","text":"小标题","level":2}，
全文段落 6-10 段，合计约 %d 字。"""


def _build_user(direction: str, cat: str) -> str:
    return (f"请围绕这个立意写一篇公众号图文：\n\n"
            f"【类别】{cat}\n【立意】{direction}\n\n"
            f"要求：从一个具体的小场景切入（一个人、一件事、一个时间点），"
            f"有细节有对话，让人读完觉得「这说的就是我的生活」。"
            f"不要出现任何联系方式、网址或推广内容。")


def _parse(raw: str) -> RewriteOutput:
    d = _extract_json(raw)
    title = (d.get("title") or "").strip()
    if not title:
        raise RewriteError("模型没有给出标题")
    secs: list[Section] = []
    for s in d.get("sections") or []:
        if not isinstance(s, dict):
            continue
        t = (s.get("text") or "").strip()
        if not t:
            continue
        st = s.get("type") or "paragraph"
        if st not in ("paragraph", "heading", "list", "quote", "image"):
            st = "paragraph"
        secs.append(Section(type=st, text=t, level=int(s.get("level") or 2),
                            items=[str(x) for x in (s.get("items") or [])]))
    if not secs:
        raise RewriteError("模型没有给出正文段落")
    return RewriteOutput(title=title[:64], digest=(d.get("digest") or "").strip()[:120],
                         sections=secs, raw=raw)


def _pick_direction(used: set[str]) -> tuple[str, str]:
    """优先节令，其次在没用过的方向里轮换（避免连着几天写同一类）。"""
    sea = _seasonal_direction()
    if sea and sea[1] not in used:
        return sea
    for cat, d in DIRECTIONS:
        if d not in used:
            return cat, d
    # 全都用过一轮了：按日期轮换，保证不总是同一篇
    idx = datetime.now().timetuple().tm_yday % len(DIRECTIONS)
    return DIRECTIONS[idx]


def _used_directions(account_id: int | None = None) -> set[str]:
    """历史用过的立意 —— 存在 Task.src_title 里（养号稿没有源文章）。

    ★ 按号算：两个号应该是"两个人"，各自有自己的 24 个方向可写。
      跨账号算的话，A 号用掉一半方向，B 号的可写范围就被压掉一半
      （而且并没有真的避免雷同 —— 那是 dedup 的活）。
    """
    return {r["src_title"] for r in db.nurture_tasks(200, account_id=account_id) if r["src_title"]}


def _rv(r, key, default=None):
    """sqlite3.Row 用下标, 测试里的 SimpleNamespace 用属性 —— 两种都认。"""
    try:
        return r[key]
    except (TypeError, KeyError, IndexError):
        return getattr(r, key, default)


def _recent_cross_directions(days: int) -> set[str]:
    """其它号最近 N 天用过的养号立意。

    ★ 实测 2026-10-24 号2~号6 五篇养号稿全用同一个方向
      （"把一件很小的事坚持做下去"），标题都是擦灶台/擦桌子。
      单看"本号历史"永远发现不了，必须跨号看。
    """
    if days <= 0:
        return set()
    cut = time.time() - days * 86400
    out: set[str] = set()
    for r in db.nurture_tasks(500):
        title = _rv(r, "src_title")
        ts = float(_rv(r, "updated_at") or 0)
        if title and ts >= cut:
            out.add(title)
    return out


def status(account_id: int | None = None) -> dict:
    """养号节奏。account_id 给值 = 只看这个号（每个号各有各的 3 天周期）。

    account_id=None 时看全局（网站没选号、CLI 没给 --account 时的兜底）。
    """
    last = db.last_nurture_at(account_id)
    interval = max(1, int(settings.nurture_interval_days))
    now = time.time()
    due_at = (last + interval * 86400) if last else 0.0
    due = (not last) or now >= due_at
    return {
        "enabled": bool(settings.nurture_enabled),
        "interval_days": interval,
        "account_id": account_id,
        "last_at": last,
        "last_text": time.strftime("%Y-%m-%d %H:%M", time.localtime(last)) if last else "",
        "due": due,
        "next_at": due_at,
        "next_text": time.strftime("%Y-%m-%d %H:%M", time.localtime(due_at)) if due_at else "随时可出",
        "days_left": 0 if due else max(1, math.ceil((due_at - now) / 86400)),
        "count": len(db.nurture_tasks(500, account_id=account_id)),
        "directions": len(DIRECTIONS),
    }


def generate(
    account_id: int = 0,
    direction: str = "",
    variants: int = 1,
    push: bool = False,
    force: bool = False,
    max_tries: int = 3,
) -> list[NurtureResult]:
    """生成养号稿。频率没到又不 force 时直接返回空（附原因）。

    重试逻辑：一条稿可能因为踩了链接红线或与历史稿雷同被作废，
    这时**换一个立意**重来，而不是把同一条反复改 —— 换题材比改句子有效得多。

    ★ account_id=0/None(CLI"没指定")归一成默认号的真实 id —— 与
      dispatch / decider / runner 同口径。养号节奏(last_nurture_at)、
      方向池、dedup、任务归属全部落真号, 不停留影子号 0。
    """
    if not account_id:
        from publishers import dispatch as _dsp

        account_id = _dsp._target_id(0)
    st = status(account_id)
    if not st["enabled"] and not force:
        _log("养号稿已关闭(NURTURE_ENABLED=0)")
        return []
    if not st["due"] and not force:
        _log(f"养号稿还没到期：上次 {st['last_text']}，下次 {st['next_text']}"
             f"（间隔 {st['interval_days']} 天）")
        return []

    used = _used_directions(account_id)
    cross = _recent_cross_directions(settings.nurture_cross_cooldown_days)
    if cross:
        used |= cross
        _log(f"  养号方向跨号冷却: 排除其它号近 {settings.nurture_cross_cooldown_days} 天用过的 {len(cross)} 个方向")
    variants = max(1, min(3, variants))
    theme = theme_plan(variants, "auto")
    out: list[NurtureResult] = []
    got = 0

    for attempt in range(max_tries):
        if direction:
            cat, direc = "自定", direction
        else:
            cat, direc = _pick_direction(used)
        used.add(direc)
        # ★ 内容红线(影视/短剧/资料不发, 见 pipeline/filters.py)。
        #   固定 DIRECTIONS 本身是生活随笔, 但这道闸必须留 —— 自定方向能绕过,
        #   而"红线"只要有一个口子就不叫红线。
        _ban = filters.blocked_reason(direc)
        if _ban:
            _log(f"  ✗ 方向触内容红线({_ban}) —— 换方向重来")
            continue
        _log(f"\n养号稿 [{attempt + 1}/{max_tries}] 方向：{cat} · {direc}")

        try:
            raw, model, tokens = call_llm(SYSTEM % settings.nurture_words, _build_user(direc, cat),
                                          temperature=0.9)
            art = _parse(raw)
        except Exception as e:  # noqa: BLE001
            _log(f"  ! 生成失败：{e}")
            continue

        plain = " ".join([s.text for s in art.sections] + [i for s in art.sections for i in s.items])
        bad = check_clean(plain + " " + art.title + " " + art.digest)
        if bad:
            _log(f"  ✗ 命中禁项({'、'.join(sorted(set(bad)))}), 换方向重来")
            continue

        hit = dedup.find(plain, art.title, account_id=account_id,
                         cross_account=settings.cross_account_dedup)
        if hit is not None:
            _log(f"  ✗ {hit.note()} —— 换方向重来")
            continue

        comp = compliance.check(plain)
        if comp.level == "block":
            _log(f"  ✗ 合规红线：{compliance.report(comp)} —— 换方向重来")
            continue
        flavor = aiflavor.check(plain)
        # 养号稿没有源文 —— 原创度无意义, 直接给满分(不存在照搬原文的情况)

        # 落盘
        theme_i = theme[got % len(theme)]
        html = formatter.to_html(art, [], theme_i)
        prev = formatter.preview_html(art, [], theme_i)
        md = formatter.to_markdown(art, [])
        # ★ 每次重新取 id：不能用 "首个 id + 偏移"，否则第二篇会变成 0、第三篇 +1，
        #   直接和 redian 的正数 article_id 撞上（UNIQUE 冲突 + 污染候选池）
        aid = db.next_nurture_id()
        slug = f"n{-aid}_{datetime.now():%H%M%S}"
        d = _outputs() / _safe_name(art.title)
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{slug}.md").write_text(md, encoding="utf-8")
        (d / f"{slug}.html").write_text(html, encoding="utf-8")
        (d / f"{slug}_preview.html").write_text(prev, encoding="utf-8")
        make_cover(art.title, d / f"{slug}_cover.jpg", "原创 · 生活随笔")

        t = db.Task(
            article_id=aid, variant_no=1, account_id=account_id, kind="nurture",
            style="original", theme=theme_i, mode="original",
            src_title=direc, src_url="", src_author="",
            new_title=art.title, digest=art.digest,
            swap_count=0, image_count=0, word_count=len(plain),
            orig_score=100, orig_level="safe",       # 无源文 = 不存在照搬原文
            flavor_score=flavor.score, tokens=tokens,
            compliance=comp.level, dup="", my_links="", res_key="",
            md_path=str(d / f"{slug}.md"), html_path=str(d / f"{slug}.html"),
        )
        t.status = "rewritten"
        _log(f"  ✓ {art.title} — {len(plain)}字 / 文风{flavor.score} / {tokens}tok")

        if push:
            try:
                from pipeline import cover_pick
                from publishers import dispatch as draft_sink
                res = draft_sink.push_draft(
                    title=art.title, html=html, digest=art.digest,
                    # 养号稿没有原文封面 → 按标题生成，保证和图对得上。
                    cover=cover_pick.make_cover_file(art.title, art.digest),
                    # ★ 养号稿是"零链接"稿, 所以传**空名单**而不是 None:
                    #   my_links=None 会让 audit_links 直接跳过整个审计,
                    #   等于这条路径上混进别人的网盘链也照样投进草稿箱。
                    #   空名单的语义是"我方链接一个都没有" ⇒ 正文里出现任何盘链
                    #   都判为他人链接 ⇒ 拒绝投放。与 check_clean 是第二道闸。
                    my_links=[],
                    account_id=account_id,
                    source=str(d / f"{slug}.html"),
                )
                t.draft_media_id = res.media_id
                t.status = "drafted"
                # ★ 同 runner: 任务归属号回写成真实投放号(account_id 传 0 时
                #   push_draft 落默认号), 否则 mark_pushed 登记 0、防重投失效。
                if res.account_id:
                    t.account_id = res.account_id
                _log(f"    ✓ {res.message}")
            except Exception as e:  # noqa: BLE001
                t.status = "failed"
                t.error = str(e)[:400]
                _log(f"    ✗ 投放失败：{e}")

        db.upsert_task(t)
        # ★ 同 runner: dispatch 只读 `pushed_accounts` 做防重复、从不写, 自动路径必须自己登记,
        #   否则重复跑同一方向会往同一个号投出多份草稿。
        if t.draft_media_id and t.id:
            try:
                db.mark_pushed(t.id, t.account_id, t.draft_media_id, t.html_path)
            except Exception as e:  # noqa: BLE001
                _log(f"    ! 登记已投失败(不影响草稿本身): {e}")
        out.append(NurtureResult(task=t, message="ok", direction=direc))
        got += 1
        if got >= variants:
            break

    if not out:
        _log("养号稿：三次尝试都没出合格的稿（都踩了禁项或撞车），建议手动指定方向")
    return out


def push_backlog(account_id: int = 0, *, limit: int | None = None,
                 force_quota: bool = False) -> list[db.Task]:
    """把积压的养号稿**按每日额度**慢慢推进草稿箱。

    ★ 用户 2026-11-30 口径：养号稿慢慢投，一次投太多会被风控。
      额度 = `NURTURE_PUSH_PER_DAY`（默认 1 篇/号/天），置 0 = 不自动投。
      只取 `status='rewritten'` 的（已投过的不动），从**最早**的一篇开始，
      这样 11-23 攒下来的那批会按天逐篇消化，而不是永远轮不到老稿。

    ★ 与 `AUTO_PUSH` 无关：后者只管资源稿（`cron --push`），
      养号稿的投放节奏是独立的一条线，别让两件事互相绑死。

    返回本次实际投进草稿箱的任务。任何一篇失败只记日志并继续下一篇
    （失败的那篇状态仍是 rewritten，下次还能再试，不会被误记为已投）。
    """
    if not account_id:
        from publishers import dispatch as _dsp

        account_id = _dsp._target_id(0)
    quota = max(0, int(getattr(settings, "nurture_push_per_day", 1)))
    if quota <= 0:
        if not force_quota:
            return []
        _log("! 养号稿额度为 0, 仍按 --force 投放 —— 注意一次投太多会被风控")
    elif int(limit or 0) > quota or force_quota:
        # 调用方要的篇数超过每日额度: 宁可少投, 不能为了跑一次 CLI 顶风控。
        _log(f"! 本次最多投 {quota} 篇(每日额度上限), 请求的 {limit or quota} 篇已截断")
        limit = quota
    n = max(1, int(limit)) if limit is not None else quota
    # ★ force_quota("本次就投这么多")只在熟练排障时用: 它免掉"今日已投"的扣减,
    #   但不能反过来把 quota>0 的上限也免掉 —— 那就是"一下投太多"本身。
    if not force_quota:
        used = db.nurture_pushed_today(account_id)
        n = min(n, quota - used)
        if n <= 0:
            _log(f"养号稿投放额度已用完(今天已投 {used}/{quota} 篇)，明天再投下一篇")
            return []

    rows = db.nurture_backlog(account_id, limit=n)
    if not rows:
        return []

    from pipeline import cover_pick
    from publishers import dispatch as draft_sink

    out: list[db.Task] = []
    for row in rows:
        tid = int(_row(row, "id") or 0)
        title = str(_row(row, "new_title") or _row(row, "src_title") or "").strip()
        html_path = str(_row(row, "html_path") or "")
        try:
            if not tid or not title or not html_path:
                _log("    ! 养号稿缺标题或正文, 跳过")
                continue
            html = Path(html_path).read_text(encoding="utf-8")
            # 第二道闸: 积压稿可能是在规则收紧前生成的, 投前再扫一遍禁项。
            bad = check_clean(html)
            if bad:
                _log(f"    ✗ 积压养号稿命中禁项({'、'.join(sorted(set(bad)))})，跳过: {title[:30]}")
                continue
            res = draft_sink.push_draft(
                title=title, html=html, digest=str(_row(row, "digest") or ""),
                cover=cover_pick.cover_for_task(row).url,
                # ★ 零链接稿传空名单（不是 None）：正文里任何盘链都判他人 ⇒ 拒投。
                my_links=[],
                account_id=account_id,
                source=html_path,
            )
            db.mark_pushed(tid, int(res.account_id or account_id), res.media_id, html_path)
            _log(f"  ✓ 养号稿已投({len(out) + 1}/{n}): {title[:40]} — {res.message}")
            out.append(_task_from_row(row))
        except Exception as e:  # noqa: BLE001 - 单篇失败不阻断后续
            _log(f"    ✗ 养号稿投放失败: {type(e).__name__}: {e}")
    return out


def _task_from_row(row) -> db.Task:
    """把库行还原成任务对象（投放成功后调用方要拿标题/路径展示）。"""
    return db.Task(
        article_id=int(_row(row, "article_id") or 0),
        variant_no=int(_row(row, "variant_no") or 1),
        account_id=int(_row(row, "account_id") or 0),
        kind="nurture", new_title=str(_row(row, "new_title") or ""),
        html_path=str(_row(row, "html_path") or ""), status="drafted",
        draft_media_id=str(_row(row, "draft_media_id") or ""),
    )
