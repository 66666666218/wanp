# -*- coding: utf-8 -*-
"""redu 业务库 → 物料池的桥接(2026-11-23)。

## 为什么要这一层,而不是"把库里的文章直接拉过来发"
实测了 redu 的 9,472 篇公众号文(2026-11-23 当天跑的真实统计):
**平均只有 21% 的字能留下**。原因很明确 —— 那些文章的正文主体是
"入口放下面⬇️⬇️ 复制链接打开夸克APP 记得转存",去掉引流话术之后,
一半以上的文章只剩 25 个字(就是那句引流话本身)。
清洗后 ≥400 字的只有 380 篇(4%),且去重后头部全是事业单位公告。

所以这个库的正确用法**不是"搬文章",是"取资源线索"**:
文章标题里那句"考研计算机408备考资料""四六级核心1500词"才是真实信息,
正文只是把它包装成引流页。我们要的是前者 —— 拿它当选题,由我们的
LLM 按贴吧/知乎/微博的文体**重写**成真人分享帖。

## 三道防线(缺一条就会把垃圾灌进物料池)
1. **标题正则收窄**:只吃"资源型"标题(考研/真题/四六级/教资/备考/词汇…),
   库里的壁纸、拼豆图纸、性格测试入口一概不进 —— 那些跟账号赛道无关,
   发出去就是领域错配(11-04 封号的根因)。
2. **正文清洗**:去 URL、去 emoji 箭头、逐句删引流句。清洗后不足
   `_MIN_KEEP` 字的,说明这篇除了引流话没有实质信息 → 不生成。
3. **跨系统去重**:`materials.external_ref` 记 `redu:art:{id}`。同一条源
   被采集过 20 次(库里大量重复),我们只消费一次。

## 与既有链路的关系
不新开写稿路径:生成仍然走 `vendor.llm_client.draft`(无原文创作),
入库仍然复用 `/materials/import` 那四道闸(`lint`/`risky_hit`/`audit`/
`too_similar`)。本模块只负责"从库里挑什么、喂给谁"。
"""
from __future__ import annotations

import re
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from config.settings import Settings, get_settings

from app.infra import redu_db

__all__ = ["strip_promo", "clean_title", "fix_title", "pick_title",
           "candidates", "build_materials", "stats", "report_ping", "SOURCE_TAG"]

#: `external_ref` 前缀。改这个名字等于让所有存量去重失效 —— 别改。
SOURCE_TAG = "redu:art"

#: 独立告警的 (kind, key)。**不要塞进 job_warn**:取材因"库存已满"跳过时
#: 也会报 job_warn,环境挂了就会被正常跳过盖住(2026-11-24 审计 §6)。
REDU_PING_ALERT = "redu_unreachable"

#: 清洗后短于这个长度,判定"这篇除了引流话没有实质信息",不生成。
#: **两个门槛,不是一刀切**:
#:   - 资讯型(正文是真内容):350 字。40 篇考研类里洗后 ≥350 的 15 篇
#:     全部是可读的完整段落,而 25 字那批清一色只剩"链接放下面了"。
#:   - 交付型(标题就是资源名,正文纯引流):80 字。库里"四六级全套资料"
#:     "教资合集"这类,洗后普遍只剩 70-100 字的资源清单 —— 但那 100 字
#:     已经说清"有什么、多少份、适合谁",配上标题足够生成,不该被 350 挡掉。
#:     (2026-11-23 实测:只用 350 一条线,交付型全被排掉,剩下的全是
#:      "注安答案""报名数据"这类资讯帖,方向就跑偏了。)
_MIN_KEEP_NEWS = 350
_MIN_KEEP_DELIVERY = 80

#: 喂给 LLM 的正文上限。draft 的 prompt 不需要全文,前 1200 字已经包含
#: "这是什么资源、包含什么、适合谁"——多喂只是多花钱。
_FEED_MAX = 1200

