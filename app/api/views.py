# -*- coding: utf-8 -*-
"""只读查询路由:任务 / 帖子 / 物料 / 决策 / 告警 / 作业心跳。

★ 为什么单独一个文件:这些接口**一个字节都不写库**。 pipeline.py 里
  全是"点一下触发动作"的写入口,混在一起迟早有人给列表接口加个
  `?action=retry` 之类的副作用 —— 读接口变写接口,是看板最脏的坑。

★ 安全边界:这里返回的字段**绝不包含 cookie / 密码 / 代理口令**。
  列表是给看板和人看的,凭据只走 accounts.py 的脱敏视图。
"""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.database import session

router = APIRouter(prefix="/api", tags=["views"])

#: 列表上限。不设 cap 的话 `?limit=999999` 能把浏览器和 SQLite 一起拖死
_MAX = 200


def _cap(limit: int) -> int:
    return max(1, min(int(limit or 50), _MAX))


@router.get("/tasks")
def tasks(status: str = "", limit: int = 50,
          db: Session = Depends(session)) -> dict:
    """发帖任务列表(新的在前)。`status` 可过滤 pending/running/done/failed/cancelled。"""
    from app.db.models import PublishTask

    q = select(PublishTask)
    if status:
        q = q.where(PublishTask.status == status)
    rows = db.scalars(q.order_by(PublishTask.id.desc()).limit(_cap(limit))).all()
    return {"total": len(rows), "items": [{
        "id": t.id, "material_id": t.material_id, "account_id": t.account_id,
        "target_id": t.target_id, "status": t.status,
        "scheduled_at": t.scheduled_at.isoformat(timespec="seconds"),
        "fail_reason": t.fail_reason, "retry_count": t.retry_count,
    } for t in rows]}


@router.get("/posts")
def posts(alive: bool | None = None, limit: int = 50,
          db: Session = Depends(session)) -> dict:
    """已发帖子列表。`alive=false` 就是死亡名单(巡检判死的那批)。

    ★ 2026-11-27：每帖带**最新一条** `PostMetric`（views/replies/likes/采样
    时间），让用户能在看板上看到发帖效果。用 window 一次查出，不为每条帖
    打一个查询（N+1）—— 指标是巡检副产物，表里每帖有几十条快照，只取最新。
    `views=0` 对微博/知乎是"平台不公开"的历史值，前端按平台区分展示。
    """
    from sqlalchemy import func

    from app.db.models import PostMetric, PublishedPost

    q = select(PublishedPost)
    if alive is not None:
        q = q.where(PublishedPost.alive.is_(bool(alive)))
    rows = db.scalars(q.order_by(PublishedPost.id.desc()).limit(_cap(limit))).all()
    # 每帖最新一条快照：ROW_NUMBER 按 post_id 分区、ts 倒序，只取 rn=1。
    latest: dict[int, dict] = {}
    if rows:
        ids = [p.id for p in rows]
        rn = (select(PostMetric.post_id, PostMetric.views, PostMetric.replies,
                     PostMetric.likes, PostMetric.ts,
                     func.row_number().over(
                         partition_by=PostMetric.post_id,
                         order_by=PostMetric.ts.desc()).label("rn"))
              .where(PostMetric.post_id.in_(ids)).subquery())
        for m in db.execute(select(rn).where(rn.c.rn == 1)).all():
            latest[m.post_id] = {
                "views": int(m.views or 0), "replies": int(m.replies or 0),
                "likes": int(m.likes or 0),
                "ts": m.ts.isoformat(timespec="seconds") if m.ts else None,
            }
    return {"total": len(rows), "items": [{
        "id": p.id, "account_id": p.account_id, "platform": p.platform,
        # 内容形态:知乎回答/文章同池占 24h 名额,这里只是让看板看得见。
        "kind": p.kind,
        "target_id": p.target_id, "url": p.url, "tid": p.tid,
        "alive": p.alive, "death_reason": p.death_reason,
        "metric": latest.get(p.id),
        # ★ 探测未知(probe_failed/unhuman)单独一个字段(2026-11-20):
        #   以前写进 death_reason,活着但探不到的帖子看起来也像死了。
        "probe_state": p.probe_state,
        "bump_count": p.bump_count,
        "published_at": p.published_at.isoformat(timespec="seconds"),
        "checked_at": p.checked_at.isoformat(timespec="seconds") if p.checked_at else None,
        # ★ 回流标记:非空 = 老虎机已经吃过这条了。看板上要能看出
        #   "帖子活着但没回流"和"已回流"的区别,否则数据回流像没生效
        "feedback_at": p.feedback_at.isoformat(timespec="seconds") if p.feedback_at else None,
    } for p in rows]}


