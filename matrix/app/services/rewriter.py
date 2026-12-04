# -*- coding: utf-8 -*-
"""AI 仿写 + 混淆(L3)。

链路:源帖 → LLM 仿写 → 语义混淆 → 相似度校验 → 入库成物料。

★ **同物料多号分发**时,必须生成 N 个**互不相同**的版本
(`obfuscate_variants`),两两相似度 < 0.7。
同一个版本投多个号 = 撞车,平台侧看到的是同一段文本从不同号发出,
**这是最容易被一锅端的特征**。

★ **换链兜底**:没有 LLM(或调用失败)时正文退回原文,而原文带的是
**原作者**的链 —— 照原样发就是帮别人导流,转存换链全白干。LLM 偶尔
不听话漏了链,同样兜住(`_ensure_our_link`)。
"""
from __future__ import annotations

import json
import random
import re
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Material, PanLink
from app.infra.domains import infer_domain
from app.services.obfuscator import obfuscate
from app.services.similarity import too_similar
from config.settings import Settings, get_settings
from vendor._compat import get_logger

logger = get_logger(__name__)

#: ★ 同物料多号分发时,逐版本轮换人格 —— 这是让 N 个版本真正"不一样"的唯一可靠手段
PERSONA_CYCLE = ("正常路人", "资源帝", "随性", "技术老炮", "萌新", "热心网友")

#: ★ 防封硬校验(2026-11-04 文案研究落地,LLM 输出的最后一道闸)。
#:   prompt 已禁这些词,但 LLM 偶尔不听话 —— 命中即丢稿,别赌平台的审核
#:   线。词表**刻意保守**(宁漏勿枉):误杀好稿比漏过一个软词损失大,
#:   真正高危的是导流词和硬承诺,极限词只收最扎眼的全词。
#:   ⚠️ 别加裸 "V"/"免费"/"最" —— "https" 里有 v,"免费分享"在本领域
#:   是正常话术,"最"单字误杀率太高(取"全网最/最强"全词)。
_RISKY_RE = re.compile(
    r"加微信|加V(?!ideo)|微信(?:群|领|号)|加我好友|私聊我|扫码|二维码|"
    r"扣扣|Q群|QQ群|"
    r"全网最|100%|永久免费|包过|包赚|稳赚|必过|"
    r"速抢|限时优惠|错过再等|最后一天|内部渠道")


def risky_hit(text: str) -> str | None:
    """返回命中的高危词(无命中返回 None)。"""
    m = _RISKY_RE.search(text or "")
    return m.group(0) if m else None


def _recent_bodies(db: Session, hours: int = 24) -> list[str]:
    """近 `hours` 小时的物料正文。

    ⚠️ 以前这个 `hours` 参数**被忽略**了 —— 直接 `select(Material.body)`
    拉全表。后果是新物料要跟一个月前的所有内容比相似度,
    "历史上发过一样的内容"会一直拦着今天,好物料被成片丢弃。
    """
    since = datetime.now() - timedelta(hours=hours)
    rows = db.scalars(select(Material.body).where(
        Material.created_at >= since)).all()
    return [b for b in rows if b]


def _ensure_our_link(body: str, pan_link: PanLink | None, link: str) -> str:
    """★ 换链兜底:入库前正文必须最终指向**我们的**链。

    两条来路会漏:
    1. 没有 LLM(或调用失败)时退回原文 —— 原文带的是**原作者**的链,
       照原样发 = 帮别人导流,转存换链全白干;
    2. LLM 偶尔不听话,漏了"我的网盘链接必须原样出现在正文里"这条指令。

    处置:原链在正文里就地替换(可能出现多次,全换);原文没有原链、
    也没有我们的链,就明文拼上。已经带对的(听话的 LLM 输出)原样返回。
    """
    if not link:
        return body
    origin = (pan_link.origin_url if pan_link else "") or ""
    if origin and origin in body:
        return body.replace(origin, link)
    if link in body:
        return body
    return f"{body}\n\n链接:{link}"


#: 知乎去链化引导语(2026-11-06 风控复盘)。正文不再出现网盘链 ——
#: 网盘链统一放"主页简介的资料站"(导航页,VPS nginx 静态托管)。
#: 变体随机选,配 obfuscator 零宽/间距扰动,避免 CTA 模板指纹。
_NAV_CTAS = (
    "资料已经打包整理好,需要的同学去我主页简介的资料站自取。",
    "完整资料包放进了个人简介的资料站,直接自取就好。",
    "获取方式见我主页简介,资料都整理在同一个资料站里。",
    "篇幅有限放不下链接,全套资料我收在主页简介的资料站了。",
    "需要的直接看我主页简介,资料站里都备好了。",
)

