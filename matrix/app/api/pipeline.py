# -*- coding: utf-8 -*-
"""流水线路由:采集 / 转存 / 仿写 / 发帖 / 巡检 / 决策。

★ 这些接口是**手动触发**入口。正常运行时由调度器驱动,
  这里存在的意义是让人能在控制台上"点一下试试",而不是只看日志。
"""
from __future__ import annotations

import json
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.database import session

router = APIRouter(prefix="/api/pipeline", tags=["pipeline"])


class HarvestIn(BaseModel):
    platform: str = "tieba"
    keywords: list[str] | None = None
    cookie: str = ""
    limit: int = 20
    # ★ 带登录态采集(知乎/微博)用:指定用哪个号的凭据+指纹+出口。
    #   贴吧匿名可采,不传 = None。服务端解密凭据,明文不过前端。
    account_id: int | None = None


class RewriteIn(BaseModel):
    source_post_id: int | None = None
    pan_link_id: int | None = None
    domain: str = ""
    persona: str = "正常路人"
    platform: str = "tieba"
    n_variants: int = 1


class ImportItem(BaseModel):
    """一条自有素材。字段与 `materials` 表一一对应，`platform` 空 = 通用。"""
    title: str = ""
    body: str = ""
    domain: str = ""
    platform: str = ""
    persona: str = "正常路人"


class ImportIn(BaseModel):
    items: list[ImportItem] = []
    #: 只体检不入库（先看哪条会被拒、为什么）
    dry_run: bool = False


@router.post("/harvest")
def harvest(payload: HarvestIn, db: Session = Depends(session)) -> dict:
    """采集一轮。★ 硬失败会抛 500 —— 不能返回 0 条冒充"没人发资源"。"""
    from app.services.harvester import harvest as _run
    from config.settings import get_settings

    st = get_settings()
    # ★ 手动采集也走"赛道词"口径(2026-11-24):以前这里只用一份固定
    #   default_keywords,用户在赛道矩阵里自建的赛道/采集词完全不生效 ——
    #   页面上设了「考公」、点采集却采回考研/设计/影视,看着像设置没保存。
    #   与定时采集共用 collect_keywords 这一个来源;rotate=False 拿全量,
    #   免得轮转把刚设的赛道词切掉(人工低频触发,没有请求量风险)。
    #   用户显式给了 keywords 则尊重显式输入(调试/临时采集用)。
    from app.services.tracks import collect_keywords

    if payload.keywords:
        kws = payload.keywords
        kw_source = "指定关键词"
    else:
        kws = collect_keywords(db, st, rotate=False)
        kw_source = "账号赛道"
    acct = None
    if payload.account_id:
        from fastapi import HTTPException

        from app.db.models import Account

        acct = db.get(Account, payload.account_id)
        if acct is None:
            raise HTTPException(404, f"账号 #{payload.account_id} 不存在")
        if acct.platform != payload.platform:
            raise HTTPException(
                400, f"账号 #{payload.account_id} 是 {acct.platform} 号,"
                     f"不能用来采 {payload.platform}")
        # ★ 带 account_id 就**服务端自己取凭据**（2026-11-20）：注释写着"明文不过
        #   前端"，但代码只把 account_id 传下去、cookie 仍是前端那个空串，于是
        #   知乎/微博必抛 `没有登录态` → 500。控制台点一次采集就是一次 500，
        #   看着像"采集坏了"。凭据口径与 scheduler 一致：知乎 cookie、微博 sub。
        if not payload.cookie:
            from app.infra.credentials import credential_of

            kind = "sub" if acct.platform == "weibo" else "cookie"
            payload.cookie = credential_of(acct, kind) or ""
    stat = _run(db, payload.platform, kws, payload.cookie, payload.limit,
                account=acct)
    # ★ 回显本次实际用的采集词 + 来源(2026-11-24):让人在页面上直接
    #   看出"这轮是按账号赛道采的、用了哪些词",不再靠猜设置生没生效。
    stat = {**stat, "keywords": kws, "keyword_source": kw_source}
    return stat


