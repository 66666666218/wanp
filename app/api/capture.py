# -*- coding: utf-8 -*-
"""控制台「扫码登录」:把 `tools/login_capture.py` 的能力接进 Web 页面。

## 为什么必须有它
登记账号/网盘号在页面上能点,但**让号真正活过来**的那一步(登录抓 cookie +
封印真实 UA/出口)以前只能跑命令行 —— 客户装上系统还得找 AI 帮忙,这不合理。
本模块把那一步做成:点按钮 → 服务端开有头浏览器 → 人扫码 → 自动验真写库 →
页面轮询出结果,全程不用离开控制台。

## 部署边界(必读)
服务只监听 `127.0.0.1`,浏览器窗口**开在服务所在那台电脑的桌面上**。
远程访问控制台时人看不到那个窗口 —— 这种情况不要用本功能,仍走
`tools/login_capture.py` 在那台机器上操作。

## 纪律(与 CLI 同源,不重写一份)
- 抓 cookie / 过滤 / 验值 / 写库全部复用 `tools.login_capture`,不在这里另写。
- 同一时刻只允许一个扫码任务:多个有头浏览器一起弹,人会扫错号。
- 凭据明文**不进 job 状态**;只回长度与平台身份,连脱敏预览都不给。
- 网盘先验活再进池,和 CLI 的口径一致。
"""
from __future__ import annotations

import contextlib
import io
import threading
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.db.database import get_session_factory, session
from app.db.models import Account

router = APIRouter(prefix="/api/capture", tags=["capture"])

#: job 只活在内存里:扫码是短任务,重启后重扫即可,没必要落库。
_JOBS: dict[str, dict] = {}
_LOCK = threading.Lock()
_ACTIVE = ""

_PAN_TO_CLI = {"baidu": "baidu_pan", "quark": "quark_pan",
               "xunlei": "xunlei_pan"}


class AccountCaptureIn(BaseModel):
    timeout: int = 300


class NewAccountCaptureIn(BaseModel):
    """一步到位:登记 + 挂代理 + 扫码抓凭据 + 封印,客户不必先建空号。"""
    platform: str
    label: str
    domain: str = ""
    proxy_id: int = 0
    timeout: int = 300


class PanCaptureIn(BaseModel):
    kind: str = "baidu"
    label: str = ""
    timeout: int = 300


def _new_job(title: str) -> str:
    global _ACTIVE
    with _LOCK:
        old = _JOBS.get(_ACTIVE, {})
        if old.get("state") == "running":
            raise HTTPException(
                409, f"已有一个扫码任务在进行中({_ACTIVE})—— "
                     "两个浏览器一起弹会扫错号,请等它结束或超时")
        jid = uuid.uuid4().hex[:12]
        _ACTIVE = jid
        _JOBS[jid] = {"state": "running", "title": title,
                      "text": "正在打开浏览器…", "log": "", "result": {},
                      "started": time.time()}
        return jid


def _set(jid: str, **kw) -> None:
    with _LOCK:
        job = _JOBS.get(jid)
        if job is not None:
            job.update(kw)


def _sync_log(jid: str, buf: io.StringIO) -> None:
    """把 CLI 的进度输出搬到 job 里,页面上能看到"打开登录页/已抓到"等步骤。"""
    with _LOCK:
        job = _JOBS.get(jid)
        if job is not None:
            job["log"] = buf.getvalue()[-2000:]


