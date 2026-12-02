# -*- coding: utf-8 -*-
"""购买 / 续费路由（2026-11-20）。

为什么由客户端后端转发、而不是让浏览器直连授权服务器：

1. 授权服务器**没有开 CORS**（它是给软件后端调的，不是给网页调的），
   前端 `fetch("https://wanp.../pay/order")` 会死在预检上；
2. 机器码是激活凭据的一部分，不该在浏览器里拼，更不该让页面插件读到；
3. 卡密只在本机落盘一次，少一个可以被复制的中间环节。

价格不在客户端写死：`/api/buy/plans` 转发授权服务器的 `/pay/plans`，
改价只改服务器一处。授权服务器不可达时回落一份常量，保证面板不白屏
（但 `pay_ready=false`，前端会把按钮置灰而不是让人点了报错）。
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from config.settings import get_settings

router = APIRouter(prefix="/api", tags=["buy"])

#: 授权服务器不可达时的兜底套餐（只用于"显示"，下单仍以服务器为准）。
#: 与 license_server/app.py `_PLANS["matrix"]` 对齐，改价两边都要动 ——
#: 这正是它只当兜底的原因：正常路径永远读服务器。
_FALLBACK_PLANS = [
    {"plan": "monthly", "name": "月卡", "money": "9.90", "days": 30,
     "tokens": 1_000_000},
    {"plan": "quarterly", "name": "季卡", "money": "26.90", "days": 90,
     "tokens": 1_000_000},
    {"plan": "yearly", "name": "年卡", "money": "89.00", "days": 365,
     "tokens": 1_000_000},
]

#: 订单号白名单形状：授权服务器生成的是 `GZ` + 12 位时间 + 6 位随机 hex。
#: 校验不是为了"好看"——这个值会被拼进 URL 路径，不校验就等于让前端
#: 决定后端去请求哪个路径。
_ORDER_RE = re.compile(r"^[A-Za-z0-9]{6,32}$")


class BuyIn(BaseModel):
    plan: str = "monthly"


def _base() -> str:
    u = (get_settings().license_server_url or "").strip().rstrip("/")
    if not u:
        raise HTTPException(503, "未配置 LICENSE_SERVER_URL，无法购买（请联系作者）")
    return u


def _call(path: str, payload: dict | None = None,
          timeout: int = 15) -> tuple[int, dict]:
    """GET(无 payload) / POST，统一返回 (状态码, 字典)。

    ★ 不抛 urllib 的原异常：授权服务器回 400/403 时 body 里是
      `{"detail": "..."}`，那才是用户该看到的话（"卡密已过期"之类）；
      直接抛 HTTPError 会变成一句 "HTTP Error 403"，等于什么都没说。
    """
    url = _base() + path
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        raw = b""
        try:
            raw = exc.read()
        except Exception:  # noqa: BLE001 - 读不到 body 就按状态码说话
            pass
        try:
            body = json.loads(raw.decode() or "{}")
        except Exception:  # noqa: BLE001
            body = {"detail": raw.decode(errors="ignore")[:200]}
        return exc.code, body
    except urllib.error.URLError as exc:
        raise HTTPException(
            503, f"连不上授权服务器（{exc.reason}）") from exc
    except TimeoutError as exc:
        raise HTTPException(504, "授权服务器响应超时") from exc


@router.get("/buy/plans")
def buy_plans() -> dict:
    """套餐表。`source=remote` 表示价格来自授权服务器，`fallback` 是兜底值。"""
    product = (getattr(get_settings(), "license_product", "") or "matrix")
    try:
        status, body = _call(f"/pay/plans?product={product}", timeout=8)
        if status == 200 and body.get("plans"):
            return {"ok": True, "source": "remote", "product": product,
                    "pay_ready": bool(body.get("pay_ready")),
                    "plans": body["plans"]}
    except HTTPException:
        pass        # 兜底：下面走常量，不让购买页因为网络问题变白板
    return {"ok": True, "source": "fallback", "product": product,
            "pay_ready": False, "plans": _FALLBACK_PLANS}


@router.post("/buy/order")
def buy_order(payload: BuyIn) -> dict:
    """下单：带本机机器码，返回收银台地址（前端 window.open 打开）。"""
    from app.infra.license import machine_code

    plan = (payload.plan or "").strip().lower()
    if not re.fullmatch(r"[a-z]{3,12}", plan):
        raise HTTPException(400, "套餐代码不合法")
    status, body = _call("/pay/order", {
        "plan": plan,
        "product": getattr(get_settings(), "license_product", "") or "matrix",
        "machine_code": machine_code(),
    })
    if status != 200:
        raise HTTPException(status, str(body.get("detail") or "下单失败"))
    if not str(body.get("pay_url", "")).startswith("http"):
        raise HTTPException(502, "支付平台未返回收银台地址")
    return body


@router.get("/buy/order/{order_no}")
def buy_status(order_no: str) -> dict:
    """轮询订单；paid 时**顺手激活**，前端只管刷新授权状态。

    激活失败（比如卡密属于别的机器）不当成查询失败：订单确实已支付，
    照实返回 `activated=false` + 原因，让人去手工处理，别让人以为钱丢了。
    """
    if not _ORDER_RE.match(order_no or ""):
        raise HTTPException(400, "订单号格式不对")
    status, body = _call(f"/pay/order/{order_no}")
    if status != 200:
        raise HTTPException(status, str(body.get("detail") or "查询失败"))
    out = {k: body.get(k) for k in
           ("order_no", "status", "money", "plan") if k in body}
    out["activated"] = False
    card = str(body.get("card_key") or "")
    if body.get("status") == "paid" and card:
        from app.infra import license as lic

        if lic.cached_card() == card:
            out["activated"] = True
            out["note"] = "本机已是这张卡，无需重复激活"
        else:
            try:
                st = lic.activate(card)
                out["activated"] = True
                out["expires_at"] = st.get("expires_at", "")
            except ValueError as exc:
                out["note"] = f"已支付，但自动激活失败：{exc}（卡密 {card}，可手工激活）"
            except Exception as exc:  # noqa: BLE001 - 兜底，别把支付结果吞掉
                out["note"] = f"已支付，但自动激活异常:{exc}（卡密 {card}）"
    return out