# ---------------------------------------------------------------------------
# 清洗
# ---------------------------------------------------------------------------
_URL_RE = re.compile(r"https?://[^\s，。、）)」』\"']+|pan\.(quark|baidu|uc|aliyundrive)\.\w+/\S+")
#: 引流句式。**按句删,不按词删** —— 按词删会把"免费"从正常句子里抠掉,
#: 留下"资料 领取 需要的"这种残句(以前踩过)。
_PROMO_RE = re.compile(
    r"入口\s*(放|在)?\s*下面|复制(上面|以下)?的?链接|打开\s*[「\"]?\s*(夸克|百度网盘|夸克网盘|UC)"
    r"|记得\s*转存|转存(后|一下|即可)?|自取|自提|无偿(分享|提供)"
    r"|点击(领取|链接|获取)|关注(公众号|我)|回复\s*[「\"]?\s*关键词"
    r"|我用夸克网盘给你分享|认准|防止(找不到|丢失|失效)|链接(放|在|如下)"
    r"|直达入口|附链接|速领|白嫖|扫码|长按|提取码|客服|加(微信|群)|私信"
    r"|星标|置顶|每晚\d|陪你"
)
_EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u2190-\u21FF]+")
#: 标题里"括号包着的功能说明"。**整段删,不按词删** —— 按词删会留下
#: "笔试备考资料大合集(直接"这种悬空残括号(实测踩到过)。
_PAREN_RE = re.compile(r"[（(]([^（）()]{0,24})[）)]")
_PAREN_FILLER = re.compile(
    r"下载|自取|可打印|可编辑|直接保存|附链接|附完整|已更新|最新|免费"
    r"|无需登录|无广告|无水印|持续更新|完整版|电子版|高清")
#: 标题里裸露在括号外的吆喝尾巴。
_TITLE_TAIL_RE = re.compile(
    r"[\s,，、|｜-]*(免费(下载|领取|分享)?|直接下载|直接保存|可打印|可编辑"
    r"|自取|速存|已更新|无水印|无广告|无需登录)\s*$")


def _strip_paren(m: re.Match) -> str:
    return "" if _PAREN_FILLER.search(m.group(1)) else m.group(0)


def strip_promo(text: str) -> list[str]:
    """去引流话术,返回**保留的句子列表**(不拼回长串)。

    返回列表而不是字符串,是为了让调用方能判断"留下了几句、多长",
    而不是对着一坨拼接结果猜。拼装交给 `"".join()` 那一步。
    """
    if not text:
        return []
    t = _URL_RE.sub("", text)
    t = _EMOJI_RE.sub("", t)
    kept: list[str] = []
    for seg in re.split(r"[。！？\n!?\r]+", t):
        s = seg.strip(" ，,、；;：:~～—-·*#")
        if len(s) < 6:            # 太短的残句没有信息量
            continue
        if _PROMO_RE.search(s):   # 命中的整句丢
            continue
        kept.append(s)
    return kept


def clean_title(title: str) -> str:
    """去掉标题里的吆喝尾巴,留下资源名本身。"""
    t = _EMOJI_RE.sub("", title or "")
    t = _URL_RE.sub("", t)
    t = re.sub(r"[【\[][^】\]]{0,12}[】\]]", "", t)   # 【2026教资】这类标签
    t = _PAREN_RE.sub(_strip_paren, t)               # (直接下载可打印) 整段
    t = _TITLE_TAIL_RE.sub("", t)
    t = t.replace("（", "").replace("）", "").replace("(", "").replace(")", "")
    t = re.sub(r"\s+", " ", t).strip(" ，,、；;：:|｜-—·*")
    return t[:80]


def pick_title(titles: list[str], fallback: str) -> str:
    """从 LLM 给的 3 个候选里挑第一个**可用**的标题。

    为什么不是只取第一个:实测 LLM 的第一候选经常是残句
    (「年12月四六级,我囤的这套资料够用了」—— 丢了"26"),但第二、第三
    候选往往是好的。只试第一个等于把另外两个白扔了。

    三个都不能用时才退回源标题 —— 源标题是清洗过的资源名,虽然不像
    "人写的标题",但至少准确。
    """
    for t in titles or []:
        fixed = fix_title(t, "")
        if fixed:
            return fixed
    return fallback[:80]


#: 以这些字开头的标题 = 前面的限定词被吃掉了,读起来是残句。
_BROKEN_HEAD_RE = re.compile(r"^[年月日届级版季份]|^\d{1,2}月[^份]")


