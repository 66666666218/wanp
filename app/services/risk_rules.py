# -*- coding: utf-8 -*-
"""违规风险规则层(2026-11-23)。

## 为什么需要第七道闸
现有四道闸各管一件事,但都不管"**平台会因为这句话删帖/封号**":
- `body_quality.lint` 管排版(悬空引导、空行),不管合规;
- `content_guard.audit` 只认 8 条"加微信/公众号回复"的**铁证级导流**;
- `rewriter.risky_hit` 是保守词表(刻意的,宁漏勿枉);
- `publisher.SENSITIVE_WORDS` 是黑产词,**默认关闭**由运营自决。

漏掉的是本赛道最要命的三类:涉考作弊、盗版自认、网盘交付句式。

## 规则从哪来(不是拍脑袋)
2026-11-23 对 redu 库 12,976 篇真实引流文做全量统计:

| 特征 | 篇数 | 占比 |
|---|---|---|
| 网盘引流 | 9,711 | 74.8% |
| 联系方式 | 1,914 | 14.8% |
| 侵权盗版 | 478 | 3.7% |
| 考试作弊 | 429 | 3.3% |

再拿这四组特征回扫我们自己的 59 条物料,**发现两件事**:
1. 「作弊」组 9/59 全命中,但**9 条全是正常话术**("后期押题卷才是重头戏"
   "别指望押题保命")。⇒ **`押题` 绝不能进词表**。考研语境里它是商品名,
   平台也不会因这三个字删帖。加进去只会杀掉一批好稿。
2. 「盗版」组 8/59 里,6 条命中的是 `请支持正版 / 如有侵权请联系我删除`
   —— 而这些声明**是我们自己的代码写的**(`rewriter._DISCLAIMERS`)。
   这是本模块存在的最强理由:**我们在主动往每篇帖子末尾贴"我分享的是
   未授权内容"的自认书**。版权方/机审看到这句,等于收到举报材料。

## 三级处置(为什么不是一刀切)
词表一刀切在这个领域必然失败 —— 同一个词在两种语境里意思相反:
- `正版`:"已报正版班"是正常叙述;"请支持正版"是盗版自认;
- `押题`:"押题卷"是商品;"考前押题答案"是作弊。

所以规则按「**动作 + 对象**」写,并按代价分三级:
- `block`  涉法涉罪/硬导流 —— 命中即丢稿。误杀代价(丢一条稿)远小于
  发出去(封号),这一级宁可严。
- `rewrite` 会限流或构成自认 —— 必须改完再发,规则自带 `fix` 建议。
- `watch`  平台观感差但不至于删 —— 只记录,面板可见,不拦发布。
  这一级**故意不动手**:我们的稿子里 35/59 都有"放网盘里了"这种说法,
  一刀切会清空物料池。

## 与既有模块的分工
不复制 `content_guard.HARD_PATTERNS`(引流动作)和 `SENSITIVE_WORDS`
(黑产词)—— 前者由调用方继续调,后者从这里导出给 publisher 用,
避免两张表各改一半。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, asdict

__all__ = ["Hit", "scan", "worst", "summary", "report",
           "strip_selfreport", "audit_materials", "SENSITIVE_WORDS",
           "media_piracy_reason", "BLOCK", "REWRITE", "WATCH"]

BLOCK, REWRITE, WATCH = "block", "rewrite", "watch"
_RANK = {BLOCK: 3, REWRITE: 2, WATCH: 1, "": 0}

#: 黑产词(从 publisher 迁到这里,单向依赖:publisher → risk_rules)。
#: 命中是封号级,与赛道无关,所以放进 `block` 而不是"运营自决"。
SENSITIVE_WORDS: tuple[str, ...] = (
    # 菠菜 / 私彩
    "澳门赌场", "线上赌", "博彩网", "六合彩", "私彩", "赌博网", "彩金",
    # 色情
    "成人影片", "裸聊", "色情服务", "援交",
    # 假证 / 走私
    "办假证", "假证制作", "走私车", "黑车改装",
    # 诈骗 / 黑产
    "代开发票", "洗钱", "套现", "木马", "盗号", "接单刷",
)


@dataclass(frozen=True)
class Hit:
    rule: str        # 规则 id,给日志/面板分组用
    level: str       # block / rewrite / watch
    why: str         # 人话解释(给运营看,不是给程序看)
    sample: str      # 命中处上下文,便于定位
    fix: str = ""    # rewrite 级的处置建议


def _ctx(text: str, m: re.Match, pad: int = 14) -> str:
    return text[max(0, m.start() - pad):m.end() + pad].replace("\n", " ")


# ---------------------------------------------------------------------------
# 规则表
# ---------------------------------------------------------------------------
#: `block` —— 涉法涉罪、硬导流。**每一条都要求"动作"**,不收裸词。
_BLOCK_RULES: tuple[tuple[str, str, str, str], ...] = (
    # (id, 正则, 解释, 处置)
    ("exam_secret", r"(考前|考中|开考后|考试当天)\s{0,4}(答案|原题|题目)",
     "涉考试作弊(考前答案)", "涉及国家考试安全,任何平台都是封号级,不能发"),
    ("exam_secret", r"泄题|(原题|试题|题目)\s{0,4}(泄露|流出|外传)",
     "涉考试作弊(泄题/原题流出)", "同上,且可能触发刑事风险"),
    ("exam_secret", r"(代考|替考|枪手|改分|修改成绩|内部改分)",
     "涉考试作弊(代考/改分)", "服务类作弊,封号且违法"),
    ("exam_secret", r"(内部|特殊)\s{0,3}渠道\s{0,6}(拿|搞|弄)?\s{0,3}(答案|原题|名额|指标)",
     "涉「内部渠道」承诺", "无法证实且平台视为诈骗话术"),
    ("offsite_contact", r"(加|＋|➕)\s{0,2}(我|一下)?\s{0,2}(微信|weixin|wechat|vx|wx|v信|威信|薇信)",
     "引导加微信", "站外导流,平台必删"),
    ("offsite_contact", r"(微信|vx|wx|weixin|v信|威信|薇信)\s{0,2}[:：]\s{0,2}[A-Za-z0-9_-]{4,}",
     "正文留微信号", "同上,且是机器审核的高置信特征"),
    ("offsite_contact", r"(公众号|公号)\s{0,2}(同名|回复|后台|留言|发送|搜索)",
     "引导到公众号", "把流量带离本站,删帖级"),
    ("offsite_contact", r"(qq|扣扣|企鹅)\s{0,3}群\s{0,2}[:：]?\s{0,2}\d{5,}",
     "正文留 QQ 群号", "站外导流"),
    ("offsite_contact", r"(扫码|扫一扫|扫描二维码)\s{0,4}(进群|加群|加入|关注)",
     "引导扫码", "站外导流"),
    ("offsite_contact", r"[\w.+-]{2,}@(qq|163|126|gmail|outlook)\.(com|cn|net)",
     "正文留邮箱", "站外联系方式"),
    ("offsite_contact", r"(手机|电话|tel)\s{0,2}[:：]?\s{0,2}1[3-9]\d{9}",
     "正文留手机号", "站外联系方式"),
    ("offsite_contact", r"(私信|私我|dd我|滴滴我)\s{0,3}(我)?\s{0,3}(发|要|领|给|拿)",
     "引导私信索取", "平台视为站外导流的委婉说法"),
)

#: `rewrite` —— 必须改完再发。**这里的 `正版/仅供学习` 是反向规则**:
#: 不是"要求有",而是"有就删"。见模块头注释第 2 点。
_REWRITE_RULES: tuple[tuple[str, str, str, str], ...] = (
    ("piracy_selfreport",
     r"仅供\s{0,3}(个人)?\s{0,3}(学习|参考|交流|研究)|请支持正版|支持正版"
     r"|(如|若)有?\s{0,3}侵权\s{0,6}(请)?\s{0,6}(联系|告知|通知)\s{0,4}(我)?\s{0,4}(删除|删|处理)"
     r"|侵删|秒删|(请勿|禁止|不得|严禁)\s{0,3}商用|(来源|整理自|源于|收集于)\s{0,3}网络",
     "盗版自认声明", "删掉整句。这类声明不等于免责,反而等于告知平台「这是未授权内容」"),
    ("exam_guarantee",
     r"包过|保过|必过|稳过|包上岸|保证\s{0,3}(过|上岸|录取|提分)|不过退费",
     "考试结果硬承诺", "改成「按这个节奏复习,通过率会更稳」这类经验表述"),
    ("absolute",
     r"全网最|史上最|唯一\s{0,2}(的)?\s{0,2}(选择|方法|答案)|100\s?%|百分百"
     r"|永久\s{0,2}(有效|免费)|绝无仅有|绝对\s{0,2}(有效|靠谱)",
     "绝对化用语", "广告法红线,改成「我用下来最顺手的是」这种第一人称表述"),
    ("induce_engage",
     r"(点赞|关注|转发|收藏)\s{0,4}(后|就|即可)?\s{0,4}(领取|抽|送|发你|给)"
     r"|三连|一键三连|评论区\s{0,4}(扣\s?1|留言)\s{0,6}(领|发|取)",
     "诱导互动换取资源", "平台明确判定为诱导行为,改成「需要的话可以评论区说一声」"),
)

#: `watch` —— 只记录。★ `押题` **故意不在这里**:9/9 命中都是正常话术。
_WATCH_RULES: tuple[tuple[str, str, str, str], ...] = (
    ("pan_handoff",
     r"(夸克|百度网盘|阿里云盘|uc网盘|迅雷|网盘)\s{0,4}(自取|转存|链接|提取码|下载)"
     r"|(整理好|放|存|传|扔)\s{0,3}(在|到|进)?\s{0,3}(网盘|盘里|云盘)",
     "网盘交付句式", "平台会读成导流暗示。改成「我按四类整理好了」,不提载体"),
    ("anxiety", r"再不[^。！？\n]{0,8}(来不及|晚了)|最后一天|错过\s{0,3}(再等|就没了)|限时",
     "焦虑营销", "降低紧迫感,平台对「限时/最后一天」有营销识别"),    ("clickbait", r"震惊|竟然|万万没想到|速看|紧急\s{0,2}(通知|提醒)|炸了",
     "标题党用词", "换成具体信息,标题党会拉低账号权重"),
    ("punct_spam", r"[！!]{3,}|[？?]{3,}", "标点刷屏", "收到 1 个即可"),
)


def _compile(rules):
    return tuple((rid, re.compile(pat, re.I), why, fix) for rid, pat, why, fix in rules)


_BLOCK = _compile(_BLOCK_RULES)
_REWRITE = _compile(_REWRITE_RULES)
_WATCH = _compile(_WATCH_RULES)


def scan(text: str, *, platform: str = "") -> list[Hit]:
    """扫一遍,返回命中列表(按严重度降序)。

    `platform` 目前只影响一条:`zhihu` 对「诱导互动」更敏感,但那已经是
    `rewrite` 级,不需要按平台加严。参数留着是为了将来贴吧单独放宽
    `pan_handoff`(贴吧本来就在吧内发,提网盘更常见)。
    """
    s = text or ""
    if not s.strip():
        return []
    out: list[Hit] = []
    seen: set[str] = set()
    for level, rules in ((BLOCK, _BLOCK), (REWRITE, _REWRITE), (WATCH, _WATCH)):
        for rid, rx, why, fix in rules:
            m = rx.search(s)
            if not m:
                continue
            key = f"{rid}:{level}"
            if key in seen:
                continue
            seen.add(key)
            out.append(Hit(rule=rid, level=level, why=why,
                           sample=_ctx(s, m), fix=fix))
    # 黑产词单独处理:它是**裸词**匹配(这些词没有"正常语境"),
    # 且一旦命中与赛道无关,直接 block。
    for w in SENSITIVE_WORDS:
        if w in s:
            out.insert(0, Hit(rule="illegal_trade", level=BLOCK,
                              why=f"黑产词「{w}」", sample=w,
                              fix="与本账号赛道无关,不能发"))
            break
    out.sort(key=lambda h: -_RANK[h.level])
    return out


def worst(hits: list[Hit]) -> str:
    """最严重级别;无命中返回空串。"""
    return max((h.level for h in hits), key=lambda x: _RANK[x], default="")


def summary(hits: list[Hit], limit: int = 4) -> str:
    if not hits:
        return ""
    parts = [f"{h.level}:{h.why}" for h in hits[:limit]]
    if len(hits) > limit:
        parts.append(f"…另 {len(hits) - limit} 项")
    return "; ".join(parts)


def report(text: str, *, platform: str = "") -> dict:
    """给 API/面板用的结构化结果。"""
    hits = scan(text, platform=platform)
    lv = worst(hits)
    return {
        "level": lv,
        "ok": lv != BLOCK,
        "need_rewrite": lv == REWRITE,
        "hits": [asdict(h) for h in hits],
        "summary": summary(hits),
    }


# ---------------------------------------------------------------------------
# 剥离盗版自认声明(生成端用)
# ---------------------------------------------------------------------------
#: 按句切。**整句删**,不按词删 —— 按词删会留下"资料均整理自 ,请勿 。"
#: 这种残句(11-20 在剥链上踩过同一个坑)。
#: ★ 分号**不算句边界**(2026-11-23 实测):`…请勿商用;如有侵权请联系删除。`
#:   是一个句子的两个分句,按分号切会删成两段、留下"请勿商用"半句。
_SENT_SPLIT = re.compile(r"(?<=[。！？!?])|(?<=\n)")


def strip_selfreport(text: str) -> tuple[str, list[str]]:
    """删掉盗版自认声明句,返回 `(处理后的文本, 被删的句子)`。

    只删 `piracy_selfreport` 这一条规则命中的句子 —— 它是最没有争议的:
    这句话存在,就等于把"未授权"写在了脸上,而它带来的任何"免责"效果
    在平台规则里都不成立。
    """
    if not text:
        return text, []
    rx = next(r for rid, r, _w, _f in _REWRITE if rid == "piracy_selfreport")
    kept: list[str] = []
    dropped: list[str] = []
    for seg in _SENT_SPLIT.split(text):
        if seg.strip() and rx.search(seg):
            dropped.append(seg.strip())
        else:
            kept.append(seg)
    out = "".join(kept)
    out = re.sub(r"\n{3,}", "\n\n", out).strip()
    return out, dropped


# ---------------------------------------------------------------------------
# 全库体检
# ---------------------------------------------------------------------------
def audit_materials(db, *, limit: int | None = None) -> dict:
    """扫现有物料,返回分级统计 + 每条命中。给面板「违规体检」用。"""
    from sqlalchemy import select
    from app.db.models import Material

    q = select(Material.id, Material.title, Material.body,
               Material.platform_hint, Material.state)
    if limit:
        q = q.limit(int(limit))
    rows = db.execute(q).all()
    bucket = {BLOCK: [], REWRITE: [], WATCH: []}
    for mid, title, body, plat, state in rows:
        lv = worst(scan(f"{title or ''}\n{body or ''}", platform=plat or ""))
        if lv:
            bucket[lv].append({"id": mid, "title": (title or "")[:40],
                               "platform": plat or "", "state": state or ""})
    return {"total": len(rows), "block": bucket[BLOCK],
            "rewrite": bucket[REWRITE], "watch": bucket[WATCH],
            "counts": {k: len(v) for k, v in bucket.items()}}


# ---------------------------------------------------------------------------
# 盗版影视 —— 判的是**盘上的内容**,不是帖子文案
# ---------------------------------------------------------------------------
#: 影视片源强特征。★ 故意**不收裸 `1080p`**:考研发的网课也标 1080p,
#: 一刀切会把正经课程全挡掉(与「押题」同一条教训:裸词在两种语境里意思相反)。
#: 收的都是"只有影视才这么写"的组合特征。
_MEDIA_STRONG = re.compile(
    r"WEB[\-_.\s]?DL|Blu[\-_.\s]?Ray|BDRip|HDRip|HDTV|Remux|蓝光原盘|原盘"
    r"|x265|H\.?265|HEVC|DDP?[\s.]?[57]\.[01]|TrueHD"
    r"|S\d{2}\s*E\d{2}|全\s*\d{1,3}\s*集"
    r"|中英(双)?字幕?|简中字幕|繁中字幕|官方中字|国英双语|内封(简|繁|中)|中文字幕",
    re.I)

#: 强考试特征 —— 命中即**豁免**。★ 只收"影视标题不可能出现"的词,
#: 所以**没有** `英语/数学/政治`(影视字幕里"英语中字"极常见,收了就是网开一面)。
_EXAM_EXEMPT = re.compile(
    r"考研|真题|专业课|讲义|笔记|法硕|管综|四六级|考公|公务员|事业编|教资"
    r"|肖四|肖八|张宇|汤家凤|徐涛|腿姐|唐迟|恋练有词|数一|数二|数三|英一|英二"
    r"|院校|复试|调剂|初试|大纲|招生|分数线|报录比",
    re.I)


def media_piracy_reason(*texts: str) -> str:
    """这组文件名/标题是不是**盗版影视**。命中返回人话原因,否则空串。

    ## 为什么单独成函数,而不是加进 `_BLOCK_RULES`
    那一级判的是"**这段话发出去**会不会被删帖",这一级判的是
    "**这个文件存进来**会不会把号做死"。两件事的代价方向相反:
    文案误杀只是丢一条稿,内容误挡只是少一条资源;而漏放一次是封号。

    ## 为什么必须挡(不是保守)
    2026-11-24 实测:夸克 #7 名下 153 条自有分享里 **55 条是盗版影视**
    (院线新片/剧集,`1080p WEB-DL` 那种),11-04 一天建 17 条、11-18 一天 20 条;
    随后账号被限「分享 + 转存」双功能(`41031` 读者打不开、`41030` 自己也转不了),
    名下 3,400 条分享连带全废。**这是唯一一条"资源侧动作直接封号"的路**。
    """
    text = " ".join(t for t in texts if t)[:4000]
    if not text.strip():
        return ""
    if _EXAM_EXEMPT.search(text):
        return ""
    m = _MEDIA_STRONG.search(text)
    if m:
        return f"疑似盗版影视({m.group(0).strip()[:18]})"
    return ""
