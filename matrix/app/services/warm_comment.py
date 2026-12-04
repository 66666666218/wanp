# -*- coding: utf-8 -*-
"""养号回帖的文案生成与安全闸（2026-11-27，贴吧灰度）。

## 为什么单独一层

`warmer.SCORES["comment"] = +3` 是积分表里最值钱的动作，`GATE["comment"] = 60`
的解锁门槛和三平台的 `comment()` 也早就有了，但 `warm_catalog()` 从来不列
`comment` —— 排程层在 catalog 那一道闸就把它过滤掉了，高分动作一直空转。

补它之前必须先解决"评论文案从哪来"。养号评论和 Auto-Bump 的自顶帖不一样：

1. 自顶帖是**我们自己的帖子**，文案可以围绕自己的素材写；养号评论是**别人
   的帖子**，文案必须跟着那条帖子走，否则就是"在无关帖子下刷同一句话"。
2. 评论公开可见、跨账号可比对。同一句话在几个号之间复用，比发帖重复更显眼。
3. 评论里出现链接/引导语/盗版自认，等于把风险直接贴到别人帖子上。

所以这一层只做三件事：**生成一条针对源帖的短评 → 过安全闸 → 过去重闸**。
失败时返回空串，由 warmer 跳过该动作 —— 宁可少一个动作，也不发一条假评论。
"""
from __future__ import annotations

import random
import re
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Account, SourcePost, WarmLog
from vendor._compat import get_logger

logger = get_logger(__name__)

#: 与干货帖共用同一条安全线（"多把尺子同源"）：改口径只改 drygoods 一处。
from app.services.drygoods import _UNSAFE_RE, _llm_endpoint, _llm_ready  # noqa: E402
from app.services.risk_rules import strip_selfreport  # noqa: E402

#: 反面教材清单放在 prompt 里，不在这里重复定义。
from vendor.llm_client import (  # noqa: E402
    _ANTI_CLICHE_RULES,
    _ANTI_FABRICATION_RULES,
    _chat,
)

#: 兜底文案池：LLM 没配/超时/输出不过闸时使用。刻意写得不完整、不喊口号，
#: 像真人路过留一句；每条都带 `{topic}` 锚点，锚点取自被评帖子的标题。
#: 不写"学习资料/网盘"这类获取指向词 —— 安全线会拦，也不该让养号号喊。
_FALLBACKS: tuple[str, ...] = (
    "这楼的{topic}讲得挺实在，之前也卡在这一步。",
    "同感，{topic}这块确实得早点想清楚。",
    "看了前面几楼，{topic}的说法不太一样，还想再确认下。",
    "这个思路可以，{topic}按这个顺序来省不少事。",
    "楼主说{topic}那段我记下了，回头试试。",
    "Mark一下，{topic}这块刚好用得上。",
    "以前也这么想过，后来发现{topic}得拆开看。",
    "这个点挺关键的，{topic}别只看表面。",
    "路过留个脚印，{topic}这块正好在弄。",
    "这楼比很多帖子实在，{topic}说得挺清楚。",
    "{topic}我一开始也理解错了，后面对照着才顺过来。",
    "嗯，{topic}这块说得通，之前一直没想明白。",
    "有个小补充：{topic}还得看具体场景，不能一概而论。",
    "这条得存一下，{topic}的例子说得挺形象。",
    "之前踩过类似的坑，{topic}还是要多留个心眼。",
    "说得挺细的，{topic}这块我也这么觉得。",
    "这帖子有用，{topic}刚好是最近在琢磨的。",
    "{topic}换个角度想好像也说得通，受教了。",
    "看完感觉{topic}没那么复杂了，谢谢楼主。",
    "跟我遇到的情况差不多，{topic}那段尤其像。",
    "先码住，{topic}回头慢慢消化。",
    "这里说的{topic}跟我想的不太一样，涨姿势了。",
    "{topic}确实容易忽略，之前就吃过亏。",
    "这个角度我没想过，{topic}可以先这么试试。",
)

#: 数字必须以"具体统计"的形态出现才拒。`考研2026` 这种年份不拦，
#: 但 `80%的人` / `十个人里` 这种编出来的统计一律不放行。
_FABRICATED_STAT_RE = re.compile(
    r"\d+\s*(?:%|％|人|分|个|次|年|月|天|块|元|条|遍|章)|"
    r"[一二三四五六七八九十百千]+\s*个人|[一二三四五六七八九十百千]+成")
#: 明知会被判成模板的开头（与 `_ANTI_CLICHE_RULES` 同源，别另造一套）。
_CLICHE_RE = re.compile(r"说点实在的|先说结论|说几句大实话|我踩过的坑你别踩|就这些")