def fix_title(title: str, fallback: str) -> str:
    """LLM 给的标题**不能无条件信**(2026-11-23 实测)。

    源主题「26年12月四六级备考资源 合集」,LLM 返回的第一候选是
    「年12月四六级,我囤的这套资料够用了」—— 丢了个"26",成了残句。
    这种错在正文里没有(正文里它写对了"备考26年12月"),偏偏标题坏了,
    而标题是读者第一眼看到的东西。

    所以:标题以年月日/届/级/版/季/份开头、或过短、或为空 → 退回源标题。
    """
    t = (title or "").strip()
    if not t or len(t) < 8 or _BROKEN_HEAD_RE.match(t):
        return fallback
    return t[:80]


# ---------------------------------------------------------------------------
# 取候选
# ---------------------------------------------------------------------------
#: 只吃"资源型"标题。**这是赛道闸**,不是关键词优化 —— 库里有 6,000+ 篇
#: 壁纸/拼豆/性格测试,放进来就是给账号喂领域错配。
_RESOURCE_TITLE = (
    r"考研|真题|四六级|四级|六级|教资|考公|考编|事业单位|公务员|备考|复习|词汇"
    r"|专业课|复试|调剂|大纲|押题|题库|笔记|课件|期末|论文|教材|网课|课程|讲义"
)

#: "交付形态"闸。`_RESOURCE_TITLE` 只保证**主题**在我们赛道里,
#: 但同一个主题有两种写法,只有一种能当资源帖发:
#:   - 交付型:"四六级核心1500词PDF电子版" → 有东西可以整理出来分享 ✔
#:   - 资讯型:"官宣！27考研报名人数涨了4万！" → 是新闻,不是可以被
#:     "整理好了放网盘"的资源 ✘
#: 2026-11-23 实测:不加这道,`read_num` 排序把"武大杨某媛被写入教材"
#: (社会八卦)和"40岁哈工大硕士卖气球"顶到了最前面 —— 它们命中
#: "教材/大学"两个词,但跟资料分享毫无关系。
_DELIVERY_HINT = (
    r"PDF|pdf|电子版|合集|模板|模版|资料包|压缩包|整理|汇总|无水印|可打印"
    r"|直接下载|词汇表|真题|笔记|讲义|课件|目录|全套|高清|打印版|汇总表"
)
#: 资讯型特征。**除了"情绪化新闻",还有一类更隐蔽的:招考公告**。
#: "2026年辽宁事业单位招聘2863人公告已出"洗后有 4,253 字,内容是官方公告
#: 全文照抄 —— 它不是"可以整理成网盘资料的资源",是一份新闻稿,发成
#: "资料分享帖"既不像人话也推不动转存。这类一律排掉。
_NEWS_HINT = (
    r"官宣|公布|首次|回应|走红|突发|通报|发声|宣布|震惊|竟然|涨了|跌了|刚刚"
    r"|招聘|公告|岗位表|报名|分数线|成绩|查分|准考证|拟录取|调剂系统"
)
#: 恶搞/整蛊文件。库里有一批"27年国考洪武二七年科举真题PDF"这种愚人节
#: 整蛊包,标题命中"真题"+“pdf”,形态上完全像资料 —— 但它发进考研吧
#: 是纯垃圾,还会被吧务当成广告号处理。
_JUNK_TITLE = r"整蛊|恶搞|搞笑|愚人|整人|沙雕|双倍快乐|开玩笑|慎点|整活"

#: ★ **正文层面**的整蛊识别(2026-11-23 踩到)。
#: 有一类恶搞包的标题干干净净("爆火奶娃学期中复习资料PDF入口直达"),
#: 只有正文露出马脚:"小编的学委发了期中复习资料……没想到这根本不是复习资料
#: ……快分享给你的朋友吧,看看他们是什么反应"。
#: 不拦它的后果实测过:LLM 拿着这 93 个字,自行编出"同济第七版高数、
#: 马文蔚大物、马原2023修订版"一整套细节,生成一篇**假资料帖**。
_DECOY_RE = re.compile(
    r"这根本不是(复习|学习|考试|考研)?资料|不是(复习|学习)资料"
    r"|看看(他们|他|她|朋友|舍友|室友)(是什么|啥)?反应|分享给(你的)?朋友(看看|试试)"
    r"|整蛊|恶搞|愚人节|整人|上当了|被骗了|套路|恶作剧"
    # 伪装成正经资料格式的恶搞包会自己承认:"仅供娱乐/玩梗/梗图素材"
    # —— 它连目录章节都排得像模像样(实测那篇"奶蛙学复习资料"列了
    # 绪言/第一章/第二章),只看结构判断不出来,只能认这句自我声明。
    r"|仅供娱乐|玩梗|梗图|趣味(二创|素材)|二创素材|考考(他|她|ta|TA)"
)