def _run_account(jid: str, account_id: int, timeout: int) -> None:
    buf = io.StringIO()
    try:
        from app.infra.tools_bridge import (PLATFORMS, apply_to_db, capture,
                                            extract_value, filter_cookies,
                                            validate)
        from app.infra.egress import proxy_of

        with contextlib.redirect_stdout(buf):
            db = get_session_factory()()
            try:
                acc = db.get(Account, account_id)
                if acc is None:
                    raise RuntimeError(f"账号 #{account_id} 不存在")
                platform = acc.platform
                if platform not in PLATFORMS:
                    raise RuntimeError(f"{platform} 没有扫码登录流程")
                row = proxy_of(db, account_id)
                proxy_url = row.url if row else ""
            finally:
                db.close()

            _set(jid, text=f"已打开 {platform} 登录页 —— "
                           "请在弹出的浏览器窗口里登录/扫码，页面会自动继续。")
            got = capture(platform, proxy_url, timeout, headless=False)
            keep = filter_cookies(platform, got["cookies"])
            value = extract_value(platform, keep)
            ok, why = validate(platform, value)
            if not ok:
                raise RuntimeError(f"{why}；{PLATFORMS[platform].hint}")

            _set(jid, text="凭据已抓到，正在写库并核验登录身份…")
            db2 = get_session_factory()()
            try:
                res = apply_to_db(db2, platform, value, ua=got["ua"],
                                  ip=got["ip"], account_id=account_id,
                                  proxy_url=proxy_url)
            finally:
                db2.close()

        if not res.get("ok"):
            raise RuntimeError(res.get("error") or "写库失败")
        who = res.get("whoami") or {}
        dup = res.get("duplicate_of") or []
        text = f"完成：账号 #{account_id} 的凭据已加密入库，UA/出口已封印。"
        if who.get("name") or who.get("uid"):
            text += f" 平台身份：{who.get('name') or '(无名)'} uid={who.get('uid') or '—'}。"
        if dup:
            text += f" ⚠ 与账号 {dup} 是同一个平台 uid —— 两个档案别一起跑。"
        # ★ 凭据一个字符都不出接口:连脱敏预览都不给(短值会露前缀)。
        #   页面要确认"抓到了",看长度和平台身份就够了。
        _set(jid, state="ok", text=text, result={
            "account_id": account_id, "cookie_len": len(value),
            "nickname": who.get("name") or "", "uid": who.get("uid") or "",
            "duplicate_of": dup})
    except Exception as exc:  # noqa: BLE001 - 结果要回到页面,不能只留服务端日志
        _set(jid, state="fail", text=f"没成功：{type(exc).__name__}: {exc}")
    finally:
        _sync_log(jid, buf)


def _run_new_account(jid: str, platform: str, label: str, domain: str,
                     proxy_url: str, timeout: int) -> None:
    """新号一步到位。与 `_run_account` 分开写:一个改已有号、一个建号,
    写库参数不同,合并成一个函数会让"该不该 register"这支判断越来越糊。"""
    buf = io.StringIO()
    try:
        from app.infra.tools_bridge import (PLATFORMS, apply_to_db, capture,
                                            extract_value, filter_cookies,
                                            validate)
        with contextlib.redirect_stdout(buf):
            _set(jid, text=f"已打开 {platform} 登录页 —— "
                           "请在弹出的浏览器窗口里登录/扫码，页面会自动继续。")
            got = capture(platform, proxy_url, timeout, headless=False)
            keep = filter_cookies(platform, got["cookies"])
            value = extract_value(platform, keep)
            ok, why = validate(platform, value)
            if not ok:
                raise RuntimeError(f"{why}；{PLATFORMS[platform].hint}")

            _set(jid, text="凭据已抓到，正在登记账号并封印登录现场…")
            db = get_session_factory()()
            try:
                res = apply_to_db(db, platform, value, ua=got["ua"],
                                  ip=got["ip"], label=label, domain=domain,
                                  proxy_url=proxy_url)
            finally:
                db.close()

        if not res.get("ok"):
            raise RuntimeError(res.get("error") or "写库失败")
        who = res.get("whoami") or {}
        dup = res.get("duplicate_of") or []
        aid = res.get("account_id")
        text = f"完成：新号 #{aid} 已登记，凭据加密入库，UA/出口已封印。"
        if who.get("name") or who.get("uid"):
            text += f" 平台身份：{who.get('name') or '(无名)'} uid={who.get('uid') or '—'}。"
        if dup:
            text += f" ⚠ 与账号 {dup} 是同一个平台 uid —— 两个档案别一起跑。"
        _set(jid, state="ok", text=text, result={
            "account_id": aid, "cookie_len": len(value),
            "nickname": who.get("name") or "", "uid": who.get("uid") or "",
            "duplicate_of": dup})
    except Exception as exc:  # noqa: BLE001
        _set(jid, state="fail", text=f"没成功：{type(exc).__name__}: {exc}")
    finally:
        _sync_log(jid, buf)