#: 贴吧/微博去链引导语(2026-11-06):话术要贴平台习惯,直接复用
#: 知乎版"资料站"反而像跨平台复制模板(同质化连坐)
_TIEBA_CTAS = (
    "资料都打包好了,进我主页或看签名自取就行。",
    "全套资料整理在我个人主页了,需要的直接拿。",
    "点我头像进主页就能看到资料入口,自取。",
)
_WEIBO_CTAS = (
    "资料都整理好放在简介里了,需要的自取。",
    "完整合集看我主页简介,持续更新。",
)

#: ⚠️ 免责声明模板 —— **2026-11-23 已停用,保留常量只为让 `strip_selfreport`
#: 的测试有真实样本**。不要再往正文里贴。
#:
#: 旧的假设是「同行 70 条采样里声明出现率高 ⇒ 声明能降低举报风险」。
#: 这个因果推反了:同行贴声明是因为**他们确实在分发未授权内容**,声明是
#: 他们的风险对冲;而平台的判据是"是否未经授权传播",不看你写没写"侵删"。
#: 更糟的是 `请支持正版/如有侵权请联系删除` 明确写出了"我知道这是盗版",
#: 版权方投诉时它就是证据 —— 我们等于替对方把举证做完了。
_DISCLAIMERS_UNUSED = (
    "资料均整理自网络公开渠道,仅供学习交流,请勿商用;如有侵权请联系删除。",
    "声明:内容来源网络收集整理,禁止商用,侵删。",
    "所有资源仅供个人学习使用,请支持正版;如涉侵权请联系我删除。",
    "资料源于网络,仅供学习参考,如有侵权秒删。",
)


#: 正文里任何网盘域名的裸链(LLM 可能带入非追踪源的新盘链)
_PAN_URL_RE = re.compile(
    r"https?://(?:pan\.quark\.cn|pan\.baidu\.com|pan\.xunlei\.com|"
    r"drive\.uc\.cn|cloud\.189\.cn|(?:www\.)?alipan\.com|"
    r"www\.123(?:684|pan)\.(?:com|cn))\S*")


def _zhihu_de_link(body: str, pan_link: PanLink | None, link: str,
                   platform: str = "zhihu") -> str:
    """正文去链化:剥掉原链和我们的链,尾部加平台口味引导。

    依据(2026-11-06 检索复盘):2026 年知乎带外链内容折叠率 >70%,
    引流合规通道 = 专栏/简介/回答;100% 带链发文是"广告机器"特征,
    很可能就是两个知乎号被行为风控标记的诱因之一。链路变成:
    正文(无链) → 主页简介/签名 → 资料站导航页/短链 → 网盘链。
    贴吧/微博复用本逻辑(2026-11-06 调研:贴吧外链秒删;微博导流
    博文一周 ≥2 条挂 24h 黄条),CTA 按平台换池防跨平台模板指纹。

    ★ 2026-11-20 修两处**只剥不管善后**的毛病(存量素材实证):
    1. 剥链只认 `地址:URL`,遇到 `地址在这:URL` 就只剥 URL,留下
       "需要的自己转存,地址在这:" 这种**悬空引子** —— 读者一看就是
       模板没填好。现在逐行剥、记录被剥的行、只修这些行(全量扫会误删
       "步骤如下:" 这类正常引导)。
    2. CTA/声明**无条件追加**,LLM 自己写过一句就变两遍。改成先看尾部
       有没有(见 body_quality.has_cta)。
    """
    from app.services.body_quality import has_cta, tidy_after_delink

    origin = (pan_link.origin_url if pan_link else "") or ""
    urls = [u for u in (origin, link) if u]
    lines = (body or "").split("\n")
    touched: set[int] = set()
    for i, line in enumerate(lines):
        had = False
        for u in urls:
            if u and u in line:
                # 先剥"引导词(+修饰)+冒号+URL"整体,再兜底剥裸 URL
                line = re.sub(
                    r"(?:链接|传送门|地址|网盘|资源)[^。！？!?\n]{0,10}[:：]\s*"
                    + re.escape(u), "", line)
                line = line.replace(u, "")
                had = True
        if _PAN_URL_RE.search(line):
            line = _PAN_URL_RE.sub("", line)
            had = True
        if had:
            touched.add(i)
        lines[i] = line

    body = tidy_after_delink("\n".join(lines), touched)

    ctas = {"tieba": _TIEBA_CTAS, "weibo": _WEIBO_CTAS}.get(platform,
                                                            _NAV_CTAS)
    # ★ 2026-11-23 起**不再追加免责声明**,已有的还要剥掉。
    #   理由不是"声明没用",是它**有害**:`请支持正版/如有侵权请联系删除`
    #   在平台侧读作"我分享的是未授权内容",等于随帖附了一份自认书。
    #   实测存量 59 条物料里 24 条(41%)都带着这句 —— 全是我们自己贴的
    #   (`_DISCLAIMERS` 干的好事)。见 `risk_rules` 模块头注释。
    from app.services.risk_rules import strip_selfreport
    body, dropped = strip_selfreport(body)
    if dropped:
        logger.info("剥掉盗版自认声明 %d 句: %s", len(dropped), dropped[0][:40])

    parts = [body]
    if not has_cta(body):
        parts.append(random.choice(ctas))
    return "\n\n".join(p for p in parts if p)


