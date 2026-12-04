# -*- coding: utf-8 -*-
"""干货工坊(2026-11-06 同行配方一:70/30 内容配比)。

同行 70 条采样实证:账号画像靠"70% 真干货 + 30% 合集引流"建立 ——
100% 带链合集帖 = 广告机器教科书特征,是三平台风控判"营销号"的
共同诱因(知乎折叠/微博黄条/贴吧风险分,判的都是"营销号模式")。

本模块三件事:
- `is_drygoods()`   判定:pan_link_id 与 source_post_id 双空 = 干货
                    (正常补料器素材至少带其一,天然区分,免加列)
- `dry_ratio()`     近 N 天该平台已发帖中干货占比;**没发过 → 0.0**
                    —— 对齐"新号前 3 篇纯干货"的养号纪律
- `ensure_drygoods()` 计划前盘点:占比 < 目标且该 (域,平台) 干货库存
                    为 0 时,LLM 现写一条**纯干货**(无链、无 CTA、
                    不提获取方式 —— 转化只靠简介/签名,正文零引流)

硬闸在 strategist.plan():低于配比的平台,账号只消费干货素材。
"""
from __future__ import annotations

import json
import random
import re
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import Account, Material, PublishTask, PublishedPost
from config.settings import Settings
from vendor._compat import get_logger

logger = get_logger(__name__)

#: 干货帖的平台规格:字数/文体(跟平台原生内容形态对齐,写得太像
#: 别家的长文也是指纹)
#: ★ 知乎规格 2026-11-06 按调研升级(引流实战复盘 8 个月数据):
#:   ①高流量回答三类 = 避坑复盘(负面经验传播力最强)/对比评测/深度
#:   分析;②开头前 60 字定生死(信息流只展示前两行),直接给结论或戳
#:   痛点,不"谢邀"不自我介绍;③800-1500 字有排名加成;④结尾留开放
#:   讨论钩子 —— 评论是权重最高的正向信号(威尔逊排序的输入)
_SPECS: dict[str, str] = {
    "zhihu": ("800-1500 字的知乎回答体,三类选题任选其一:避坑复盘型"
              "(讲自己和别人踩过的坑,负面经验最有传播力)/对比评测型"
              "(两个方案怎么选,逐维度对比)/深度分析型(大多数人说错的"
              "常识)。开头前两行必须直接给结论或戳痛点,禁止'谢邀'和"
              "自我介绍;正文分点论证、有真实细节;结尾用一个开放的"
              "提问式钩子收尾,引导读者评论讨论,不要总结陈词"),
    "tieba": ("200-450 字的贴吧帖子,避坑清单/盘点口吻,口语化,可以带"
              "一点贴吧社区语感"),
    "weibo": ("140-300 字的微博正文,干货浓缩,可以直接分点,别写成小作文"),
}

#: 正文安全线:干货帖出现任何一条都直接作废重来(两次不过就放弃本次,
#: 宁缺毋滥 —— 一条带链"干货"比没有更糟)
#: ★ 2026-11-06 修正:禁的是**引流引导**(链接/网盘/联系方式/获取动作),
#:   不是"资料"这个内容词 —— 考研干货帖里"复习资料/学习资料"是正常
#:   表达,一刀切会把考研域干货全绞死(实测两连作废暴露)。所以只拦
#:   "资料站/领资料"这类**获取指向**搭配。
_UNSAFE_RE = re.compile(
    r"https?://|t\.cn|pan\.|网盘|链接|二维码|微信|QQ|加我|私我|私聊|"
    r"看主页|看简介|看签名|资料站|资料包|领资料|资料领取|自取", re.I)


def is_drygoods(m: Material) -> bool:
    """干货判定:无盘链且无源帖。正常补料器素材至少带其一。"""
    return m.pan_link_id is None and m.source_post_id is None