@router.post("/pan/index")
def pan_index(kind: str = "all", rebuild: bool = True,
              max_items: int = 0, depth: int = 0,
              db: Session = Depends(session)) -> dict:
    """★ 把网盘目录树索引进资源库(三盘互通的底座)。

    `kind` = `baidu` / `quark` / `all`。判重全靠这份索引 ——
    不先建索引,转存时只能看到"我没有"(因为库里一条文件都没有),
    于是每条链都会老老实实转一遍。
    `max_items` / `depth` 传 0 = 用配置默认值;想一次扫全库就显式给大值
    (实测百度 3000 条约 30 秒,20000 条约 3 分钟 —— 容易撞上限,一次扫全)。
    """
    from app.services.pan_library import SYNC_KINDS, sync_pan
    from config.settings import get_settings

    st = get_settings()
    kinds = list(SYNC_KINDS) if kind == "all" else [kind]
    _mi = int(max_items or st.pan_index_max_items)
    _dp = int(depth or st.pan_index_depth)
    out = []
    for k in kinds:
        out.append(sync_pan(db, k, st, max_items=_mi, depth=_dp,
                            rebuild=rebuild))
    return {"ok": all(r.get("ok") for r in out),
            "max_items": _mi, "depth": _dp, "results": out}


@router.get("/pan/library")
def pan_library(db: Session = Depends(session)) -> dict:
    """资源库总览:各盘文件数/体积、跨盘重叠、我们建过的链数。"""
    from app.services.pan_library import overview

    return overview(db)


@router.get("/pan/peek")
def pan_peek(url: str, kind: str = "", db: Session = Depends(session)) -> dict:
    """**只看不转存**:一条分享链里装了什么 + 我有没有。

    这是"先检索再决定要不要转存"的人工入口 —— 也用来核对判重是否合理。
    """
    from app.services.pan_library import already_have, share_manifest
    from config.settings import get_settings
    from vendor.pan_urls import kind_of

    st = get_settings()
    k = kind or kind_of(url)
    man = share_manifest(k, url, st)
    if not man.get("ok"):
        return {"ok": False, "kind": k, "reason": man.get("reason")}
    cov = already_have(db, k, man["entries"])
    return {"ok": True, "kind": k, "key": man["key"],
            "n_files": man.get("n_files"), "total_size": man.get("total_size"),
            "entries": [{"name": e["name"], "size": e["size"],
                         "is_dir": e["is_dir"]}
                        for e in man["entries"][:20]],
            "already_have": cov}


@router.post("/bridge")
def bridge(n: int = 10, kind: str | None = None,
           db: Session = Depends(session)) -> dict:
    """批量转存待处理的盘链。返回统计(**含死链率**)。

    ★ 2026-10-19 起会先判重:返回里的 `reused`(复用我建过的链)和
      `duplicate`(我盘已有文件但没有链)都不会真的去转存。
    ★ 2026-10-20 起另有 `space_short`(单包比剩余空间大)—— 它和
      `quota_hold` 一样**不算失败**,不污染 `dead_rate`。
    """
    from app.services.pan_bridge import bridge_pending

    return bridge_pending(db, n=n, kind=kind)


@router.get("/pan-health")
def pan_health(db: Session = Depends(session)) -> dict:
    """★ 网盘链路自检(2026-10-20)——"看着在跑其实空转"的那一遍。

    与调度里的 `panhealth` 作业**同一份判据**(`pan_health.tick`):
    看板显示正常、自检却在报警 = 两处判据飘了,这是纪律第 8 条。
    只读:不转存、不删,最多落几条告警。
    """
    from app.services.pan_health import tick

    return tick(db)


@router.post("/rewrite")
def rewrite(payload: RewriteIn, db: Session = Depends(session)) -> dict:
    """生成物料。`n_variants>1` 用于同物料多号分发(会生成互不相同的版本)。"""
    from app.db.models import PanLink, SourcePost
    from app.services.rewriter import make_material

    sp = db.get(SourcePost, payload.source_post_id) if payload.source_post_id else None
    pan = db.get(PanLink, payload.pan_link_id) if payload.pan_link_id else None
    mats = make_material(db, source_post=sp, pan_link=pan, domain=payload.domain,
                         persona=payload.persona, platform=payload.platform,
                         n_variants=payload.n_variants)
    return {"created": len(mats), "ids": [m.id for m in mats]}