def _seal_body(body: str, pan_link: PanLink | None, link: str,
               platform: str = "tieba", st: Settings | None = None) -> str:
    """入库前正文封口:按平台/模式选"原样带链"或"去链化引导"。

    2026-11-06 平台风控调研后扩展:贴吧/微博也支持无链模式 ——
    贴吧外链机审秒删且被删累积账号风险分;微博导流博文一周 ≥2 条
    官方挂 24h 黄条。模式由 settings.{tieba,weibo}_link_mode 控制。
    """
    st = st or get_settings()
    if platform == "zhihu" and st.zhihu_link_mode == "profile_nav" and link:
        return _zhihu_de_link(body, pan_link, link)
    if platform in ("tieba", "weibo") and link:
        mode = getattr(st, f"{platform}_link_mode", "body")
        if mode == "none":
            return _zhihu_de_link(body, pan_link, link, platform=platform)
    return _ensure_our_link(body, pan_link, link)


def rewrite_one(title: str, body: str, my_link: str = "",
                persona: str = "正常路人", platform: str = "tieba",
                st: Settings | None = None) -> tuple[str, str] | None:
    """调 LLM 仿写一次。失败返回 None(**不抛** —— 仿写是旁路,拿不到就退回原文)。"""
    st = st or get_settings()
    # LLM 凭据:云代理开启时走授权服务器(真实 key 不在本地),否则用 .env
    from app.infra.license import llm_credentials
    cred = llm_credentials(st)
    base_url, api_key = cred if cred else (st.llm_base_url, st.llm_api_key)
    if not (base_url and api_key):
        logger.warning("未配置 LLM,跳过仿写")
        return None
    from vendor.llm_client import rewrite

    r = rewrite(base_url, api_key, st.llm_model,
                title=title, content=body, my_link=my_link,
                persona=persona, platform=platform, timeout=st.llm_timeout)
    if not r:
        return None
    return r["title"], r["content"]