#: ★ 安全库存(2026-11-09):每个 (域,平台) 至少备这么多条 pending 干货。
#:   旧逻辑"库存为 0 才补"让库存永远在 0~1 震荡 —— 发掉唯一一条后,
#:   只要 LLM 当轮失败,当天就是零产出。备料是异步的、发帖是定点的,
#:   两者之间必须有缓冲天数。取 2 = 两天的量,不至于囤太多过期内容。
SAFE_STOCK = 2


def dry_ratio(db: Session, platform: str, days: int = 14) -> float:
    """近 `days` 天该平台已发帖的干货占比(0-1)。

    ★ 没发过 → 0.0:新号必须先干货后引流(同行纪律"前 3 篇纯干货"),
    所以"零发布"按"配比未达标"处理,逼首发走干货。
    """
    since = datetime.now() - timedelta(days=days)
    rows = db.execute(
        select(Material.pan_link_id, Material.source_post_id)
        .join(PublishTask, PublishTask.material_id == Material.id)
        .join(PublishedPost, PublishedPost.task_id == PublishTask.id)
        .join(Account, Account.id == PublishTask.account_id)
        .where(Account.platform == platform,
               PublishedPost.published_at >= since)).all()
    if not rows:
        return 0.0
    dry = sum(1 for pl, sp in rows if pl is None and sp is None)
    return dry / len(rows)


def under_ratio_platforms(db: Session, st: Settings) -> set[str]:
    """配比未达标(干货占比 < 目标)的平台集合,给 plan() 做硬闸。"""
    if not st.drygoods_enabled:
        return set()
    accts = db.scalars(
        select(Account.platform).where(Account.enabled.is_(True))
        .distinct()).all()
    return {p for p in accts
            if dry_ratio(db, p, st.drygoods_window_days) < st.drygoods_ratio}


# ============================ 生成 ============================

def _llm_ready(st: Settings) -> bool:
    from app.infra.license import llm_credentials
    cred = llm_credentials(st)
    base_url, api_key = cred if cred else (st.llm_base_url, st.llm_api_key)
    return bool(base_url and api_key)


def _llm_endpoint(st: Settings) -> tuple[str, str]:
    from app.infra.license import llm_credentials
    cred = llm_credentials(st)
    base_url, api_key = cred if cred else (st.llm_base_url, st.llm_api_key)
    return base_url or "", api_key or ""


_TOPICS = (
    "新人最容易踩的坑盘点", "一份能直接照做的入门路线", "常见误区逐条拆解",
    "过来人才敢说的实话合集", "免费资源怎么找才靠谱的经验", "时间规划的真实建议",
    "选择困难时的判断标准", "被问烂了但每次都要解释的问题",
    #: 2026-11-06 调研补充(实战复盘:负面经验/对比评测传播力最强)
    "我踩过最大的一个坑的完整复盘", "两种主流做法到底该怎么选",
    "大多数人一开始就做错的那件事", "为什么你很努力却没效果的原因拆解",
)


def _norm_title(t: str) -> str:
    """标题规范化:去掉标点/空白/emoji,只留字词用于比较。"""
    return re.sub(r"[^\w\u4e00-\u9fff]", "", t or "")


def _too_similar(title: str, others, prefix: int = 6) -> bool:
    """撞题判定(2026-11-09):LLM 在同一选题池里反复写,极易撞题。

    ★ 为什么不用字集 Jaccard:实测《择校三个误区,踩一个就白复习半年》与
      《择校三个误区,考研资料堆里踩出来的坑》字集 Jaccard 只有 0.35,
      **检测不到**,但人一眼就看出是同题 —— 撞题的形态是"开头一模一样、
      后半句各写各的"。所以判**规范化后的公共前缀**,而不是整体相似度。
    """
    a = _norm_title(title)
    if not a:
        return False
    head = a[:prefix]
    for o in others:
        b = _norm_title(o)
        if not b:
            continue
        if len(a) >= prefix and b[:prefix] == head:
            return True
        if len(a) >= 8 and (a in b or b in a):   # 短标题被长标题整句包含
            return True
    return False