@router.post("/materials/import")
def import_materials(payload: ImportIn, db: Session = Depends(session)) -> dict:
    """★ 把**自有素材**直接灌进物料池（2026-11-23）。

    ## 为什么不复用 `/rewrite`
    `rewrite` 的入口是 `source_post` / `pan_link` —— 它假设"内容是从别处采来的，
    要 LLM 仿写"。自有内容（自己的业务库、自己的公众号、自己写的稿）走那条
    路会被再改写一遍：既浪费，又可能把本来合规的表述改出导流词。

    ## 入库前过五道闸（都是现成的，逻辑不复制第二份）
    1. `body_quality.lint`  —— `bad` 级直接拒（太短/结构坏），`warn` 级随返回值带回
    2. `rewriter.risky_hit` —— 导流词/极限词，命中即拒（平台侧的红线，别赌）
    3. `content_guard.audit` — 引流手法（"私信发资源"这类），命中即拒
    4. `risk_rules.scan`    —— **违规风险分级**（2026-11-23 新增）：
       `block` 涉考作弊/硬导流 → 拒；`rewrite` 盗版自认/硬承诺 → 拒并给出改法；
       `watch` 网盘句式/标题党 → 只记进 `warned`，不拦（一刀切会清空物料池）
    5. `similarity.too_similar` —— 与**近 24h 物料**及**本批前序条目**比，
       超阈值即拒（同一段文字从两个号发出去是最容易被一锅端的特征）

    ## 刻意**不做**的两件事
    - 不打零宽、不加 CTA：那是**发布时**按平台做的（`obfuscator` /
      `publisher.plain_text`），入库就打会造成"发布时再打一层"，密度翻倍。
    - 不改 `state`：一律 `pending`，进池后由 `plan()` 决定派给谁。
    """
    from datetime import datetime

    from app.db.models import Material
    from app.services import body_quality, content_guard, risk_rules
    from app.services.rewriter import _recent_bodies, risky_hit
    from app.services.similarity import too_similar
    from app.infra.domains import infer_domain
    from vendor._compat import get_logger

    log = get_logger(__name__)
    history = list(_recent_bodies(db, hours=24))
    created: list[int] = []
    rejected: list[dict] = []
    warned: list[dict] = []

    for idx, it in enumerate(payload.items or []):
        body = (it.body or "").strip()
        title = (it.title or "").strip()
        blob = f"{title}\n{body}".strip()
        if not body:
            rejected.append({"index": idx, "reason": "正文为空"})
            continue

        issues = body_quality.lint(blob)
        bad = [i for i in issues if i.get("level") == "bad"]
        if bad:
            rejected.append({"index": idx,
                             "reason": "; ".join(i["detail"] for i in bad)})
            continue
        if issues:
            warned.append({"index": idx,
                           "detail": [i["detail"] for i in issues]})

        why = risky_hit(blob)
        if why:
            rejected.append({"index": idx, "reason": f"命中高危词「{why}」"})
            continue
        ok, guard_why = content_guard.audit(blob)
        if not ok:
            rejected.append({"index": idx, "reason": guard_why})
            continue

        risk = risk_rules.report(blob, platform=(it.platform or "").strip().lower())
        if risk["level"] == risk_rules.BLOCK:
            rejected.append({"index": idx,
                             "reason": f"违规风险(禁发):{risk['summary']}"})
            continue
        if risk["level"] == risk_rules.REWRITE:
            # ★ `rewrite` 级**也拒**,不放进池子。理由是"改"这个动作发生在
            #   入库之后就没有人做了:物料池是队列,不是待办清单。拒掉并
            #   把 `fix` 一并返回,调用方改完再灌一次。
            tips = "; ".join(h["fix"] for h in risk["hits"]
                              if h["level"] == risk_rules.REWRITE and h["fix"])
            rejected.append({"index": idx,
                             "reason": f"需改写后再入库:{risk['summary']}。建议:{tips[:160]}"})
            continue
        if risk["hits"]:
            warned.append({"index": idx,
                           "detail": [h["why"] for h in risk["hits"]]})

        # ★ 盗版影视闸(2026-11-24):**只判标题**,不判正文。
        #   正文里"带中文字幕的网课"是正常话术,拿它判会误杀;
        #   标题才是内容的标签("苍兰诀4K全集"这种一眼就是影视)。
        #   为什么要有这一道:`pan_bridge` 那道闸挡的是"别转存进来",
        #   这一道挡的是"别把它写进稿子" —— 帖子替盗版站导流,版权方
        #   能顺着帖里的盘链追到我们的号(实测 55 条影视分享 → 账号双封)。
        piracy = risk_rules.media_piracy_reason(title or "")
        if piracy:
            rejected.append({"index": idx,
                             "reason": f"{piracy}:影视类内容不进池(盗版影视是封号主因)"})
            continue

        dup = too_similar(blob, history)
        if dup:
            rejected.append({"index": idx,
                             "reason": f"与已有素材过于相似:{dup[:40]}…"})
            continue

        domain = (it.domain or "").strip() or infer_domain(blob)
        platform = (it.platform or "").strip().lower()
        if platform and platform not in ("zhihu", "weibo", "tieba"):
            rejected.append({"index": idx, "reason": f"未知平台 {platform}"})
            continue

        history.append(blob)          # 批内也要互相去重
        if payload.dry_run:
            created.append(-1)
            continue

        m = Material(title=title or body[:24], body=body, domain=domain,
                     persona=(it.persona or "正常路人").strip() or "正常路人",
                     platform_hint=platform, state="pending",
                     created_at=datetime.now())
        db.add(m)
        db.flush()
        created.append(m.id)

    if not payload.dry_run:
        db.commit()
    log.info("外部素材导入:收到 %d 条,入库 %d,拒 %d,有告警 %d",
             len(payload.items or []), len(created), len(rejected), len(warned))
    return {"dry_run": payload.dry_run, "received": len(payload.items or []),
            "created": 0 if payload.dry_run else len(created),
            "ids": [i for i in created if i > 0],
            "rejected": rejected, "warned": warned}


