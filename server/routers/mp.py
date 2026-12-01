"""mp 登录态 / 身份 / 代理 / 续期 API。

设计原则：
- 只读接口返回脱敏信息（不返回 cookie/token/代理密码）；
- 扫码登录是长任务：POST /mp/login 返回 job_id，前端轮询 + 显示二维码；
- 续期默认**不 switch**（保留写会话），需要手动 switch 时才调 /mp/renew/switch；
- 每个号的身份（UA/屏幕/指纹/代理/组）与 CLI `mplogin` 完全同一套。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse

from config.settings import settings
from core import db, licensing, mp_isolation, proxy_pool
from publishers import mp_renew, mp_session, mp_store
from publishers.mp_session import MPLoginError
from server import mp_jobs
from server import renew_scheduler as scheduler_mod
from server.authz import require_admin
from server.schemas import (
    MpBulkIn,
    MpEnableIn,
    MpImportIn,
    MpLoginIn,
    MpProxyAssignIn,
    MpProxyCheckIn,
    MpProxyImportIn,
    MpProxyIn,
    MpProxyMetaIn,
    MpRefreshProfileIn,
    MpSwitchIn,
    MpTagsIn,
)

router = APIRouter(tags=["mp"])


# ---------------------------------------------------------------- 工具
def _mask_proxy(url: str) -> str:
    if not url:
        return ""
    try:
        from urllib.parse import urlparse
        u = urlparse(url)
        host = u.hostname or ""
        port = f":{u.port}" if u.port else ""
        if u.username:
            return f"{u.scheme}://{u.username[:4]}***@{host}{port}"
        return f"{u.scheme}://{host}{port}" if u.scheme else host
    except Exception:  # noqa: BLE001
        return url[:32] + "…"


def _profile(acct, name: str = "", group: str = "", ua: str = "",
             proxy: str = "") -> tuple[dict, str, str, str, str]:
    """返回 (profile, ua, proxy, group, seed)，与 CLI mplogin 同口径。"""
    group = group or (acct.proxy_group if acct else "")
    seed = ((acct.bizuin if acct else "")
            or (acct.name if acct else "")
            or name or f"tmp-{int(time.time())}")
    prof: dict = {}
    if acct and acct.browser_profile:
        try:
            prof = json.loads(acct.browser_profile)
        except Exception:  # noqa: BLE001
            prof = {}
    if not prof:
        prof = mp_session.browser_profile(seed, group)
    else:
        prof.setdefault("proxy_group", group)

    # 旧代理 failed / 换组 → 从池里重新选
    old_failed = False
    if acct and acct.proxy:
        try:
            pr = next((r for r in db.list_proxies()
                       if str(r["url"]) == acct.proxy), None)
            old_failed = pr is not None and (pr["status"] or "") == "failed"
        except Exception:  # noqa: BLE001
            pass
    if old_failed and not proxy:
        prof["proxy"] = db.pick_proxy(seed, group)

    ua = (ua or (acct.ua if acct else "") or prof.get("ua")
          or settings.mp_ua)
    proxy = (proxy or ("" if old_failed else (acct.proxy if acct else ""))
             or prof.get("proxy") or settings.mp_proxy)
    return prof, ua, proxy, group, seed


def _profile_brief(prof: dict) -> dict:
    vp = prof.get("viewport") or {}
    return {
        "viewport": f"{vp.get('width', '?')}x{vp.get('height', '?')}",
        "device_scale_factor": prof.get("device_scale_factor"),
        "hardware_concurrency": prof.get("hardware_concurrency"),
        "device_memory": prof.get("device_memory"),
        "webgl_vendor": prof.get("webgl_vendor"),
        "webgl_renderer": prof.get("webgl_renderer"),
        "geolocation": prof.get("geolocation"),
        "vendor": prof.get("vendor"),
    }


def _account_view(a) -> dict:
    prof = {}
    try:
        prof = json.loads(a.browser_profile or "{}")
    except Exception:  # noqa: BLE001
        prof = {}
    return {
        "id": int(a.id or 0),
        "name": a.name,
        "nickname": a.nickname,
        "label": a.label,
        "bizuin": a.bizuin,
        "enabled": bool(a.enabled),
        "renew_owner": a.renew_owner,
        "has_fingerprint": bool(a.fingerprint),
        "ua": a.ua,
        "proxy": _mask_proxy(a.proxy),
        "proxy_group": a.proxy_group,
        "tags": a.tags or "",
        "tags_list": [x for x in (a.tags or "").split(",") if x],
        "profile": _profile_brief(prof),
        "note": a.note,
        "updated_at": a.updated_at,
    }


def _latest_map(days: int = 14) -> dict[int, dict]:
    try:
        stats = mp_renew.renew_stats(days=days)
    except Exception:  # noqa: BLE001
        return {}
    out: dict[int, dict] = {}
    for aid, st in stats["accounts"].items():
        # ★ 探测结果必须取 `last_probe` 而不是 `last`：`last` 可能是退避行，
        #   它不是一次真实请求，`permit/write_ok` 都是默认 False。UI 若读它，
        #   会把"还在退避"渲染成"permit=0 / 写不可用"的假故障（2026-11-24 实测）。
        probe = st.get("last_probe")
        last = st.get("last")
        out[int(aid)] = {
            "last": dict(last) if last is not None else None,
            "last_probe": dict(probe) if probe is not None else None,
            "next_action": mp_renew.next_action(st),
            "consecutive_fail": st.get("consecutive_fail", 0),
        }
    return out


def _res_dict(res) -> dict:
    return {
        "ok": bool(res.ok),
        "reason": res.reason,
        "text": res.text,
        "permit": bool(res.permit),
        "write_ok": bool(res.write_ok),
        "switched": bool(res.switched),
        "ret": int(res.ret or 0),
        "last_login_age_h": res.last_login_age_h,
        "login_days_left": res.login_days_left,
        "notes": res.notes,
    }


# ---------------------------------------------------------------- 账号
@router.get("/mp/accounts")
def list_accounts(days: int = Query(14, ge=1, le=90),
                  tag: str = Query("", description="按标签精确筛选")) -> dict:
    accts = mp_store.list_all()
    tag = (tag or "").strip()
    if tag:
        accts = [a for a in accts if tag in (a.tags or "").split(",")]
    latest = _latest_map(days)
    items = []
    for a in accts:
        v = _account_view(a)
        v.update(latest.get(int(a.id or 0), {}))
        items.append(v)
    return {"items": items, "count": len(items)}


@router.get("/mp/accounts/{aid}/web-session")
def web_session(aid: int, request: Request) -> dict:
    """桌面端「进入公众号后台手动发帖」用的登录态。

    ★ 只允许本机调用：返回的是解码后的 cookie/token（等同账号控制权），
      由 Electron 主进程读取后注入独立会话，**不经前端页面**。
    """
    ip = (request.client.host if request.client else "") or ""
    if ip not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(403, "仅限本机调用")
    a = mp_store.get(aid)
    if a is None:
        raise HTTPException(404, "账号不存在")
    if not a.cookies:
        raise HTTPException(409, "该号没有登录 cookie，请先扫码或导入")
    tok = a.token or ""
    q = f"&token={tok}" if tok else ""
    return {
        "account_id": int(a.id or 0),
        "label": a.label,
        "token": tok,
        "cookies": dict(a.cookies),
        "ua": a.ua or "",
        "proxy": a.proxy or "",
        "home_url": "https://mp.weixin.qq.com/cgi-bin/home?t=home/index&lang=zh_CN" + q,
        "editor_url": ("https://mp.weixin.qq.com/cgi-bin/appmsg"
                       "?t=media/appmsg_edit_v2&action=edit&isNew=1&type=77"
                       "&lang=zh_CN" + q),
    }


@router.get("/mp/tags")
def list_tags() -> dict:
    tags: dict[str, int] = {}
    for a in mp_store.list_all():
        for tag in (a.tags or "").split(","):
            if tag:
                tags[tag] = tags.get(tag, 0) + 1
    return {"items": [{"tag": k, "count": v}
                      for k, v in sorted(tags.items(), key=lambda x: (-x[1], x[0]))]}


@router.post("/mp/accounts/bulk")
def bulk_accounts(body: MpBulkIn) -> dict:
    changed = mp_store.bulk_update(
        body.ids, enabled=body.enabled,
        add_tags=body.add_tags, remove_tags=body.remove_tags,
    )
    return {"ok": True, "changed": changed}


@router.post("/mp/accounts/{aid}/tags")
def set_account_tags(aid: int, body: MpTagsIn) -> dict:
    if mp_store.get(aid) is None:
        raise HTTPException(404, detail="账号不存在")
    tags = mp_store.set_tags(aid, body.tags)
    if tags is None:
        raise HTTPException(404, detail="账号不存在")
    return {"ok": True, "tags": tags,
            "tags_list": [x for x in tags.split(",") if x]}


@router.post("/mp/accounts/{aid}/enable")
def enable_account(aid: int, body: MpEnableIn) -> dict:
    if mp_store.get(aid) is None:
        raise HTTPException(404, detail="账号不存在")
    ok = mp_store.set_enabled(aid, body.enabled, body.note)
    return {"ok": ok, "enabled": body.enabled}


@router.delete("/mp/accounts/{aid}")
def delete_account(aid: int, request: Request) -> dict:
    require_admin(request)
    if mp_store.get(aid) is None:
        raise HTTPException(404, detail="账号不存在")
    return {"ok": mp_store.delete(aid), "note": "只删除登录态；历史成稿记录保留"}


# ---------------------------------------------------------------- 导入 / 登录
@router.post("/mp/import")
def import_cookie(body: MpImportIn) -> dict:
    try:
        acct = mp_session.import_cookie(body.cookie, name=body.name,
                                        log=lambda m: None)
    except MPLoginError as e:
        raise HTTPException(400, detail=f"{e.step}: {e.detail}") from e
    except Exception as e:
        raise HTTPException(400, detail=f"{type(e).__name__}: {e}") from e

    old = mp_store.by_bizuin(acct.bizuin)
    prof, ua, proxy, group, _seed = _profile(old, body.name, body.group,
                                              body.ua, body.proxy)
    acct.ua, acct.proxy = ua, proxy
    acct.proxy_group, acct.browser_profile = group, json.dumps(
        prof, ensure_ascii=False)
    desc = mp_renew.describe_permit(acct)

    if body.dry_run:
        return {"ok": True, "dry_run": True, "account": _account_view(acct),
                "permit": "permit=1" in desc, "message": desc}

    if old is None:
        licensing.check_account_slot(len(mp_store.list_all()))
    mp_store.save(acct)
    mp_renew.clear_retry(acct)
    res = mp_renew.renew(acct)
    mp_renew.save_if_changed(acct, res)
    fresh = mp_store.get(acct.id) or acct
    return {"ok": res.ok, "account": _account_view(fresh),
            "permit": bool(res.permit), "write_ok": bool(res.write_ok),
            "require_permit_ok": (not body.require_permit) or bool(res.permit),
            "message": res.text, "reason": res.reason}


@router.post("/mp/login")
def login(body: MpLoginIn) -> dict:
    old = mp_store.get(body.account_id) if body.account_id else None
    if body.account_id and old is None:
        raise HTTPException(404, detail=f"账号 id={body.account_id} 不存在")

    def _run(job: mp_jobs.MpJob) -> dict:
        prof, ua, proxy, group, seed = _profile(
            old, body.name, body.group, body.ua, body.proxy)
        qr_dir = Path(settings.output_dir) / "mp_web"
        qr_dir.mkdir(parents=True, exist_ok=True)
        qr = qr_dir / f"login_{job.id}.png"
        job.qr_path = str(qr)
        job.state = "waiting_scan"
        job.message = "请用微信扫码，并在手机上点确认"
        target = (old.nickname or old.name) if old else body.name
        new = mp_session.scan_login_browser(
            body.name or (old.name if old else "web"),
            timeout=body.timeout, qr_png=str(qr), headless=True,
            log=job.log, select_account=target or "",
            ua=ua, proxy=proxy, viewport=prof.get("viewport"),
            device_scale_factor=float(prof.get("device_scale_factor") or 1.0),
            timezone_id=prof.get("timezone_id", "Asia/Shanghai"),
            locale=prof.get("locale", "zh-CN"),
            init_script=mp_session.profile_init_script(seed, group))

        new.ua, new.proxy = ua, proxy
        new.proxy_group = group
        new.browser_profile = json.dumps(prof, ensure_ascii=False)

        # 扫错号：如果同微信下另一个号已存在，保存到那个号；否则报错
        if old and old.bizuin and new.bizuin and str(old.bizuin) != str(new.bizuin):
            same = mp_store.by_bizuin(new.bizuin)
            if same is None:
                raise RuntimeError(
                    f"扫码的是另一个号(bizuin={new.bizuin})，"
                    f"不是目标 {old.label}(bizuin={old.bizuin})；未保存")
            new.id = same.id
            new.name = same.name or new.name
            new.nickname = new.nickname or same.nickname
            job.log(f"⚠ 扫到「{same.label}」，已保存到该号，不覆盖目标号")
        # 新号才占授权席位；重登已有号不占
        if not new.id and mp_store.by_bizuin(new.bizuin) is None:
            licensing.check_account_slot(len(mp_store.list_all()))
        aid = mp_store.save(new)
        mp_renew.clear_retry(new)
        res = mp_renew.renew(new)
        mp_renew.save_if_changed(new, res)
        fresh = mp_store.get(aid) or new
        return {
            "ok": res.ok,
            "account_id": aid,
            "account": _account_view(fresh),
            "permit": bool(res.permit),
            "write_ok": bool(res.write_ok),
            "require_permit_ok": (not body.require_permit) or bool(res.permit),
            "reason": res.reason,
            "message": res.text,
        }

    job = mp_jobs.runner.submit("login", _run)
    return {"job_id": job.id, "state": job.state}


@router.get("/mp/jobs/{job_id}")
def get_job(job_id: str) -> dict:
    job = mp_jobs.runner.get(job_id)
    if job is None:
        raise HTTPException(404, detail="任务不存在或已清理")
    return job.to_dict()


@router.get("/mp/jobs/{job_id}/qr")
def get_job_qr(job_id: str):
    job = mp_jobs.runner.get(job_id)
    if job is None or not job.qr_path:
        raise HTTPException(404, detail="二维码还没生成")
    p = Path(job.qr_path)
    if not p.is_file():
        raise HTTPException(404, detail="二维码文件不存在")
    return FileResponse(p, media_type="image/png")


# ---------------------------------------------------------------- 身份
@router.get("/mp/identity")
def identity() -> dict:
    proxies = {str(r["url"]): r for r in db.list_proxies()}
    items = []
    for a in mp_store.list_enabled():
        issues = []
        if not a.fingerprint:
            issues.append("无指纹")
        if not a.ua:
            issues.append("无UA")
        if not a.proxy:
            issues.append("无代理(本机IP)")
        else:
            pr = proxies.get(str(a.proxy))
            if pr is not None and (pr["status"] or "") in ("failed", "slow"):
                issues.append(f"代理{pr['status']}")
        if a.renew_owner == "haoxu":
            issues.append("号续归属(本项目不switch)")
        items.append({**_account_view(a), "issues": issues,
                      "identity_ok": not issues})
    return {"items": items,
            "bad": sum(1 for x in items if not x["identity_ok"]),
            "count": len(items)}


@router.get("/mp/isolation")
def isolation(include_disabled: bool = Query(False)) -> dict:
    """多号防关联评分：登录指纹/UA/档案/代理/exit IP/地理重合度。"""
    return mp_isolation.audit(include_disabled=include_disabled)


@router.post("/mp/refresh-profile")
def refresh_profile(body: MpRefreshProfileIn) -> dict:
    acct = mp_store.get(body.account_id)
    if acct is None:
        raise HTTPException(404, detail="账号不存在")
    group = body.group or acct.proxy_group
    seed = f"{acct.bizuin or acct.name}-{int(time.time())}"
    prof = mp_session.browser_profile(seed, group)
    if body.ua:
        prof["ua"] = body.ua
    if body.proxy:
        prof["proxy"] = body.proxy
    acct.ua = prof["ua"]
    acct.proxy = prof.get("proxy", "")
    acct.proxy_group = group
    acct.browser_profile = json.dumps(prof, ensure_ascii=False)
    acct.fingerprint = ""
    acct.note = "profile-refreshed"
    mp_store.save(acct)
    return {"ok": True, "account": _account_view(acct),
            "warning": "旧指纹已清空；必须重新扫码登录才能捕获新指纹"}


# ---------------------------------------------------------------- 续期
@router.post("/mp/renew/switch")
def switch(body: MpSwitchIn) -> dict:
    acct = mp_store.get(body.account_id)
    if acct is None:
        raise HTTPException(404, detail="账号不存在")
    res = mp_renew.renew(acct, force_switch=body.force)
    mp_renew.save_if_changed(acct, res)
    return _res_dict(res)


@router.get("/mp/renew/report")
def renew_report(days: int = Query(14, ge=1, le=90)) -> dict:
    stats = mp_renew.renew_stats(days=days)
    accounts = []
    labels = {int(a.id or 0): a.label for a in mp_store.list_all()}
    for aid, st in stats["accounts"].items():
        last = st.get("last")
        probe = st.get("last_probe")
        accounts.append({
            "account_id": aid,
            "label": st.get("label") or labels.get(aid, f"#{aid}"),
            "attempts": st["attempts"], "ok": st["ok"],
            "switched": st["switched"],
            "qr_attempts": st["qr_attempts"], "qr_ok": st["qr_ok"],
            "consecutive_fail": st["consecutive_fail"],
            "last": dict(last) if last is not None else None,
            # UI 显示 permit/写可用要读这个（last 可能是没探测过的退避行）
            "last_probe": dict(probe) if probe is not None else None,
            "next_action": mp_renew.next_action(st),
            "lifetimes_h": st.get("lifetimes_h", []),
        })
    return {"days": days, "total": stats["total"], "ok": stats["ok"],
            "deaths": stats["deaths"], "lifetimes_h": stats["lifetimes_h"],
            "accounts": accounts}


# ---------------------------------------------------------------- 代理
@router.get("/mp/proxies")
def list_proxies() -> dict:
    rows = db.list_proxies()
    items = [{
        "id": int(r["id"]), "label": r["label"],
        "url": _mask_proxy(str(r["url"])), "group": r["group_name"] or "",
        "status": r["status"] or "unknown",
        "latency_ms": int(r["latency_ms"] or 0),
        "exit_ip": r["exit_ip"] or "",
        "last_check": r["last_check"] or 0,
        "enabled": bool(r["enabled"]),
        "expires_on": r["expires_on"] or "",
        "days_left": proxy_pool.days_left(r["expires_on"] or ""),
        "has_extract_url": bool(r["extract_url"]),
        "note": r["note"] or "",
    } for r in rows]
    counts: dict[str, int] = {}
    for x in items:
        counts[x["status"]] = counts.get(x["status"], 0) + 1
    return {"items": items, "count": len(items), "counts": counts}


@router.post("/mp/proxies")
def add_proxy(body: MpProxyIn, request: Request) -> dict:
    require_admin(request)
    try:
        url = proxy_pool.validate_url(body.url)
        pid = db.add_proxy(body.label or _mask_proxy(url), url,
                           body.note, body.group)
    except Exception as exc:
        raise HTTPException(400, detail=f"保存失败: {exc}") from exc
    return {"ok": True, "id": pid}


@router.post("/mp/proxies/import")
def import_proxies(body: MpProxyImportIn, request: Request) -> dict:
    require_admin(request)
    result = proxy_pool.import_text(body.text, body.group)
    return {"ok": not result.errors or (result.created + result.updated) > 0,
            **result.as_dict()}


@router.patch("/mp/proxies/{pid}")
def update_proxy(pid: int, body: MpProxyMetaIn, request: Request) -> dict:
    require_admin(request)
    if body.expires_on is not None and body.expires_on:
        try:
            from datetime import date

            date.fromisoformat(body.expires_on)
        except ValueError as exc:
            raise HTTPException(400, detail="到期日格式应为 YYYY-MM-DD") from exc
    ok = db.update_proxy_meta(
        pid, expires_on=body.expires_on, extract_url=body.extract_url,
        note=body.note,
    )
    if not ok:
        raise HTTPException(404, detail="代理不存在或没有可更新字段")
    return {"ok": True, "days_left": proxy_pool.days_left(body.expires_on or "")}


@router.delete("/mp/proxies/{pid}")
def delete_proxy(pid: int, request: Request) -> dict:
    require_admin(request)
    return {"ok": db.delete_proxy(pid)}


@router.post("/mp/proxies/check")
def check_proxies(body: MpProxyCheckIn, request: Request) -> dict:
    require_admin(request)
    import requests as rq
    rows = [r for r in db.list_proxies()
            if not body.ids or int(r["id"]) in body.ids]
    out = []
    for r in rows:
        url = str(r["url"])
        t0 = time.time()
        status, ip, err = "failed", "", ""
        try:
            rq.get("https://mp.weixin.qq.com/",
                   proxies={"http": url, "https": url}, timeout=8)
            lat = int((time.time() - t0) * 1000)
            status = "healthy" if lat <= 500 else "slow"
            for iu in ("https://api.ipify.org?format=json",
                       "https://ifconfig.me/ip"):
                try:
                    resp = rq.get(iu, proxies={"http": url, "https": url},
                                  timeout=8)
                    txt = resp.text.strip()
                    ip = (resp.json().get("ip", "") if "json" in iu
                          else txt)[:64]
                    if ip:
                        break
                except Exception:  # noqa: BLE001
                    continue
        except Exception as e:  # noqa: BLE001
            lat, err = 0, f"{type(e).__name__}: {e}"
        db.update_proxy_check(int(r["id"]), status, lat, ip)
        out.append({"id": int(r["id"]), "label": r["label"],
                    "url": _mask_proxy(url), "status": status,
                    "latency_ms": lat, "exit_ip": ip, "error": err})
    return {"items": out, "count": len(out),
            "failed": sum(1 for x in out if x["status"] == "failed")}


@router.post("/mp/proxies/assign")
def assign_proxy(body: MpProxyAssignIn) -> dict:
    acct = mp_store.get(body.account_id)
    if acct is None:
        raise HTTPException(404, detail="账号不存在")
    if body.proxy_id == 0:
        acct.proxy = ""
        acct.proxy_group = ""
        mp_store.save(acct)
        return {"ok": True, "warning": "已清空代理（本机 IP）"}
    row = next((r for r in db.list_proxies()
                if int(r["id"]) == body.proxy_id), None)
    if row is None:
        raise HTTPException(404, detail="代理不存在")
    acct.proxy = str(row["url"])
    acct.proxy_group = str(row["group_name"] or "")
    mp_store.save(acct)
    return {"ok": True, "account": _account_view(acct),
            "warning": "当前已登录会话的 IP/指纹不会热切换；建议重新扫码登录"}


@router.get("/mp/scheduler")
def scheduler_status() -> dict:
    """自动续期调度器状态（桌面版默认开启）。"""
    return scheduler_mod.scheduler.status()


@router.post("/mp/scheduler/run")
def scheduler_run() -> dict:
    """立即跑一轮续期检查（后台线程，不阻塞请求）。"""
    import threading

    if scheduler_mod.scheduler.status()["running"]:
        return {"ok": True, "started": False, "reason": "already_running"}
    threading.Thread(target=scheduler_mod.scheduler.run_once,
                     name="gzh-renew-manual", daemon=True).start()
    return {"ok": True, "started": True}


@router.get("/mp/health")
def mp_health() -> dict:
    accts = mp_store.list_all()
    latest = _latest_map(7)
    proxies = db.list_proxies()
    counts: dict[str, int] = {}
    for r in proxies:
        s = r["status"] or "unknown"
        counts[s] = counts.get(s, 0) + 1
    return {
        "accounts": {
            "total": len(accts),
            "enabled": sum(1 for a in accts if a.enabled),
            "with_fingerprint": sum(1 for a in accts if a.fingerprint),
            "with_proxy": sum(1 for a in accts if a.proxy),
            "no_fingerprint": sum(1 for a in accts if not a.fingerprint),
        },
        "proxies": {"total": len(proxies), "counts": counts},
        "renew": {
            "accounts": len(latest),
            "failed": sum(1 for x in latest.values()
                          if (x.get("last") or {}).get("ok") == 0),
        },
        "browser": _browser_health(),
        "safety": "默认只建草稿；自动发表需 WX_ALLOW_FREEPUBLISH=1（设置页「自动流水线」）",
    }


def _browser_health() -> dict:
    """扫码/续期依赖 Playwright 的 Node driver + Chromium。

    打包后这两个都可能丢（PyInstaller 只收 Python 模块、浏览器没复制），
    所以把它暴露到健康检查里，出问题一眼能看出来。
    """
    driver_ok = False
    driver = ""
    try:
        from playwright._impl._driver import compute_driver_executable

        exe = compute_driver_executable()
        node = exe[0] if isinstance(exe, (tuple, list)) else exe
        driver = str(node)
        driver_ok = Path(driver).exists()
    except Exception as exc:  # noqa: BLE001
        driver = f"{type(exc).__name__}: {exc}"

    root = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or str(
        Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "ms-playwright"
    )
    browsers: list[str] = []
    try:
        p = Path(root)
        if p.is_dir():
            browsers = sorted(x.name for x in p.iterdir() if x.is_dir())
    except OSError:
        pass
    return {
        "driver_ok": driver_ok,
        "driver": driver,
        "browsers_path": root,
        "browsers": browsers,
    }
