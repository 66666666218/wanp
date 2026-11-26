"""系统路由: 健康检查 / 概览统计 / 配置自检"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Query

from config.settings import settings
from core import accounts, db
from core.log import cost_estimate
from core.version import VERSION
from sources import redian_source

router = APIRouter(tags=["system"])


@router.get("/health")
def health() -> dict:
    dist = _dist_dir()
    return {
        "ok": True,
        "version": VERSION,
        "frontend_built": bool(dist and (dist / "index.html").exists()),
        "auth_required": bool(settings.api_token),
    }


def _dist_dir() -> Path | None:
    # system.py 在 server/routers/ 下, 要上溯三层才是项目根
    p = Path(__file__).resolve().parent.parent.parent / "web" / "dist"
    return p if p.exists() else None


@router.get("/stats")
def stats(account_id: int | None = Query(None, ge=0,
                                         description="只看这个号的产出; 空 = 全局")) -> dict:
    """首页概览。全部走 SQL 聚合, 不做全表扫候选(否则每次刷新都慢)。"""
    st = db.stats()
    src = redian_source.counts(days=90)
    # 候选数 = 已换链 - 已经处理过的。多账号下要按号算,
    # 否则第二个号打开概览会看到"全部发完了", 实际它一篇都还没发。
    acct = account_id if settings.per_account_progress else None
    done = db.processed_ids(acct)
    adv = db.advanced_today(acct)
    own = db.account_stats(account_id) if account_id is not None else None
    return {
        "candidates": max(0, src["swapped"] - len(done)),
        "swapped": src["swapped"],
        "pending": src["pending"],
        "total_articles": src["total"],
        "rewritten": own["rewritten"] if own else st.get("rewritten", 0),
        "drafted": own["drafted"] if own else st.get("drafted", 0),
        "failed": st.get("failed", 0),
        "picked": st.get("picked", 0),
        "tokens": st.get("tokens", 0),
        "cost": cost_estimate(st.get("tokens", 0)),
        "quota_used": adv,
        "quota_cap": settings.quota_for(acct),
        "drafted_today": db.drafted_today(acct),
        "scope": "account" if acct is not None else "global",
        "account_id": account_id,
    }


@router.get("/quota")
def quota(account_id: int | None = Query(None, ge=0)) -> dict:
    """外部请求与额度 —— 用今天的真实数字回答"采集会不会吃掉额度"。

    这里全部读本地计量文件与配置, **不联网、不调接口**。
    account_id: 素材缓存/草稿箱占用都是账号级的, 给值才显示这个号的真实数字。
    """
    from core import metrics
    from publishers import wechat_draft

    acct = accounts.resolve(account_id)
    snap = metrics.snapshot(days=7)
    return {
        **snap,
        "wx": {
            "draft_limit": wechat_draft.DRAFT_LIMIT,
            "material_limit": 5000,
            "material_cached": wechat_draft.material_cache_size(acct.id if acct else None),
            "token_cached": wechat_draft.token_cached(acct.id if acct else None),
            "configured": bool(acct and acct.configured),
            "account_id": acct.id if acct else None,
            "account_name": acct.name if acct else "（无账号）",
        },
        "facts": [
            "采集 = 一次匿名 GET 文章页, 和你用浏览器打开同一篇文章是等效的, 不消耗公众号接口额度",
            "本项目不调用微信读书, 也没有任何读书账号在跑 —— 读书额度消耗为 0",
            "公众号接口(api.weixin.qq.com)只在「投草稿」时才会被调用, 采集与洗稿阶段一次都不碰",
            "草稿箱上限 100 条, 满了 draft/add 会被拒; 投递前会自动预检",
            "洗稿只花 DeepSeek 的 token, 按量计费, 与微信侧完全无关",
        ],
    }


@router.get("/wx/outbound-ip")
def wx_outbound_ip() -> dict:
    """本机出口 IP —— 只给"配 IP 白名单"用的辅助信息。

    ★ 这是本文件里唯一会联网的接口, 所以单独拆出来: 设置页是用户点一下才查,
      不放进 /config(那个必须离线可用, 否则断网时整个设置页打不开)。
    多账号**不需要多 IP**: 同一个出口 IP 可以同时加进任意多个号的白名单。
    """
    from publishers import wechat_draft

    info = wechat_draft.outbound_ips()
    return {
        **info,
        "multi_account_note": (
            "多账号不需要多 IP。IP 白名单是「授权谁能用我的 appsecret」, "
            "不是「这个号只能从某个地点登录」—— 多个公众号填同一个 IP 是官方支持的常规做法, "
            "企业矩阵号/代运营都是这么跑的。"
        ),
    }


@router.get("/config")
def config(account_id: int | None = Query(None, ge=0,
                                          description="素材缓存/配额按这个号显示; 空 = 默认号")) -> dict:
    """配置快照 —— **只读本地, 不联网**。凭证只回"是否配置", 绝不回显明文。"""
    from publishers import wechat_draft

    acct = accounts.resolve(account_id)
    acct_id = acct.id if acct else None
    # 配额口径与决策页保持一致：按号算就给这个号，否则给全局
    quota_acct = acct_id if (settings.per_account_progress and acct_id is not None) else None

    return {
        "llm": {
            "provider": settings.llm_provider,
            "model": settings.llm_model,
            "api_key_set": bool(settings.llm_api_key),
            "temperature": settings.llm_temperature,
            "base_url": settings.llm_base_url,
        },
        "wx": {
            "appid_set": bool(settings.wx_appid),
            "appid_tail": (settings.wx_appid[-4:] if settings.wx_appid else ""),
            "secret_set": bool(settings.wx_appsecret),
            "author": settings.wx_author or "(未设置)",
            "freepublish": settings.wx_allow_freepublish,
            "publish_allow_mass": settings.publish_allow_mass,
            "publish_auto_merge": settings.publish_auto_merge,
            "publish_merge_at": settings.publish_merge_at,
            "publish_send_at": settings.publish_send_at,
            "publish_merge_max": settings.publish_merge_max,
            "material_cache": wechat_draft.material_cache_size(acct_id),
            "token_cached": wechat_draft.token_cached(acct_id),
            "draft_limit": wechat_draft.DRAFT_LIMIT,
            "account_count": len(accounts.list_accounts()),
            "account_id": acct_id,
            "account_name": acct.name if acct else "（无账号）",
        },
        "multi_account": {
            "per_account_progress": settings.per_account_progress,
            "cross_account_cooldown": settings.cross_account_cooldown,
            "cross_account_dedup": settings.cross_account_dedup,
            "default_account_id": settings.default_account_id,
        },
        "nurture": {
            "enabled": settings.nurture_enabled,
            "interval_days": settings.nurture_interval_days,
            "words": settings.nurture_words,
        },
        "agent": {
            "daily_quota": settings.quota_for(quota_acct),
            "daily_quota_overrides": settings.daily_quota_overrides,
            "used_today": db.advanced_today(quota_acct),
            "cooldown_days": settings.cooldown_days,
            "demand_days": settings.demand_days,
            "pass_line": settings.decide_pass,
            "hold_line": settings.decide_hold,
            "pool": settings.decide_pool,
            "max_accounts_per_res": settings.decide_max_accounts_per_res,
        },
        "paths": {
            "redian_db": str(settings.redian_db),
            "redian_db_exists": Path(settings.redian_db).exists(),
            "outputs": str(settings.output_dir),
            "db": str(settings.db_path),
        },
        "server": {
            "host": settings.api_host,
            "port": settings.api_port,
            "auth_required": bool(settings.api_token),
        },
        "usage": {
            "tokens": db.stats().get("tokens", 0),
            "cost": cost_estimate(db.stats().get("tokens", 0)),
        },
        "scope": "account" if quota_acct is not None else "global",
    }


@router.post("/check")
def check() -> dict:
    """联网自检 —— 只有主动点"检测连通性"才会走到这里。

    注意: 配了公众号凭证时会真的去取一次 access_token(结果会被缓存),
    这不是免费的, 所以不放在 /config 里自动执行。
    """
    out: dict = {}

    p = Path(settings.redian_db)
    ok = p.exists()
    msg = "存在" if ok else "不存在"
    if ok:
        try:
            c = redian_source.counts(days=30)
            msg = f"可读, 近 30 天 {c['total']} 篇"
        except Exception as e:  # noqa: BLE001
            ok, msg = False, f"打不开: {e}"
    out["redian"] = {"ok": ok, "message": msg, "path": str(p)}

    out["llm"] = {
        "ok": bool(settings.llm_api_key),
        "message": ("已配置 " + settings.llm_model) if settings.llm_api_key else "未配置 API Key",
    }

    if settings.wx_appid and settings.wx_appsecret:
        try:
            from publishers import wechat_draft

            tk = wechat_draft.get_token()
            out["wx"] = {"ok": True,
                         "message": f"access_token 获取成功 ({tk[:10]}…), 可投草稿箱"}
            # 顺手报一下草稿箱占用 —— 这是最容易撞墙的硬上限
            try:
                n = wechat_draft.draft_box_size(tk, force=True)
                out["wx"]["draft_used"] = n
                out["wx"]["draft_limit"] = wechat_draft.DRAFT_LIMIT
                # 能读到草稿箱条数, 说明 draft 接口权限已经开通(未认证号会在这里失败)
                out["wx"]["message"] += (f" · 草稿箱 {n}/{wechat_draft.DRAFT_LIMIT}"
                                         f"(读到条数 = draft 权限已开通)")
            except Exception as e:  # noqa: BLE001
                out["wx"]["draft_error"] = str(e)
        except Exception as e:  # noqa: BLE001
            out["wx"] = {"ok": False,
                         "message": f"{e} —— 检查 IP 白名单是否加了本机出口 IP"}
    else:
        out["wx"] = {"ok": False, "message": "未配置 AppID/AppSecret, 只能出稿不能投放"}

    try:
        from sources import demand

        out["demand"] = demand.sources_report(settings.demand_days)
    except Exception as e:  # noqa: BLE001
        out["demand"] = []
        out["demand_error"] = str(e)

    return out


@router.get("/source/health")
def source_health(days: int = Query(7, ge=1, le=90)) -> dict:
    """数据源体检：redian 接上了没有、数据新不新、能吃多少。**只读 SQLite，不联网。**"""
    from sources import extra, redian_source

    h = redian_source.health(days)
    # 第二数据源(其它项目): 没接就是空表, 不影响主流程
    try:
        h["extra"] = extra.health()
    except Exception as e:  # noqa: BLE001
        h["extra"] = [{"key": "extra", "label": "外部数据源", "ok": False,
                       "rows": 0, "error": str(e)[:200]}]
    return h