# ---------------------------------------------------------------------------
# ★ 业务库(redu)取材(2026-11-23)
# ---------------------------------------------------------------------------
class ReduGenIn(BaseModel):
    #: 这次生成几条。**上限刻意压到 5** —— 每条一次 LLM 调用(约 5-10s),
    #: 请求会同步等待;而且素材池堆积比缺料更浪费(素材有保鲜期)。
    limit: int = 2
    #: 空 = 按 weibo/zhihu/tieba 轮转
    platform: str = ""
    dry_run: bool = True


@router.get("/redu/status")
def redu_status() -> dict:
    """业务库连通性 + 可素材化规模。**连不上也返回结构**,不抛 500。"""
    from app.services.redu_bridge import stats

    return stats()


@router.get("/redu/preview")
def redu_preview(limit: int = 10) -> dict:
    """看一眼"现在能从业务库取到什么",**不生成、不入库**。

    带 `delivery`(交付型) / `decoy`(整蛊) 标记 —— 这两项决定一条源能不能用,
    面板上能直接看出为什么某条被跳过了。
    """
    from app.services.redu_bridge import candidates

    rows = candidates(limit=max(1, min(limit, 50)))
    return {"count": len(rows),
            "items": [{k: r[k] for k in
                       ("ref", "title", "keep", "delivery", "decoy",
                        "read_num", "pan_types")} for r in rows]}


@router.post("/redu/generate")
def redu_generate(payload: ReduGenIn, db: Session = Depends(session)) -> dict:
    """从业务库取选题 → LLM 按平台重写成帖 → 过四道闸 → 入物料池。

    ## 为什么是"重写"而不是"搬"
    实测 redu 的 9,472 篇公众号文,去掉引流话术后平均只剩 21% 的字 ——
    正文主体就是"入口放下面⬇️⬇️ 复制链接打开夸克"。真正的信息在标题里。
    所以这里取**标题当选题**,由我们自己的 prompt 按贴吧/知乎/微博文体重写。

    ## 三道内容闸(在四道通用闸之前)
    `delivery`(交付型而非资讯型) → `decoy`(非整蛊包) → 长度门槛(交付型
    80 字 / 资讯型 350 字)。跳过原因会按类别返回,不是笼统的"没好料"。
    """
    from app.services.redu_bridge import build_materials

    if payload.limit < 1 or payload.limit > 5:
        raise HTTPException(400, "limit 必须在 1-5 之间")
    plat = (payload.platform or "").strip().lower()
    if plat and plat not in ("zhihu", "weibo", "tieba"):
        raise HTTPException(400, f"未知平台 {plat}")
    return build_materials(db, limit=payload.limit, platform=plat,
                           dry_run=payload.dry_run)


class JudgeIn(BaseModel):
    # ★ 默认只评 5 条:一次 LLM 调用几秒,批量评分是手动动作,
    #   放开 limit 会把接口挂成几分钟,前端和网关都等不起。
    limit: int = 5
    material_id: int | None = None