#: 同一标题被采集多次(库里 `考研计算机408` 出现 14 次),按标题只留最早那篇。
#: 用 `min(id)` 而不是 `max(read_num)`:正文内容基本相同,最早那条是原始采集,
#: 后续的往往是重复抓取;而 `max(read_num)` 在 ONLY_FULL_GROUP_BY 下要绕,
#: 绕出来还容易选到标题不同、正文相同的那条。
#:
#: `order by` 第一项是"交付型"打分:MySQL 里布尔表达式就是 0/1,
#: 交付型且非资讯的排前面。
#:
#: ★ 第二项从 `a.read_num desc` 改成 `a.id desc`(2026-11-23,全库量过):
#:   `read_num` 在库里**没有区分度** —— 12,811 篇文章均值 49,>1,000 的只有
#:   77 篇(0.6%),最高 41,404 是唯一一条。这批源都是小号,阅读量是"号有多大"
#:   而不是"这篇好不好";拿它排序等于按噪声排队,而且**稳定地**把那三五篇
#:   高读数排在最前 —— 用完一遍之后池子就退化成随机取。
#:   改成按 `id` 新近度:库里每天还在进新料(近期约 200~1,400 篇/周),
#:   新近的选题时效性更好;去重由 `external_ref` 保证,不会重复用。
_CAND_SQL = """
select a.id, a.title, a.content, a.read_num, a.quality, a.pan_types,
       (a.title regexp %(deliv)s and not (a.title regexp %(news)s)) as delivery
  from wechat_articles a
  join (select min(id) as mid
          from wechat_articles
         where length(content) > 200
           and title regexp %(pat)s
           and not (title regexp %(junk)s)
         group by title) g on g.mid = a.id
 order by delivery desc, a.id desc
 limit %(lim)s
"""


def candidates(limit: int = 20, st: Settings | None = None) -> list[dict]:
    """取候选源。**不去重已用过的** —— 那一步在 `build_materials` 里按
    `external_ref` 做,因为要一次查库拿到全集才准。"""
    st = st or get_settings()
    rows = redu_db.query(_CAND_SQL, {"pat": _RESOURCE_TITLE, "deliv": _DELIVERY_HINT,
                                     "news": _NEWS_HINT, "junk": _JUNK_TITLE,
                                     "lim": int(limit)}, st=st)
    out: list[dict] = []
    for r in rows:
        title = clean_title(r.get("title") or "")
        if not title:
            continue
        sents = strip_promo(r.get("content") or "")
        body = "。".join(sents)
        out.append({
            "ref": f"{SOURCE_TAG}:{r['id']}",
            "id": r["id"],
            "title": title,
            "raw_title": r.get("title") or "",
            "body": body,
            "keep": len(body),
            "delivery": bool(r.get("delivery")),
            "decoy": bool(_DECOY_RE.search(body)),
            "read_num": int(r.get("read_num") or 0),
            "quality": int(r.get("quality") or 0),
            "pan_types": r.get("pan_types") or "",
        })
    return out