def _write_one(domain: str, platform: str, persona: str,
               st: Settings, avoid=()) -> tuple[str, str] | None:
    """LLM 现写一条纯干货。返回 (title, body),两次不过安全线返回 None。

    `avoid`: 已有素材标题 —— 撞题的稿子一样作废重写。内容重复比没内容更糟:
    同一号发两条同题,平台判"重复内容",读者也直接划走。

    ★ 选题池按赛道(2026-11-06 赛道化):注册表里有该赛道的专属选题就
      **只用赛道题** —— 通用骨架题(「新人最容易踩的坑」)交给 LLM 后会被
      它的训练先验带跑(实测:影视号写出《爆款项目为什么死得快》这种
      自媒体运营文,人设当场漂移)。赛道题本身就是域锁定的具体选题,
      多样性靠 5 个种子 × LLM 自由发挥足够了。没有赛道题才退通用池。
    """
    from vendor.llm_client import (_ANTI_CLICHE_RULES,
                                   _ANTI_FABRICATION_RULES, _chat)

    from app.services.tracks import registry

    spec = _SPECS.get(platform, _SPECS["tieba"])
    reg = registry()                    # ★ 内置 ∪ 自定义(内存缓存,无需 db)
    topics = reg[domain].topics if domain in reg else ()
    pool = list(topics) or list(_TOPICS)
    topic = random.choice(pool)
    anchor = (f"必须全程紧扣{domain}领域,举的例子、提到的名词都要来自"
              f"{domain}场景,不许写成其他领域的泛泛经验" if topics else "")
    sys_p = (
        f"你是{domain}领域的资深分享者,当前人设:{persona}。"
        f"写{spec}。主题方向:{topic}(可自行微调得更具体)。{anchor}\n"
        "硬性要求:①正文和标题里绝对不出现任何链接、网盘、二维码、"
        "联系方式,不出现'私我/加我/看主页/看简介/自取/资料站'等任何"
        "获取引导;②不提'资料'的获取方式,纯分享知识与经验;③内容要"
        "具体可执行,有真实细节,不要空话套话;④符合该平台的原生文风。\n"
        f"{_ANTI_FABRICATION_RULES}{_ANTI_CLICHE_RULES}\n"
        '严格只输出 JSON:{"title":"...","body":"..."}')
    for _ in range(2):
        base_url, api_key = _llm_endpoint(st)
        try:
            text = _chat(base_url, api_key, st.llm_model, sys_p, "写",
                         temperature=0.9, timeout=st.llm_timeout)
        except Exception as exc:  # noqa: BLE001
            logger.warning("干货生成 LLM 失败:%s", exc)
            return None
        from app.services.strategist import _parse_json_loose
        parsed = _parse_json_loose(text)
        title = str(parsed.get("title") or "").strip()[:64]
        body = str(parsed.get("body") or "").strip()
        if not title or not body:
            continue
        if _UNSAFE_RE.search(title) or _UNSAFE_RE.search(body):
            logger.warning("干货稿命中安全线(含链/引导语),作废重写")
            continue
        if _too_similar(title, avoid):
            logger.warning("干货稿与已有素材撞题,作废重写:%s", title)
            continue
        return title, body
    return None