def _anchor(title: str, domain: str) -> str:
    """从源帖标题里取一个 2-8 字的锚点；取不到就用账号赛道词。"""
    parts = re.split(r"[【】\[\]（）()：:，,。！？!?\s|/\\\-—《》]+", title or "")
    # ★ 必须含汉字(2026-11-28 灰度实测):采集标题里有 `httpsxxx` 这类 URL
    #   残片,纯按长度/数字过滤会把它选成锚点,拼出"https换个角度想…"——
    #   `validate_comment` 只认 `://` 拦不住这种半截协议头。从源头挡:
    #   锚点至少含一个汉字,且不是协议/域名残片。
    words = [w.strip() for w in parts
             if 2 <= len(w.strip()) <= 8
             and any("\u4e00" <= ch <= "\u9fff" for ch in w)
             and not any(ch.isdigit() for ch in w)]
    if not words:
        return (domain or "这个帖子").strip()[:8]
    rng = random.Random(f"anchor:{title}")
    return rng.choice(words[:6])


def _used_texts(db: Session, *, account_id: int | None = None) -> set[str]:
    """近 30 天发过的评论文本。**默认全账号**——同一句话在几个号之间
    复用才是最显眼的机器特征，只按本号去重挡不住矩阵层面的撞车。"""
    since = datetime.now() - timedelta(days=30)
    q = select(WarmLog.payload).where(
        WarmLog.action == "comment", WarmLog.ts >= since)
    if account_id is not None:
        q = q.where(WarmLog.account_id == account_id)
    return {str(x or "").strip() for x in db.scalars(q).all() if x}


def _normalize(text: str) -> str:
    return re.sub(r"[\s，。！？!?、；;：:,.~-]", "", text or "")


def validate_comment(text: str, used: set[str]) -> str:
    """一条评论能不能发出去。不过闸返回空串，调用方跳过动作。"""
    clean = re.sub(r"\s+", "", str(text or "").strip()).strip("\"'“”‘’")
    if not (6 <= len(clean) <= 80):
        return ""
    # 整句剥盗版自认：剥掉过就说明原文写了，直接作废，不用剥完的残句。
    kept, dropped = strip_selfreport(clean)
    if dropped or kept != clean:
        return ""
    if _UNSAFE_RE.search(clean) or _FABRICATED_STAT_RE.search(clean):
        return ""
    if _CLICHE_RE.search(clean):
        return ""
    norm = _normalize(clean)
    if any(norm == _normalize(u) or (len(norm) >= 8 and norm in _normalize(u))
           for u in used if u):
        return ""
    return clean


def _llm_comment(domain: str, title: str, snippet: str,
                 st, used: set[str]) -> str:
    """LLM 现写一条针对性短评；任何异常都降级到兜底池，不挡养号。"""
    if not _llm_ready(st):
        return ""
    sys_p = (
        f"你是{domain}领域的贴吧老用户，在别人的帖子下写一条自然回帖。"
        "硬性要求：①正文 10-40 字，口语化，像顺手回一句，不要总结陈词、"
        "不要客套开场；②必须针对这条帖子的具体内容，不许泛泛而谈；"
        "③不许出现链接、网盘、二维码、联系方式，不许出现'私我/加我/看主页/"
        "自取/领资料'等任何获取引导；④不许提免责声明或版权声明；"
        "⑤不许编数字、百分比、人数、年份政策；⑥不要写 emoji、数字编号或 JSON。\n"
        f"{_ANTI_FABRICATION_RULES}{_ANTI_CLICHE_RULES}\n"
        "只输出一行评论正文，不要引号、不要解释。")
    user = (f"领域：{domain}\n标题：{title or '(无标题)'}\n"
            f"摘要：{(snippet or '')[:200]}")
    base_url, api_key = _llm_endpoint(st)
    try:
        raw = _chat(base_url, api_key, st.llm_model, sys_p, user,
                    temperature=1.0, max_tokens=120,
                    timeout=min(int(st.llm_timeout), 30))
    except Exception as exc:  # noqa: BLE001 - LLM 不可用不许挡养号
        logger.info("养号评论 LLM 不可用，走兜底池:%s", type(exc).__name__)
        return ""
    return validate_comment(raw, used)


def make_comment(db: Session, acc: Account, tid: str, st) -> str:
    """给贴吧源帖 `tid` 生成一条可发的评论；没有合规文案返回空串。"""
    tid = str(tid or "").strip()
    if not tid.isdigit():
        return ""
    domain = ((acc.profile.domain if acc.profile else "") or "").strip()
    rows = db.scalars(select(SourcePost).where(
        SourcePost.platform == "tieba").order_by(
        SourcePost.id.desc()).limit(300)).all()
    post = next((r for r in rows
                 if (str(r.origin_url or "").rstrip("/").split("/")[-1]
                     .split("?")[0]) == tid), None)
    title = (post.title if post else "") or ""
    snippet = (post.snippet if post else "") or ""

    used = _used_texts(db)
    text = _llm_comment(domain, title, snippet, st, used)
    if text:
        return text

    topic = _anchor(title, domain)
    rng = random.Random(f"comment:{acc.id}:{tid}:{topic}")
    pool = list(_FALLBACKS)
    rng.shuffle(pool)
    for tpl in pool:
        text = validate_comment(tpl.format(topic=topic), used)
        if text:
            return text
    logger.info("账号#%s 评论文案池已用尽 tid=%s，跳过本次评论", acc.id, tid)
    return ""