# ---------------------------------------------------------------------------
# 生成入库
# ---------------------------------------------------------------------------
def build_materials(db: Session, *, limit: int = 3, platform: str = "",
                    dry_run: bool = True, st: Settings | None = None) -> dict:
    """从 redu 选题 → LLM 重写 → 过四道闸 → 入物料池。

    `platform` 为空时按 `weibo/zhihu/tieba` 轮转(素材要按平台文体写,
    否则 `plan()` 会把知乎长文派给微博)。
    """
    from app.db.models import Material
    from app.infra.domains import infer_domain
    from app.services import body_quality, content_guard, risk_rules
    from app.services.rewriter import _recent_bodies, risky_hit
    from app.services.similarity import too_similar
    from vendor import llm_client
    from vendor._compat import get_logger

    log = get_logger(__name__)
    st = st or get_settings()
    allowed = [d.strip() for d in (st.redu_domains or "").split(",") if d.strip()]

    # ---- 1. 拿候选 & 过滤 ----
    try:
        cands = candidates(limit=max(limit * 4, 12), st=st)
    except redu_db.ReduUnavailable as exc:
        return {"ok": False, "reason": f"redu 库不可达:{exc}", "created": [],
                "rejected": [], "warned": [], "scanned": 0}

    used = {r for r in db.execute(select(Material.external_ref)).scalars().all() if r}
    pool = []
    skipped = {"短": 0, "已用": 0, "赛道": 0, "资讯": 0, "整蛊": 0}
    for c in cands:
        if c["ref"] in used:
            skipped["已用"] += 1
            continue
        # ★ 只要**交付型**。资讯型(招考公告/新闻播报)洗完再长也不是"资料",
        #   发成分享帖既不像人话也推不动转存 —— 它的正确用途是资讯,不是本系统。
        if not c["delivery"]:
            skipped["资讯"] += 1
            continue
        if c.get("decoy"):
            skipped["整蛊"] += 1
            continue
        # 交付型/资讯型用不同门槛,理由见 `_MIN_KEEP_*` 的注释
        need = _MIN_KEEP_DELIVERY
        if c["keep"] < need:
            skipped["短"] += 1
            continue
        c["domain"] = infer_domain(c["title"], c["body"])
        if allowed and c["domain"] not in allowed:
            skipped["赛道"] += 1
            continue
        pool.append(c)
        if len(pool) >= limit:
            break

    if not pool:
        return {"ok": True, "reason": "没有可用的新选题", "created": [],
                "rejected": [], "warned": [], "scanned": len(cands),
                "skipped": skipped}

    # ---- 2. 逐条生成 ----
    from app.infra.license import llm_credentials
    cred = llm_credentials(st)
    base_url, api_key = cred if cred else (st.llm_base_url, st.llm_api_key)

    plats = ["weibo", "zhihu", "tieba"]
    history = list(_recent_bodies(db, hours=72))
    created: list[dict] = []
    rejected: list[dict] = []
    warned: list[dict] = []

    for i, c in enumerate(pool):
        plat = platform or plats[i % len(plats)]
        got = None
        if base_url and api_key:
            got = llm_client.draft(
                base_url, api_key, st.llm_model,
                topic=c["title"],
                # 洗后的正文当"资源说明"喂进去:它包含"包含什么/适合谁",
                # 比只有标题生成的内容具体得多
                resource=c["body"][:_FEED_MAX],
                my_link="",                     # ★ 全平台正文无链,链接由发布层按 link_mode 补
                persona="资源帝",
                platform=plat,
                timeout=st.llm_timeout,
                # ★ 素材来自外部库,必须锁死"不许编细节"。不锁的实测后果:
                #   93 字的源 → 编出"同济第七版/马文蔚大物/马原2023修订版"。
                grounded=True,
            )
        if not got:
            # LLM 不可用/超时 → 退回洗后正文(仍是干货,只是不带平台文体)。
            # ★ 回退门槛用**资讯型**的 350,不是交付型的 80:交付型那 80 字
            #   是"资源清单",脱离 LLM 的扩写直接当帖发就太短了。
            if len(c["body"]) >= _MIN_KEEP_NEWS:
                got = {"titles": [c["title"]], "content": c["body"]}
                log.info("redu #%s LLM 未返回,退回原正文", c["id"])
            else:
                rejected.append({"ref": c["ref"], "reason": "LLM 未返回且原文过短"})
                continue

        title = pick_title(got.get("titles") or [], c["title"])
        body = (got.get("content") or "").strip()
        blob = f"{title}\n{body}"

        # ---- 3. 四道闸(与 /materials/import 同一套) ----
        bad = [x for x in body_quality.lint(blob) if x.get("level") == "bad"]
        if bad:
            rejected.append({"ref": c["ref"], "reason": "; ".join(x["detail"] for x in bad)})
            continue
        why = risky_hit(blob)
        if why:
            rejected.append({"ref": c["ref"], "reason": f"命中高危词「{why}」"})
            continue
        ok, guard_why = content_guard.audit(blob)
        if not ok:
            rejected.append({"ref": c["ref"], "reason": guard_why})
            continue
        # ★ 违规风险分级(2026-11-23):redu 源本身就是引流文,LLM 重写后
        #   仍可能带出"请支持正版/考前答案"这类句式。block/rewrite 一律不入池,
        #   只有 watch 放行(记录在 `warned` 里,由面板展示)。
        risk = risk_rules.report(blob, platform=plat)
        if risk["level"] in (risk_rules.BLOCK, risk_rules.REWRITE):
            rejected.append({"ref": c["ref"],
                             "reason": f"违规风险[{risk['level']}]:{risk['summary']}"})
            continue
        if risk["hits"]:
            warned.append({"ref": c["ref"],
                           "detail": [h["why"] for h in risk["hits"]]})
        dup = too_similar(blob, history)
        if dup:
            rejected.append({"ref": c["ref"], "reason": f"与已有素材过于相似:{dup[:30]}…"})
            continue

        history.append(blob)
        if dry_run:
            created.append({"ref": c["ref"], "platform": plat, "title": title,
                            "len": len(body), "dry_run": True})
            continue

        m = Material(title=title, body=body, domain=c["domain"], platform_hint=plat,
                     persona="资源帝", state="pending", external_ref=c["ref"],
                     created_at=datetime.now())
        db.add(m)
        db.flush()
        created.append({"ref": c["ref"], "platform": plat, "title": title,
                        "len": len(body), "material_id": m.id})

    if not dry_run and created:
        db.commit()
    log.info("redu 选题生成:候选 %d,入池 %d,拒 %d,跳过 %s",
             len(cands), len(created), len(rejected), skipped)
    return {"ok": True, "scanned": len(cands), "created": created,
            "rejected": rejected, "warned": warned, "skipped": skipped}