@router.post("/materials/judge")
def judge_materials(payload: JudgeIn, db: Session = Depends(session)) -> dict:
    """LLM-as-judge 给 pending 物料打分,结果落库(只评没评过的)。

    ★ 这是**手动**入口,评分不参与发布门禁 —— 分数是给人看和给选题
      排序用的,拿修辞偏好当发帖门槛会把素材池饿死。
    """
    from app.db.models import Material
    from app.services.llm_judge import judge

    q = select(Material).where(Material.llm_score.is_(None))
    if payload.material_id:
        q = q.where(Material.id == payload.material_id)
    rows = db.scalars(q.order_by(Material.id.desc())
                      .limit(max(1, min(payload.limit, 20)))).all()
    out: list[dict] = []
    for m in rows:
        result = judge(m.title, m.body)
        if result is None:
            continue                      # LLM 挂了就跳过,不写 0 分
        m.llm_score = result["score"]
        m.llm_reasons = json.dumps(result["reasons"], ensure_ascii=False)
        m.llm_judged_at = datetime.now()
        db.add(m)
        out.append({"id": m.id, "score": result["score"],
                    "level": result["level"], "reasons": result["reasons"]})
    db.commit()
    return {"scored": len(out), "items": out}


class MaterialEditIn(BaseModel):
    title: str
    body: str
    domain: str | None = None
    platform_hint: str | None = None
    persona: str | None = None


@router.post("/materials/{material_id}/edit")
def edit_material(material_id: int, payload: MaterialEditIn,
                  db: Session = Depends(session)) -> dict:
    """逐条改物料正文(2026-11-27)。

    ★ 复用 `/materials/import` 的前四道闸(排版/高危词/引流/违规分级),
      **刻意不做查重**:手动改稿本来就是微调,拿"和原来的自己太像"去拒
      是荒谬的。真要防换皮重发,有发布门禁的主题判据在。
    ★ 正文一改,规则分和 LLM 分全部作废 —— 留着旧分比没分更骗人。
    """
    from app.db.models import Material
    from app.services import body_quality, content_guard, risk_rules
    from app.services.rewriter import risky_hit

    m = db.get(Material, material_id)
    if m is None:
        raise HTTPException(404, f"物料 #{material_id} 不存在")
    title, body = (payload.title or "").strip(), (payload.body or "").strip()
    if not body:
        raise HTTPException(400, "正文不能为空")
    blob = f"{title}\n{body}"

    bad = [i["detail"] for i in body_quality.lint(blob)
           if i.get("level") == "bad"]
    if bad:
        raise HTTPException(400, "正文体检不合格：" + "; ".join(bad))
    why = risky_hit(blob)
    if why:
        raise HTTPException(400, f"命中高危词「{why}」，不能保存")
    ok, guard_why = content_guard.audit(blob)
    if not ok:
        raise HTTPException(400, guard_why)
    risk = risk_rules.report(blob, platform=(m.platform_hint or "").lower())
    if risk["level"] in (risk_rules.BLOCK, risk_rules.REWRITE):
        raise HTTPException(400, f"违规风险：{risk['summary']}")
    piracy = risk_rules.media_piracy_reason(title)
    if piracy:
        raise HTTPException(400, f"{piracy}：影视类内容不进池")

    m.title = title
    m.body = body
    if payload.domain is not None:
        m.domain = payload.domain
    if payload.platform_hint is not None:
        m.platform_hint = payload.platform_hint
    if payload.persona is not None:
        m.persona = payload.persona
    m.llm_score = None
    m.llm_reasons = ""
    m.llm_judged_at = None
    db.add(m)
    db.commit()
    return {"id": m.id, "saved": True,
            "quality": body_quality.score(body, title=title)}


@router.post("/plan")
def plan(n: int = 5, autonomy: str | None = None,
         db: Session = Depends(session)) -> dict:
    """★ 让 Agent 出一份发帖计划(**只出计划,不执行**)。

    `autonomy` 可临时覆盖配置档位(L0/L1/L2/L3),不传则读 `agent_autonomy`。
    """
    from app.services.strategist import AUTONOMY, Strategist, autonomy_level

    st = Strategist(db)
    level = autonomy_level(autonomy or st.st.agent_autonomy)
    plans = st.plan(n=n, autonomy=level)
    return {"autonomy": level, "autonomy_desc": AUTONOMY[level]["desc"],
            "cold_start": st.cold_start(),
            "plans": [{"material_id": p.material_id, "account_id": p.account_id,
                       "target_id": p.target_id, "slot": p.slot,
                       "score": p.score, "theta": p.theta,
                       "heuristic": p.heuristic,
                       "needs_confirm": p.needs_confirm} for p in plans]}