def ensure_drygoods(db: Session, st: Settings | None = None) -> int:
    """计划前盘点:配比未达标且库存为 0 的 (域,平台),现写一条入库。

    返回本次生成条数。失败只告警不拦计划 —— 干货缺货的代价是配比
    暂时低一点,不该把整轮计划炸掉。
    """
    st = st or get_settings_safe()
    if not st.drygoods_enabled:
        return 0
    if not _llm_ready(st):
        return 0
    # 需要干货的 (域,平台) = 可发账号画像域 × 配比未达标平台
    accts = [a for a in db.scalars(
        select(Account).where(Account.enabled.is_(True))).all()
        if a.can_post and a.warm_level >= st.warm_post_gate]
    if not accts:
        return 0
    low = under_ratio_platforms(db, st)
    # 库存盘点:pending 且双空的按 (domain, platform_hint) 记 —— 干货文体
    # 随平台(知乎回答体/微博短博/贴吧口语),只按 domain 判会让"知乎有库存"
    # 挡住微博的生成,plan() 再被平台归属闸拦下 = 双输(2026-11-06 补)。
    # 老数据 hint 为空 = 通用,任何平台都算有库存(保守,不重复生成)。
    #
    # ★ 2026-11-09:判据从"库存为 0"改成"库存 < SAFE_STOCK"。
    #   旧逻辑下库存永远在 0~1 之间震荡 —— 今天发掉唯一一条,明天 LLM 一失败
    #   当天就断粮。备料是异步的,发帖是定点的,**必须留缓冲天数**,不能让
    #   一次生成失败直接变成当天零产出。每次作业仍只补 1 条(LLM 调用要花钱)。
    #   ★ 2026-11-18:这段**提到 need 之前** —— 断粮兜底要用 stock 判,
    #   原来 stock 在 need 之后才算,想加这条判据只能再扫一遍库。
    from collections import Counter

    stock: Counter = Counter()
    titles: dict[tuple[str, str], list[str]] = {}
    for m in db.scalars(select(Material).where(Material.state == "pending")).all():
        if is_drygoods(m):
            key = (m.domain, m.platform_hint or "")
            stock[key] += 1
            titles.setdefault(key, []).append(m.title or "")

    need: list[tuple[str, str, Account]] = []
    for a in accts:
        d = a.profile.domain if a.profile else None
        if not d or a.platform not in _SPECS:
            continue
        have = stock[(d, a.platform)] + stock[(d, "")]
        if a.platform in low:
            # 配比未达标:补到缓冲线
            need.append((d, a.platform, a))
        elif have == 0:
            # ★ 断粮兜底(2026-11-18):配比没问题的平台同样会"零库存" ——
            #   转存链这一环断了的时候(今天 4 条 pending 素材全是知乎,
            #   贴吧唯一一条的盘链 status=failed),贴吧/微博计划恒空,
            #   三天零产出。**断粮比配比失衡更致命**:配比低只是文体单调,
            #   断粮是当天一条都发不出去。所以库存 0 时也现写一条纯干货顶上,
            #   与「全平台无链」的口径一致(正文不带链接,CTA 分平台)。
            need.append((d, a.platform, a))
    if not need:
        return 0
    made = 0
    for dom, platform, acc in need:
        have = stock[(dom, platform)] + stock[(dom, "")]   # 通用料可跨平台用
        if have >= SAFE_STOCK:
            continue                      # 缓冲够,不烧 LLM
        from app.services.rewriter import persona_for
        persona = persona_for("随性,正常路人,萌新,热心网友,技术老炮,资源帝")
        avoid = titles.get((dom, platform), []) + titles.get((dom, ""), [])
        r = _write_one(dom, platform, persona, st, avoid=avoid)
        if not r:
            continue
        title, body = r
        m = Material(pan_link_id=None, source_post_id=None,
                     title=title, body=body, domain=dom,
                     #: ★ 平台归属(2026-11-06):干货文体随平台(知乎回答体/
                     #:   微博短博/贴吧口语),不记平台会被 plan() 派错家
                     platform_hint=platform, persona=persona,
                     state="pending")
        db.add(m)
        db.flush()
        stock[(dom, platform)] += 1
        made += 1
        # ★ 日志要写真实理由(2026-11-18):断粮补料也走这条,再打
        #   "配比 X% < 目标 Y%" 就是假日志 —— 配比没达标这句根本成立不了。
        reason = (f"配比 {dry_ratio(db, platform, st.drygoods_window_days) * 100:.0f}%"
                  f" < 目标 {st.drygoods_ratio * 100:.0f}%"
                  if platform in low else f"{platform} 库存 0(断粮兜底)")
        logger.info("干货工坊:%s × %s ← 现写素材#%s《%s》(%s)",
                    dom, platform, m.id, title, reason)
    if made:
        db.commit()
    return made


def get_settings_safe() -> Settings:
    from config.settings import get_settings
    return get_settings()