@router.get("/materials")
def materials(state: str = "", limit: int = 50,
              db: Session = Depends(session)) -> dict:
    """物料池。★ body 只回长度不回全文 —— 列表是给人扫的,
    正文动辄几千字,全量返回把看板卡死;要看全文走编辑/详情场景。"""
    from app.db.models import Material
    from app.services.body_quality import score as quality_score

    q = select(Material)
    if state:
        q = q.where(Material.state == state)
    rows = db.scalars(q.order_by(Material.id.desc()).limit(_cap(limit))).all()
    return {"total": len(rows), "items": [{
        "id": m.id, "title": m.title[:80], "domain": m.domain,
        "persona": m.persona, "state": m.state, "used_count": m.used_count,
        "body_len": len(m.body or ""),
        # ★ 文案质量分(2026-11-27):只回分和扣分项,不回全文
        "quality": quality_score(m.body or "", title=m.title or ""),
        # ★ LLM-as-judge:None = 还没评过,前端显示"未评"而不是 0
        "llm_score": m.llm_score,
        "llm_reasons": json.loads(m.llm_reasons or "[]"),
        "pan_link_id": m.pan_link_id,
        "created_at": m.created_at.isoformat(timespec="seconds"),
    } for m in rows]}


@router.get("/materials/risk-audit")
def materials_risk_audit(limit: int = 0, db: Session = Depends(session)) -> dict:
    """全库违规体检(2026-11-23)。按 `block/rewrite/watch` 三级分组。

    `limit=0` 表示扫全库 —— 物料池现在只有几十条,扫全量是毫秒级;
    将来上量了再分页,而不是现在就加一个没人会用的 cursor。
    """
    from app.services import risk_rules

    return risk_rules.audit_materials(db, limit=limit or None)


@router.post("/materials/risk-clean")
def materials_risk_clean(dry_run: bool = True,
                         db: Session = Depends(session)) -> dict:
    """剥掉未发物料里的**盗版自认声明**(2026-11-23)。

    ## 为什么只清 `pending`
    已发出去的帖子里那句话已经在平台上了,改本地库改不掉线上内容;
    而 `used/dead` 的正文是**历史证据** —— 拿它复盘"为什么这篇被删"时,
    把声明剥掉等于销毁现场。

    ## 为什么默认 `dry_run`
    `strip_selfreport` 是确定性变换(同输入同输出、幂等),但它会**删字**。
    删字这类操作先给一份"会删什么"的清单,再让人点确认 —— 这是剥链那次
    留下的规矩(2026-11-20:按词删留下残句,全量返工)。
    """
    from sqlalchemy import select

    from app.db.models import Material
    from app.services import risk_rules

    rows = db.scalars(select(Material).where(Material.state == "pending")).all()
    changed: list[dict] = []
    for m in rows:
        new, dropped = risk_rules.strip_selfreport(m.body or "")
        if not dropped:
            continue
        changed.append({
            "id": m.id, "title": (m.title or "")[:40],
            "dropped": [d[:60] for d in dropped],
            "len_before": len(m.body or ""), "len_after": len(new),
        })
        if not dry_run:
            m.body = new
    if not dry_run and changed:
        db.commit()
    return {"dry_run": dry_run, "scanned": len(rows),
            "changed": len(changed), "items": changed}


# ★ 动态路由必须排在静态路由之后:放前面的话 `/materials/risk-audit`
#   会被 `{material_id}` 抢先匹配,int 转换失败直接 422(实测坑)。
@router.get("/materials/{material_id}")
def material_detail(material_id: int, db: Session = Depends(session)) -> dict:
    """单条物料全文 —— 只给编辑弹窗用。

    ★ 列表接口刻意只回 `body_len`,几千字正文会把表格撑爆;编辑场景
      必须看到全文,所以单开一个按 id 取的接口,不走列表。
    """
    from app.db.models import Material

    m = db.get(Material, material_id)
    if m is None:
        return {}
    return {"id": m.id, "title": m.title, "body": m.body,
            "domain": m.domain, "platform_hint": m.platform_hint,
            "persona": m.persona, "state": m.state}


