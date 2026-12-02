# -*- coding: utf-8 -*-
"""★ 借链（2026-11-24）—— `our_url` 全灭时的过渡通道。

## 为什么需要它
读者视角实测：自有链 **430 条 0 条能打开**。
- 夸克 195 条：`41031 分享者用户封禁链接查看受限`（账号 #7 被封分享权限）
- 百度 235 条：「百度网盘-链接不存在」

自有链只能等换号 + 重新转存才能恢复。在那之前，"一条资源帖都发不出去"
和"用别人的链先发着"之间，用户选了后者。

## 两条借法，优先第一条
1. **就地借**（`local_borrow`）：物料绑的那条 `PanLink`，`our_url` 死了但
   `origin_url` 还活着 —— 同一份资源的另一个地址，内容天然对得上，
   不需要重新生成文案。实测 4 条待发素材全中（南航 / 昆工 / 兰大 / 考研短剧）。
2. **跨资源借**（`pick_borrow`）：从全库活着的原链里按赛道挑一条，
   适合给新素材配链。**必须**用链的标题当选题重写正文，
   否则货不对板（"南航真题"配了一条"英语词汇"的链）。

## 四条硬约束（不许绕过）
- **存活是读者视角的**：只认 `src_alive == 1`，且必须是 `pan_borrow_ttl_h`
  小时内的判决。自己 cookie 探出来的"活"不算（夸克那 195 条就是这么骗人的）。
  自有链走 `own_usable()` 用**同一个 TTL** 判 `alive`（`alive=None` 仍放行）。
- **标题不许带同行引流**：`src_title` 命中 `pan_borrow_deny` 即不可借 ——
  读者点开第一眼看到的就是这个标题。
- **一条链只借一次**：`PanLink.borrow_material_id` 写下来。同一条别人的链被
  多条帖指向，既像批量刷资源，又把"链死了要改帖"的成本乘 N。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Material, PanLink
from config.settings import Settings, get_settings
#: 素材领域 → 原链标题里应出现的关键词。用于"跨资源借"时不错配。
#: ★ 影视的匹配词故意写得很窄:库里 1,159 条原链里有大量番剧/电影,
#:   它们标题干净、活着,但**不属于我们发的赛道**,一放开就会混进考研号里。
_DOMAIN_WORDS = {
    "考研资料": ("考研", "真题", "专业课", "英语", "数学", "政治", "四六级",
                 "法硕", "管综", "教材", "讲义", "笔记", "网课", "课程",
                 "复试", "初试", "择校", "词汇", "阅读", "作文", "高数",
                 "线代", "408", "计算机", "机械", "电气", "医学", "教育",
                 "心理", "护理", "马原", "毛中特", "思政", "上岸", "考公"),
    "影视": ("电影", "剧集", "全集", "4K", "1080P", "纪录片", "番剧"),
    "设计": ("PS", "UI", "素材", "字体", "设计", "模板", "笔刷"),
}


def _deny_words(st: Settings) -> list[str]:
    return [w.strip().lower() for w in (st.pan_borrow_deny or "").split(",") if w.strip()]


def is_borrowable(pan: PanLink | None, st: Settings | None = None,
                  now: datetime | None = None) -> tuple[bool, str]:
    """这条原链能不能借 → `(能/不能, 原因)`。原因要能直接给人看。"""
    st = st or get_settings()
    now = now or datetime.now()
    if pan is None:
        return False, "没有对应盘链"
    if not (pan.origin_url or "").strip():
        return False, "没有原链地址"
    if pan.src_alive != 1:
        if pan.src_alive == 0:
            return False, ("原链已死:" + (pan.src_alive_reason or "读者打不开"))[:120]
        return False, "原链没探过活"
    ttl = timedelta(hours=max(1, int(st.pan_borrow_ttl_h)))
    if pan.src_checked_at is None or pan.src_checked_at < now - ttl:
        return False, f"原链存活判决过期(> {st.pan_borrow_ttl_h}h),要重探"
    title = (pan.src_title or "").lower()
    for w in _deny_words(st):
        if w and w in title:
            return False, f"原链标题带同行引流({w})"
    # ★ 百度分享**几乎都要提取码**:`probe_baidu` 判"活"只看到
    #   「百度网盘 请输入提取码」,看不到里面有什么。缺 `src_pwd` 时读者
    #   点开是个要密码的框 —— 等于死链。夸克不需要码(token 接口
    #   `passcode=""` 能通),所以这条只对百度生效。
    if pan.kind == "baidu" and not (pan.src_pwd or "").strip():
        return False, "百度链缺提取码,读者打不开"
    return True, ""


def _domain_ok(title: str, domain: str) -> bool:
    if not domain:
        return True
    words = _DOMAIN_WORDS.get(domain)
    if not words:
        return True                      # 不认识的领域不拦(第 ㉗ 条:不知道 ≠ 坏)
    return any(w.lower() in (title or "").lower() for w in words)


def _with_code(url: str, code: str) -> str:
    """把提取码按 `?pwd=` 嵌进 URL(没有码就不动)。

    ★ 2026-11-30:自有链也要嵌。`our_url` 是 `/share/pset` 建出来的裸链,
      百度几乎都带码(默认 8888)—— 只发裸链,读者点开是个"请输入提取码"
      的框,等于多一道门槛;而正文里再写一句"提取码 8888"又违反
      「全平台无链、链接只出现在指定落点」的口径。
    """
    code = (code or "").strip()
    if not code or "pwd=" in url:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}pwd={code}"


def _with_pwd(url: str, pan: PanLink) -> str:
    """把原分享的提取码按 `?pwd=` 嵌进 URL。

    ★ 与 `pan_bridge._transfer_baidu/_transfer_quark` 同一个约定:
      码嵌 URL 而不是靠正文里写一句"提取码:xxxx" —— 读者点开就能自动填,
      少一步就少一半人放弃。百度链**必须**嵌(几乎都要码),夸克大多不需要。
    """
    return _with_code(url, pan.src_pwd)



def local_borrow(db: Session, mat: Material,
                 st: Settings | None = None) -> tuple[str, str]:
    """**就地借**:物料绑的那条链,`our_url` 死了但 `origin_url` 还活着。

    返回 `(url, 说明)`;不可借返回 `("", 原因)`。
    这是首选方式 —— 同一份资源换个地址,正文里讲的内容一个字都不用改。
    """
    st = st or get_settings()
    if not getattr(mat, "pan_link_id", None):
        return "", "物料没有绑盘链"
    pan = db.get(PanLink, mat.pan_link_id)
    ok, why = is_borrowable(pan, st)
    if not ok:
        return "", why
    return _with_pwd((pan.origin_url or "").strip(), pan), "就地借(同资源的原链)"


def pick_borrow(db: Session, mat: Material, st: Settings | None = None,
                exclude_kinds: tuple[str, ...] = ()) -> tuple[PanLink | None, str]:
    """**跨资源借**:按素材赛道从活着的原链里挑一条还没借出的。

    返回 `(pan_link|None, 原因)`。挑中的那条**不**在这里写台账 ——
    由调用方在建好物料后写 `borrow_material_id`(否则文案生成失败会白占一条链)。
    """
    st = st or get_settings()
    now = datetime.now()
    cut = now - timedelta(hours=max(1, int(st.pan_borrow_ttl_h)))
    q = (select(PanLink)
         .where(PanLink.src_alive == 1,
                PanLink.origin_url != "",
                PanLink.borrow_material_id.is_(None),
                PanLink.src_checked_at.is_not(None),
                PanLink.src_checked_at >= cut)
         .order_by(PanLink.src_checked_at.desc()))
    if exclude_kinds:
        q = q.where(PanLink.kind.not_in(exclude_kinds))
    deny = _deny_words(st)
    for pan in db.scalars(q).all():
        title = (pan.src_title or "").lower()
        if any(w in title for w in deny if w):
            continue
        if not _domain_ok(pan.src_title or "", mat.domain or ""):
            continue
        if pan.borrow_material_id is not None:
            continue
        return pan, ""
    return None, f"没有可借的 {mat.domain or '任意'} 原链(要么死了、要么都借出去了)"


def claim(db: Session, pan: PanLink, mat: Material) -> None:
    """把这条原链记成"借给这条物料了"。**建好物料之后**再调。"""
    pan.borrow_material_id = mat.id
    db.add(pan)


def release(db: Session, mat_id: int) -> int:
    """物料作废/换链时把占用的原链还回池子。返回还了几条。"""
    rows = db.scalars(select(PanLink).where(
        PanLink.borrow_material_id == mat_id)).all()
    for r in rows:
        r.borrow_material_id = None
        db.add(r)
    return len(rows)


def own_usable(pan: PanLink, st: Settings, now: datetime | None = None) -> tuple[bool, str]:
    """自有转存链能不能作为发布链接 → `(能/不能, 原因)`。

    ★ 2026-11-24 补 TTL（审计 #7）：三态里 `alive=1` 是"读者视角明确判活"，
      但这个判决**会过期** —— 实测链 7/8 在 3 天内死，而
      `pan_supply.refresh` 每轮只抽样 12 条，几天前的 `alive=1` 不等于现在还活着。

    三态口径（与 `is_borrowable` / 导航页一致，不许塌成两态）：
    - `alive == 0` 明确死 → 不用
    - `alive == 1` 且判决在 TTL 内 → 用
    - `alive == 1` 但判决过期 / 缺时间戳 → 不用（降级到借链）
    - `alive is None` 没探过 → **放行**（第 ㉗ 条：不知道 ≠ 坏）

    ## 现场数据（2026-11-24 核实）
    430 条有 `our_url` 的自有链**全部** `alive=0`；3504 条 `alive=None` 的都是
    无自有链的原链，进不了这个分支。 ⇒ 加 TTL 是**防御未来误发**，不是救现网故障。
    """
    now = now or datetime.now()
    if not (pan.our_url or "").strip():
        return False, "没有自有链地址"
    if pan.alive == 0:
        return False, "自有链已死:" + (pan.alive_reason or "读者打不开")
    if pan.alive == 1:
        ttl = timedelta(hours=max(1, int(st.pan_borrow_ttl_h)))
        if pan.alive_checked_at is None:
            return False, "自有链判活缺时间戳"
        if pan.alive_checked_at < now - ttl:
            return False, f"自有链存活判决过期(> {st.pan_borrow_ttl_h}h),要重探"
    return True, ""


def link_of(db: Session, mat: Material, st: Settings | None = None) -> tuple[str, str]:
    """发布时取链的**唯一入口** → `(url, source)`。

    `source` ∈ `own`(自有转存链) / `local`(就地借原链) /
                 `borrow`(跨资源借) / `none`(纯文字发)。
    """
    st = st or get_settings()
    if getattr(mat, "pan_link_id", None):
        pan = db.get(PanLink, mat.pan_link_id)
        if pan is not None:
            # `status=done` 只说"当年转存过",实测 430 条 done 里 0 条能打开；
            # 判活口径统一走 own_usable（含 TTL），别在这里另写一套。
            if own_usable(pan, st)[0]:
                # ★ 自有链也把提取码嵌进 URL(2026-11-30):百度裸链读者点开
                #   先要输码,而正文里不许再写"提取码:8888"。
                return _with_code((pan.our_url or "").strip(), pan.pwd), "own"
    if not st.pan_borrow_enabled:
        return "", "none"
    url, _why = local_borrow(db, mat, st)
    if url:
        if getattr(mat, "pan_link_id", None):
            pan = db.get(PanLink, mat.pan_link_id)
            if pan is not None and pan.borrow_material_id is None:
                claim(db, pan, mat)
        return url, "local"
    return "", "none"


#: 正文里的**资源承诺**话术 —— 写了这些就等于告诉读者"有东西给你"。
#: 窄匹配:只认明确的获取指向,不认"资料/整理/分享"这类内容词
#: (考研干货帖里"整理历年真题"是内容,不是承诺)。
_PROMISE_RE = re.compile(
    r"需要的\s*(?:自己\s*)?(?:拿走|自取|领取|自领|下(?:载|面))"
    r"|(?:整理好|汇总好|打包好|备好|已整理)[^。！？\n]{0,8}(?:自取|拿走|领取|自领)"
    r"|(?:自取|拿走)吧"
    r"|(?:链接|资源|资料)\s*(?:在|见)\s*(?:楼下|评论|主页|简介)")


def promised_link_missing(db: Session, mat: Material,
                          st: Settings | None = None) -> tuple[bool, str]:
    """正文承诺"有资源可拿"、`link_of` 却拿不到链 → 悬空 CTA,不许发。

    ★ 为什么必须拦(2026-12-01):`ensure_link_ready` 对 `pan_link_id=None`
      直接放行,"计划层"也把纯文案当合法素材 —— 结果 #68/#93/#94 这种
      正文写着"整理好了,需要的自取"、实际**一条链都没绑**的稿子会发出去。
      读者点进来找不到东西,比不发更伤号(评论区"链呢?"就是明证)。
      ★ 纯信息帖(正文无承诺话术)不受影响——它们本来就不需要链。
      ★ 判据与 `link_of` 同源:借链能拿到就不算悬空,只有真拿不到才拦。
      """
    body = (mat.body or "").strip()
    if not _PROMISE_RE.search(body):
        return False, ""
    url, _src = link_of(db, mat, st)
    if url:
        return False, ""
    return True, ("正文承诺了资源(自取/拿走)但无可用链接 —— "
                  "发出去读者找不到东西,先补链或改成纯信息帖")


def candidates(db: Session, *, domain: str = "", limit: int = 20,
               st: Settings | None = None) -> list[dict]:
    """可借原链清单(给工具/面板用)。**只读**,不占链。"""
    st = st or get_settings()
    cut = datetime.now() - timedelta(hours=max(1, int(st.pan_borrow_ttl_h)))
    rows = db.scalars(
        select(PanLink)
        .where(PanLink.src_alive == 1, PanLink.origin_url != "",
               PanLink.src_checked_at.is_not(None), PanLink.src_checked_at >= cut)
        .order_by(PanLink.src_checked_at.desc())).all()
    deny = _deny_words(st)
    out: list[dict] = []
    for pan in rows:
        title = pan.src_title or ""
        if any(w in title.lower() for w in deny if w):
            continue
        if domain and not _domain_ok(title, domain):
            continue
        out.append({"id": pan.id, "kind": pan.kind, "title": title,
                    "url": pan.origin_url, "pwd": pan.src_pwd or "",
                    "borrowed_by": pan.borrow_material_id})
        if len(out) >= limit:
            break
    return out
