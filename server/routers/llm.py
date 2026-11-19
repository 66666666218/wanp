# -*- coding: utf-8 -*-
"""出稿引擎(LLM)路由 —— 收费改为**统一云端**, 只保留一个引擎。

历史背景: 早期是"混合收费"——云端代理 + 用户自配 DeepSeek Key 二选一。
2026-11-19 起取消自配 Key: 所有出稿一律走 license-server 的 LLM 代理,
客户端不落上游 Key, 用户充值卡密(月/季/年)后直接使用。

发行版(``LICENSE_ENFORCE=1``)下:
- ``GET /llm/engine`` 只报云端状态, ``locked=True``;
- ``POST /llm/engine`` 传 ``mode=self`` 直接拒绝, 不会再写 .env 关掉云端开关。

开发模式(``LICENSE_ENFORCE=0``)保留 self 通道, 方便本机调试不烧云端额度。
"""
from __future__ import annotations

import time
from pathlib import Path

import requests
from fastapi import APIRouter
from pydantic import BaseModel, Field

from config.settings import HOME, settings
from core import envfile
from core.log import cost_estimate

router = APIRouter(tags=["llm"])

_ENV_NOTE = "出稿引擎设置(设置页写入; cloud=云端代理 / self=自配Key)"


def _env_path() -> Path:
    return Path(HOME) / ".env"


def _mask(key: str) -> str:
    return (key[:4] + "****" + key[-4:]) if len(key) > 10 else ("****" if key else "")


class EnginePayload(BaseModel):
    mode: str = Field(pattern="^(cloud|self)$")
    api_key: str = ""
    base_url: str = ""
    model: str = ""


@router.get("/llm/engine")
def get_engine() -> dict:
    """当前出稿引擎状态。Key 只回掩码, 绝不回显明文。

    发行版强制云端: ``locked=True``, 前端据此隐藏"自配 Key"入口。
    """
    locked = bool(getattr(settings, "license_enforce", False))
    via_cloud = settings.llm_via_license_server or locked
    return {
        "mode": "cloud" if via_cloud else "self",
        "locked": locked,
        "provider": settings.llm_provider,
        "model": settings.llm_model,
        "base_url": settings.llm_base_url,
        "api_key_set": bool(settings.llm_api_key),
        "api_key_masked": _mask(settings.llm_api_key),
        # 供定价展示: 真实口径见 doc/云端卡密接入 与 CHANGELOG 2026-11-09
        "cost_per_article": cost_estimate(3200),
    }


@router.post("/llm/engine")
def set_engine(payload: EnginePayload) -> dict:
    """切换出稿引擎并持久化到 .env(热生效)。

    mode=self 时 api_key 必填; base_url/model 留空用默认
    (https://api.deepseek.com / deepseek-chat)。
    mode=cloud 时只写开关, 已存的 Key 保留不动(仅开发模式还有意义)。

    发行版(license_enforce)不允许切 self —— 收费统一云端, 用户不持上游 Key。
    """
    if payload.mode == "self" and getattr(settings, "license_enforce", False):
        return {
            "ok": False,
            "error": "发行版出稿统一走云端代理，不支持自配 Key。请使用卡密（月/季/年卡）。",
        }
    updates: dict[str, str] = {}
    if payload.mode == "self":
        key = payload.api_key.strip()
        if not key and not settings.llm_api_key:
            return {"ok": False, "error": "自配引擎需要先填 API Key"}
        if key:
            updates["DEEPSEEK_API_KEY"] = key
        if payload.base_url.strip():
            updates["DEEPSEEK_BASE_URL"] = payload.base_url.strip()
        if payload.model.strip():
            updates["DEEPSEEK_MODEL"] = payload.model.strip()
        updates["LLM_VIA_LICENSE_SERVER"] = "0"
    else:
        updates["LLM_VIA_LICENSE_SERVER"] = "1"

    changed = envfile.upsert_env(_env_path(), updates, note=_ENV_NOTE)
    # 热更新运行时 settings(rewriter.call_llm 每次都从 settings 读, 立即生效)
    if "DEEPSEEK_API_KEY" in updates:
        settings.llm_api_key = updates["DEEPSEEK_API_KEY"]
    if "DEEPSEEK_BASE_URL" in updates:
        settings.llm_base_url = updates["DEEPSEEK_BASE_URL"]
    if "DEEPSEEK_MODEL" in updates:
        settings.llm_model = updates["DEEPSEEK_MODEL"]
    settings.llm_via_license_server = payload.mode == "cloud"
    return {
        "ok": True,
        "mode": payload.mode,
        "changed_keys": changed,
        "note": "已写入 .env 并立即生效" if changed else "配置未变化",
    }


class TestPayload(BaseModel):
    api_key: str = ""
    base_url: str = ""
    model: str = ""


@router.post("/llm/test")
def test_engine(payload: TestPayload) -> dict:
    """连通性测试: 用给定(或当前)配置发一个 8-token 的最小补全。

    ★ 传入的 key 只用于本次测试, **不落盘** —— 保存仍要走 POST /llm/engine。
    """
    key = payload.api_key.strip() or settings.llm_api_key
    base = (payload.base_url.strip() or settings.llm_base_url).rstrip("/")
    model = payload.model.strip() or settings.llm_model
    if not key:
        return {"ok": False, "error": "未提供 API Key"}
    started = time.time()
    try:
        r = requests.post(
            f"{base}/chat/completions",
            json={"model": model, "messages": [{"role": "user", "content": "ping"}],
                  "max_tokens": 8, "stream": False},
            headers={"Authorization": f"Bearer {key}",
                     "Content-Type": "application/json"},
            timeout=30,
        )
    except requests.RequestException as e:
        return {"ok": False, "error": f"网络异常: {e}"}
    ms = int((time.time() - started) * 1000)
    if r.status_code != 200:
        detail = r.text[:200]
        if r.status_code == 401:
            detail = "Key 无效或未充值(401)"
        elif r.status_code == 402:
            detail = "账户余额不足(402)"
        elif r.status_code == 429:
            detail = "触发限流(429), Key 本身有效"
        return {"ok": False, "status": r.status_code, "error": f"{r.status_code}: {detail}"}
    data = r.json()
    got = ((data.get("choices") or [{}])[0].get("message") or {}).get("content", "")
    return {"ok": True, "latency_ms": ms, "model": data.get("model", model),
            "reply": (got or "")[:40]}