@router.get("/decisions")
def decisions(limit: int = 50, db: Session = Depends(session)) -> dict:
    """Agent 决策记录(含 LLM 归因建议)。

    ★ `suggestion` 原样解析回来:LLM 建议**只入库不执行**,
    人在这里看到的是"一个看法",采纳要走 adopt 双门槛。
    """
    from app.db.models import Decision

    rows = db.scalars(select(Decision).order_by(
        Decision.id.desc()).limit(_cap(limit))).all()
    items = []
    for d in rows:
        sug = None
        if d.suggestion:
            try:
                sug = json.loads(d.suggestion)
            except ValueError:
                sug = {"raw": d.suggestion[:300]}
        items.append({
            "id": d.id, "ts": d.ts.isoformat(timespec="seconds"),
            "material_id": d.material_id, "account_id": d.account_id,
            "target_id": d.target_id, "slot": d.slot, "score": d.score,
            "theta": d.theta, "heuristic": d.heuristic,
            "suggestion": sug,
        })
    return {"total": len(items), "items": items}


@router.get("/suggestions/adopt")
def suggestion_adopt(direction: str, confidence: float = 0.0,
                     db: Session = Depends(session)) -> dict:
    """★ 评估一条 LLM 建议"可不可采纳" —— **只回答,不动手**。

    双门槛:同方向在历史建议里出现过 ≥ `suggestion_adopt_times` 次,
    且置信度 ≥ `suggestion_adopt_confidence`。单次 LLM 输出只是
    "一个看法",拿它直接改规则等于把系统交给一次幻觉。
    """
    from app.services.strategist import Strategist

    ok, why = Strategist(db).adopt_suggestion(direction, confidence)
    return {"direction": direction, "confidence": confidence,
            "adoptable": ok, "reason": why,
            "note": "可采纳 ≠ 已执行;真要动规则仍然在人手里,且受 FROZEN_RISK_FIELDS 约束"}


@router.get("/alerts")
def alerts(active_only: bool = True, hours: int = 24, limit: int = 50,
           db: Session = Depends(session)) -> dict:
    """告警列表。默认只看**未恢复**的 —— 看板第一屏应该只有"现在还有事"。

    `active_only=false` 看最近 `hours` 小时(含已恢复的,能看到恢复了什么)。
    """
    from app.services.alerting import active_alerts, recent_alerts

    rows = (active_alerts(db) if active_only
            else recent_alerts(db, hours=hours, limit=_cap(limit)))
    return {"total": len(rows), "active_only": active_only, "items": [{
        "id": a.id, "kind": a.kind, "key": a.key, "message": a.message,
        "level": a.level, "count": a.count, "active": a.active,
        "created_at": a.created_at.isoformat(timespec="seconds"),
        "last_at": a.last_at.isoformat(timespec="seconds"),
        "resolved_at": a.resolved_at.isoformat(timespec="seconds") if a.resolved_at else None,
    } for a in rows[:_cap(limit)]]}


@router.get("/jobs")
def jobs(db: Session = Depends(session)) -> dict:
    """作业心跳总览。★ 与调度器巡检共用 `stalled_jobs` 判据 ——
    看板说"正常"和巡检报警必须永远一致,否则两处判据漂移,
    运营先不信看板,然后连报警一起不信。
    """
    from app.db.models import JobHeartbeat
    from app.services.job_status import _JOB_INTERVALS, stalled_jobs

    beats = {b.job_id: b for b in db.scalars(select(JobHeartbeat)).all()}
    stalled = {j: (gap, interval) for j, gap, interval in stalled_jobs(db)}
    out = []
    for job_id, interval in _JOB_INTERVALS.items():
        b = beats.get(job_id)
        out.append({
            "job": job_id, "expect_min": interval,
            "last_run_at": b.last_run_at.isoformat(timespec="seconds") if b else None,
            "stalled": job_id in stalled,
            "gap_min": round(stalled[job_id][0], 1) if job_id in stalled else None,
        })
    return {"total": len(out), "stalled_count": len(stalled), "items": out}