def make_material(db: Session, *, source_post=None, pan_link: PanLink | None = None,
                  title: str = "", body: str = "", domain: str = "",
                  persona: str = "正常路人", platform: str = "tieba",
                  n_variants: int = 1, st: Settings | None = None) -> list[Material]:
    """生成物料(可指定生成 n 个互不相同的版本)。返回入库的 Material 列表。

    `n_variants > 1` 用于**同物料多号分发**。
    """
    st = st or get_settings()
    src_title = title or (source_post.snippet[:64] if source_post else "")
    src_body = body or (source_post.snippet if source_post else "")
    link = (pan_link.our_url if pan_link else "")

    got = rewrite_one(src_title, src_body, link, persona, platform, st)
    base_title, base_body = got if got else (src_title, src_body)

    #: ★ 每个版本带自己的标题。**不要**给标题加 `#1` / `#2` 后缀 ——
    #   平台侧看到"同一个标题、不同数字后缀"从不同号发出来,
    #   那就是明写着"我是批量生成的",比内容像更容易一锅端。
    #   LLM 每次用不同人格,标题本来就会不一样;没有 LLM 时老实只出一版。
    versions: list[tuple[str, str]] = []
    if n_variants <= 1:
        versions = [(base_title,
                     obfuscate(_seal_body(base_body, pan_link, link, platform, st),
                               st.obfuscate_density))]
    else:
        for i in range(n_variants):
            p = PERSONA_CYCLE[i % len(PERSONA_CYCLE)] if i else persona
            one = rewrite_one(src_title, src_body, link, p, platform, st)
            if not one:
                logger.warning("第 %d 个版本仿写失败,多版本降级为 %d 个",
                               i + 1, len(versions))
                break
            versions.append((one[0],
                             obfuscate(_seal_body(one[1], pan_link, link, platform, st),
                                       st.obfuscate_density)))
        if len(versions) < 2:
            versions = [(base_title,
                         obfuscate(_seal_body(base_body, pan_link, link,
                                              platform, st),
                                   st.obfuscate_density))]
            n_variants = 1

    # ★ 相似度把关:跟历史撞车 / 版本之间不够散,都要拦下
    history = _recent_bodies(db, st.similarity_window_hours)
    out: list[Material] = []
    for i, (v_title, t) in enumerate(versions):
        hit = too_similar(t, history, st.similarity_threshold)
        if hit:
            logger.warning("物料与历史内容相似度过高,已丢弃(第 %d 个版本)", i + 1)
            continue
        # ★ 防封硬校验(2026-11-04):高危词命中即丢 —— 平台对导流词/
        #   极限词的审核是秒删级,赌不起。与相似度拦截同一纪律:丢版本
        #   不丢整单(n_variants>1 时其余版本照常入库)。
        risky = risky_hit(v_title) or risky_hit(t)
        if risky:
            logger.warning("物料含高危词 %r,已丢弃(第 %d 个版本)", risky, i + 1)
            continue
        m = Material(pan_link_id=pan_link.id if pan_link else None,
                     source_post_id=source_post.id if source_post else None,
                     title=v_title, body=t,
                     #: ★ 领域兜底推断(2026-11-04 领域错配治理):调用方没传
                     #:   domain 时按标题/正文关键词推断 —— plan() 的领域闸
                     #:   对空领域素材不过滤,素材不标领域 = 闸门失效。
                     domain=domain or infer_domain(v_title, t),
                     #: ★ 平台归属(2026-11-06):正文按哪个平台的文体/CTA
                     #:   生成的,就记哪个 —— plan() 靠它拦跨平台派单
                     platform_hint=platform,
                     persona=persona, state="pending")
        db.add(m)
        db.flush()
        out.append(m)
        # ★ 自己新生成的也要进 history,否则同批次内两个版本互相比不到。
        #   这一行同时是"out 内两两相似度 < 阈值"的**唯一保证** ——
        #   每个版本入库前都跟 history 全量比过,而 history 里含着同批次
        #   先入库的版本,所以任意两版都已被比过一次。事后不需要、也不该
        #   再补一条 pairwise 复查:那就是永远不触发的假安全网(第 6 轮已删,
        #   真机制由冒烟第 5 组"同批次撞车 → 后进的被拦"锁定)。
        history.append(t)

    # ★ 这里**不做** pairwise 两两复查:每个版本入库前都已跟 history
    #   (含同批次先入库版本,见上面的 history.append)全量比过 ——
    #   out 内任意两版的相似度必然 < 阈值,复查永远不触发。
    #   曾经的"多版本两两相似度警告"就是这种死代码(假安全网):
    #   看着像把关,实际一次都不响,还会让人以为两两散度由它负责。
    #   真机制 = history 互比,由冒烟第 5 组锁定。
    db.commit()
    return out


def persona_for(personas: str, hour: int | None = None) -> str:
    """★ 人格按时段轮换:白天轻松人格、晚上专业人格。避免同号风格固化。

    ★ 2026-10-24 夜审第 2 轮:删掉函数内的 `from datetime import datetime`
    (顶层已导入)。函数内 import 同名 = 该名字在整个函数里都是局部的,
    前面任何一处裸用都会 UnboundLocalError —— smoke main() 为此炸过两次。
    """
    h = hour if hour is not None else datetime.now().hour
    pool = [p.strip() for p in (personas or "正常路人").split(",") if p.strip()]
    if not pool:
        return "正常路人"
    if 6 <= h < 18:
        order = ["随性", "正常路人", "萌新", "热心网友"]
    elif 18 <= h < 24:
        order = ["技术老炮", "资源帝", "正常路人"]
    else:
        order = ["资源帝", "技术老炮", "随性"]
    for want in order:
        if want in pool:
            return want
    return pool[0]