def report_ping(db: Session, st: Settings | None = None) -> tuple[bool, dict]:
    """ping 业务库并把结论落成**独立告警**（成功即恢复确认）。

    ## 为什么不能只靠 `job_warn("redu", ...)`
    取材作业有多个正常跳过分支（未启用 / 库存已满 / dry-run），它们都报
    `job_warn`。结果就是"库连不上"被一堆"本轮不取材"埋掉，看板上看不出
    环境断了。这里按 `(redu_unreachable, ping)` 单独记账，恢复时主动 resolve，
    否则一次故障会让告警永远挂着。

    未启用是配置态，不是故障：只摘旧告警，不新报。
    """
    from app.services.alerting import raise_alert, resolve_alert

    st = st or get_settings()
    if not st.redu_enabled:
        resolve_alert(db, REDU_PING_ALERT, "ping")
        return True, {"ok": True, "detail": "redu 未启用", "enabled": False,
                      "skipped": True}
    ok, detail = redu_db.ping(st)
    if ok:
        resolve_alert(db, REDU_PING_ALERT, "ping")
    else:
        raise_alert(db, REDU_PING_ALERT, "ping",
                    f"业务库 ping 失败:{detail}"[:300], st=st)
    return ok, {"ok": ok, "detail": detail, "enabled": True}


def stats(st: Settings | None = None) -> dict:
    """给面板/doctor 的体检数字。**连不上也返回结构**,不抛。"""
    st = st or get_settings()
    ok, detail = redu_db.ping(st)
    out: dict = {"ok": ok, "detail": detail, "enabled": st.redu_enabled}
    if not ok:
        return out
    try:
        r = redu_db.one(
            "select count(*) total,"
            " sum(length(content) > 200) usable,"
            " sum(title regexp %(pat)s) mine"
            " from wechat_articles", {"pat": _RESOURCE_TITLE}, st=st)
        out.update({"articles_total": int(r["total"] or 0),
                    "articles_usable": int(r["usable"] or 0),
                    "articles_mine": int(r["mine"] or 0)})
    except redu_db.ReduUnavailable as exc:
        out.update({"ok": False, "detail": str(exc)[:160]})
    return out