# ══════════════════════════════════════════════════════════════════════
# 养号 / 发帖风险提醒(2026-12-01)
# ══════════════════════════════════════════════════════════════════════
#: 给客户看的"红线清单" —— 这些不是故障,是**规矩**;写了是为了让人别
#: 拿异常号试通道、别提频、别手抠规避。数值一律从 settings 读,不在
#: 这里写死,否则改了风控值这里就撒谎(多把尺子同源)。
_WARM_RULES = (
    ("一号一出口", "N 个号要 N 条独立 IP,共用一条会连坐;换出口重新进入 48h 预热,预热期内只养号不发帖。"),
    ("养号全是读请求", "unhuman/unknown 受限窗口内整轮跳过,不罚号、不告警、也不推进排期 —— 越探越黑。"),
    ("读侧受限≠写侧不能发", "知乎/贴吧读侧被压只挡存活确认与采集,写侧照常发;别看到受限就停发帖。"),
)


@router.get("/risk-notice")
def risk_notice(db: Session = Depends(session)) -> dict:
    """养号与发帖风险提醒:静态红线 + 当前动态风险,一屏给客户讲清"为什么限"。

    ★ 判据全部复用现成函数,不另立尺度:
      - 动态风险取自 `active_alerts()` —— 与「告警」面板同源;
      - 素材水位取自 `supply.status()` —— 与「供给水位」面板同源;
      - 红线数值取自 settings —— 与 `/api/settings/risk` 同源。
    只做汇总与翻译,一个字节都不写库。
    """
    from app.services.alerting import active_alerts
    from app.services import supply as supply_svc
    from config.settings import get_settings

    from app.services.publisher import _PLATFORM_DAILY_CAP

    st = get_settings()
    # ★ 分平台硬顶复用 publisher 的同一份常量,不在这里另写 1/5 ——
    #   日限口径全系统只允许有一处定义(多把尺子同源)。
    cap_bits = (
        f"贴吧 {_PLATFORM_DAILY_CAP.get('tieba', 1)} / "
        f"知乎 {_PLATFORM_DAILY_CAP.get('zhihu', 1)} / 微博 {st.daily_post_limit}"
    )
    interval_min = round(st.post_interval_min / 60)

    redlines = {
        "warm": [{"title": t, "detail": d} for t, d in _WARM_RULES],
        "post": [
            {"title": "单号日限是保链路下限",
             "detail": f"{cap_bits} 条/天;同号提频只会撞人机验证或 unhuman,"
                       f"要提量靠加号,不靠把一个号发更多。两次发帖至少隔 {interval_min} 分钟。"},
            {"title": "发前彩排 + 悬空 CTA 闸",
             "detail": "链失效、或正文写「需要的自取」却没有可用链接的素材,"
                       "系统自动跳过不硬发 —— 没链接就先养号,不烧号。"},
            {"title": "风控参数冻结（不可改）",
             "detail": "频率、间隔、相似度和日限是安全线,已冻结:任何档位都不允许 "
                       "Agent 或客户自行改;看板只读。"},
        ],
    }

    # ── 动态风险:按类型分组,只列"现在还有事"的 ──
    alerts = active_alerts(db)
    live: list[dict] = []
    _KIND_CN = {
        "account_unhuman": "账号受限", "preflight_fail": "发帖拦截",
        "supply_low": "素材见底", "pan_health": "网盘供给",
        "open_auth": "授权失效", "login_lost": "登录态失效",
    }
    _RANK_LEVEL = {"critical": 3, "warning": 2, "info": 1}
    groups: dict[str, list] = {}
    for a in alerts:
        groups.setdefault(a.kind, []).append(a)
    for kind, rows in groups.items():
        worst = max(rows, key=lambda r: _RANK_LEVEL.get(r.level, 0))
        live.append({
            "kind": kind, "label": _KIND_CN.get(kind, kind),
            "level": worst.level, "count": len(rows),
            "message": worst.message,
        })
    # 素材水位:overall 不是 ok/idle 就带一句总量提示(与供给面板同源)
    sup = supply_svc.status(db)
    supply_note = ""
    if sup.get("overall") in ("tight", "starved"):
        supply_note = f"供给水位「{sup.get('overall_cn')}」: {sup.get('note', '')}"

    sev = "critical" if any(i["level"] == "critical" for i in live) else (
        "warning" if live else "ok")
    return {
        "level": sev, "active_count": len(alerts),
        "redlines": redlines, "live": live,
        "supply_note": supply_note,
    }
