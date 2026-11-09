# -*- coding: utf-8 -*-
"""出稿引擎(LLM)路由 —— 混合收费模式的核心配置面。

两种引擎:
- cloud(默认, 发行版): 洗稿走 license-server 的 LLM 代理, prompt 在服务端
  组装, 客户端不落上游 Key。成本由卡密定价覆盖(实测篇均 ≈¥0.015)。
- self(自配 Key): 用户填自己的 DeepSeek Key, 客户端直连, 用本地
  prompts/rewrite.py(与服务端 gzh_prompts.py 同源), 出稿质量一致。
  用户省云端额度, 发行方省 LLM 成本。

注意: 无论哪种引擎, 授权(卡密)、云端候选池、云端打分都**不受影响** ——
那是收费核心; 自配 Key 只接管 LLM 出稿环节。

落盘: 写 GZH_HOME/.env(LLM_VIA_LICENSE_SERVER / DEEPSEEK_API_KEY /
DEEPSEEK_BASE_URL / DEEPSEEK_MODEL), 并热更新运行时 settings —— 立即生效,
无需重启后端。桌面版 Electron 会尊重 .env 里显式写的 LLM_VIA_LICENSE_SERVER。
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
    """当前出稿引擎状态。Key 只回掩码, 绝不回显明文。"""
    via_cloud = settings.llm_via_license_server
    return {
        "mode": "cloud" if via_cloud else "self",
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
    mode=cloud 时只写开关, 已存的 Key 保留不动(下次切回 self 还能用)。
    """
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