class ConfirmIn(BaseModel):
    """★ 人工确认:`needs_confirm=True` 的计划由人选定账号后才落任务。"""
    plans: list[dict]


@router.post("/confirm")
def confirm(payload: ConfirmIn, db: Session = Depends(session)) -> dict:
    """把待确认的计划落成任务。

    L1 档下 Agent 只负责"选什么料、发到哪、几点发",**用哪个号由人定** ——
    这个接口就是那一票。人也可以改 `account_id` 再提交。
    """
    from app.services.publisher import schedule as _sched
    from app.services.strategist import Plan

    plans = [Plan(material_id=int(p["material_id"]),
                  account_id=int(p["account_id"]),
                  target_id=p.get("target_id"),
                  slot=int(p.get("slot", 0)),
                  score=float(p.get("score", 0)),
                  theta=float(p.get("theta", 0)),
                  heuristic=bool(p.get("heuristic", False)),
                  needs_confirm=False)
             for p in payload.plans if p.get("material_id") and p.get("account_id")]
    if not plans:
        return {"scheduled": 0, "ids": [], "error": "没有可确认的计划"}
    tasks = _sched(db, plans)
    return {"scheduled": len(tasks), "ids": [t.id for t in tasks]}


@router.post("/schedule")
def schedule(n: int = 5, autonomy: str | None = None,
             db: Session = Depends(session)) -> dict:
    """把计划落成任务(按拟人延迟排期,不立即发)。

    ★ 尊重自主度:L1 及以下**不会**自动排任务,只会返回待确认的计划 ——
      否则"账号需人确认"这一档就是假的。
    """
    from app.services.publisher import schedule as _sched
    from app.services.strategist import AUTONOMY, Strategist, autonomy_level

    st = Strategist(db)
    level = autonomy_level(autonomy or st.st.agent_autonomy)
    plans = st.plan(n=n, autonomy=level)
    if not AUTONOMY[level]["auto_account"]:
        return {"autonomy": level, "scheduled": 0,
                "pending_confirm": len(plans),
                "plans": [{"material_id": p.material_id,
                           "account_id": p.account_id,
                           "target_id": p.target_id, "slot": p.slot,
                           "score": p.score, "theta": p.theta,
                           "heuristic": p.heuristic,
                           "needs_confirm": p.needs_confirm} for p in plans],
                "hint": f"自主度 {level}:账号需人确认,请 POST /api/pipeline/confirm"}
    tasks = _sched(db, plans)
    return {"autonomy": level, "scheduled": len(tasks), "ids": [t.id for t in tasks]}


@router.post("/publish/{task_id}")
def publish(task_id: int, db: Session = Depends(session)) -> dict:
    """执行一条发帖任务。**先过门禁**。

    ★ 与调度器共用 `run_task` —— running 置位 / 瞬时失败退避重排 /
    孤儿检查都是同一份实现。以前这里自己写了一份"publish → failed",
    手动点的任务享受不到第三轮修的闭环,账号缺失时还会 500。
    """
    from app.db.models import PublishTask
    from app.services.scheduler import run_task
    from config.settings import get_settings

    t = db.get(PublishTask, task_id)
    if not t:
        return {"ok": False, "error": "任务不存在"}
    status, res = run_task(db, t, get_settings())
    return {"ok": status == "done", "status": status,
            "url": getattr(res, "url", "") if res else "",
            "error": t.fail_reason}


@router.post("/survival")
def survival(limit: int = 50, db: Session = Depends(session)) -> dict:
    """巡检帖子存活 + 归因 + 聚集告警。"""
    from app.services.survival import sweep

    return sweep(db, limit=limit)


@router.post("/warm")
def warm(db: Session = Depends(session)) -> dict:
    """跑一轮养号(全局并发受 `warm_global_concurrent` 限制)。"""
    from app.services.warmer import warm_round

    return warm_round(db)