def _run_pan(jid: str, kind: str, label: str, timeout: int) -> None:
    buf = io.StringIO()
    try:
        from app.infra.tools_bridge import (capture, capture_xunlei,
                                            check_baidu, check_quark,
                                            check_xunlei, cookie_header,
                                            filter_cookies)
        from app.services.pan_accounts import add as add_pan_account

        if kind not in _PAN_TO_CLI:
            raise RuntimeError(f"盘型只能是 {'/'.join(_PAN_TO_CLI)}")
        platform = _PAN_TO_CLI[kind]
        checker = {"baidu": check_baidu, "quark": check_quark,
                   "xunlei": check_xunlei}[kind]
        with contextlib.redirect_stdout(buf):
            _set(jid, text=f"已打开 {kind} 登录页 —— "
                           "请在弹出的浏览器窗口里登录/扫码，页面会自动继续。")
            if kind == "xunlei":
                got = capture_xunlei(proxy_url="", timeout=timeout,
                                     headless=False)
                value = got.get("value") or ""
            else:
                got = capture(platform, "", timeout, headless=False)
                value = cookie_header(filter_cookies(platform, got["cookies"]))
            if not value:
                raise RuntimeError("没抓到登录态 —— 可能没登录完成就关了窗口")

            _set(jid, text="正在验活（确认这份凭据真能列目录）…")
            ok, why = checker(value, list_root=True)
            if not ok:
                raise RuntimeError(why)
            db = get_session_factory()()
            try:
                row, existed = add_pan_account(db, kind, value, label=label)
            finally:
                db.close()

        text = f"完成：{why}；已进网盘账号池 #{row.id}（立即生效，不用重启）。"
        if existed:
            text += " 这份凭据早就在池里，没有重复写入。"
        _set(jid, state="ok", text=text,
             result={"id": row.id, "kind": kind, "existed": bool(existed)})
    except Exception as exc:  # noqa: BLE001
        _set(jid, state="fail", text=f"没成功：{type(exc).__name__}: {exc}")
    finally:
        _sync_log(jid, buf)


@router.post("/account/{account_id}")
def start_account_capture(account_id: int, payload: AccountCaptureIn,
                          db: Session = Depends(session)) -> dict:
    """给已有账号扫码抓凭据。必须先登记账号(页面「登记账号」)。"""
    if db.get(Account, account_id) is None:
        raise HTTPException(404, f"账号 #{account_id} 不存在")
    jid = _new_job(f"账号 #{account_id}")
    threading.Thread(target=_run_account,
                     args=(jid, account_id, max(30, min(payload.timeout, 900))),
                     daemon=True, name=f"capture-account-{account_id}").start()
    return {"job_id": jid,
            "text": "已启动。请立刻看服务所在电脑弹出的浏览器窗口并登录/扫码。"}


@router.post("/new-account")
def start_new_account_capture(payload: NewAccountCaptureIn,
                              db: Session = Depends(session)) -> dict:
    """一步到位加平台号:不必先「登记账号」再去找卡片按钮。"""
    from app.infra.tools_bridge import PLATFORMS

    platform = (payload.platform or "").strip().lower()
    if platform not in PLATFORMS:
        raise HTTPException(400, f"平台只能是 {'/'.join(PLATFORMS)}")
    label = (payload.label or "").strip()
    if not label:
        raise HTTPException(400, "必须填备注名")
    domain = (payload.domain or "").strip()
    if not domain:
        raise HTTPException(400, "必须填赛道 —— 裸号会让采集/素材/画像全链路漂移")

    proxy_url = ""
    if payload.proxy_id:
        from app.db.models import Proxy

        pr = db.get(Proxy, payload.proxy_id)
        if pr is None or not (pr.url or "").strip():
            raise HTTPException(404, f"出口 #{payload.proxy_id} 不存在或没有地址")
        proxy_url = pr.url

    jid = _new_job(f"新号 {platform}/{label}")
    threading.Thread(target=_run_new_account,
                     args=(jid, platform, label, domain, proxy_url,
                           max(30, min(payload.timeout, 900))),
                     daemon=True, name="capture-new-account").start()
    return {"job_id": jid,
            "text": "已启动。请立刻看服务所在电脑弹出的浏览器窗口并登录/扫码。"}


@router.post("/pan")
def start_pan_capture(payload: PanCaptureIn) -> dict:
    """扫码把网盘号加进池子。验活通过才写。"""
    jid = _new_job(f"网盘 {payload.kind or 'baidu'}")
    threading.Thread(target=_run_pan,
                     args=(jid, (payload.kind or "baidu").strip().lower(),
                           (payload.label or "").strip(),
                           max(30, min(payload.timeout, 900))),
                     daemon=True, name="capture-pan").start()
    return {"job_id": jid,
            "text": "已启动。请立刻看服务所在电脑弹出的浏览器窗口并登录/扫码。"}


@router.get("/status/{job_id}")
def capture_status(job_id: str) -> dict:
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            raise HTTPException(404, "扫码任务不存在(服务重启后旧任务会消失)")
        out = {k: job[k] for k in ("state", "title", "text", "log",
                                   "result", "started")}
    return out
