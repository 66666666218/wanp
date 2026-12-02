# -*- coding: utf-8 -*-
"""基础路由：探活 + 授权状态（2026-11-20 从 `system.py` 拆出）。

★ 为什么要单独一个文件：**续费模式**下业务路由一个都不注册（发布/采集/养号
  全停），但控制台仍然要能打开、能看授权、能买卡。所以这两个接口必须和
  "业务"分开放在两个 router 里 —— 拆之前它们和 `/api/dashboard` 在同一个
  router 上，没法只注册一半。
"""
from __future__ import annotations

import os
import time

from fastapi import APIRouter, HTTPException

router = APIRouter(prefix="/api", tags=["base"])

#: 重启请求的节流窗口(秒)。helper 起服务要十几秒,窗口内重复点只会
#: 叠出多个进程抢端口 —— 宁可让人等一下,也不让端口被自己人打乱。
_RESTART_COOLDOWN = 90.0
_last_restart_at = 0.0


@router.get("/health")
def health() -> dict:
    """探活 + 版本 + **运行模式**。

    ★ 版本从这里出(而不是前端写死):`/api/health` 本来就是看门狗与前端
      共用的探活口,顺手把 `build/stage` 一起给出去,省掉一次专门请求;
      前端显示的版本因此永远等于**正在跑的那个进程**的版本 —— 页面开着
      没刷新、服务已经升级的情况,一眼能看出来。

    ★ `mode`:"full" = 正常;"renewal" = 授权失效,只有控制台和购买活着。
      前端必须先看这个字段再决定加载面板 —— 否则续费模式下 20 个业务接口
      全 404,页面会显示成"连不上服务",而实际服务活得好好的。
    """
    from app.infra import license as lic
    from app.version import APP_BUILD, APP_STAGE, APP_VERSION
    from config.settings import get_settings

    return {"ok": True, "app": get_settings().app_name,
            "version": APP_VERSION, "build": APP_BUILD, "stage": APP_STAGE,
            "mode": lic.current_mode(), "pid": os.getpid()}


@router.post("/restart")
def restart_service() -> dict:
    """控制台「重启服务」:让客户续费后/改配置后能自己恢复,不用跑命令行。

    ★ 三个不能省的安全设计:
    1. **绑定 base router** —— 续费模式下业务路由全不注册,但"重启"恰恰
       是续费后要做的事。放 system 里会 404,客户就卡死在续费页。
    2. **不裸 kill** —— API 只拉起脱离进程树的 helper 就返回,helper 延迟
       终止旧进程、等端口释放、用与看门狗同一条命令起新服务。直接在请求
       里 kill 当前进程会让响应发不出去,前端只看到"网络错误"。
    3. **90 秒节流** —— 防止连点叠出多个进程抢 9006。

    鉴权由全局中间件负责(本路由不在 `_PUBLIC` 白名单),即必须带 WEB_PASSWORD。
    """
    global _last_restart_at

    now = time.monotonic()
    left = _RESTART_COOLDOWN - (now - _last_restart_at)
    if left > 0:
        raise HTTPException(429, f"重启刚发起过,{int(left)} 秒后再试")

    from app.infra.service_restart import spawn_helper

    try:
        result = spawn_helper(os.getpid())
    except RuntimeError as exc:
        raise HTTPException(500, str(exc)) from None
    _last_restart_at = now
    # 拉起交给每 5 分钟的看门狗计划任务,不是秒级完成 —— 前端必须知道
    # 正确的等待窗口,否则 90 秒判超时会误报"重启失败"。
    result["wait_hint"] = "看门狗将在 1-5 分钟内自动拉起服务"
    return result


@router.get("/license")
def license_state() -> dict:
    """本机授权状态（2026-11-20）。

    以前前端完全没有"我什么时候到期"这一格 —— 客户只在某天早上发现
    发不出去帖了，然后来问。到期前 7 天该有明显提示，这件事得先有数据。
    """
    from app.infra import license as lic

    return lic.public_state()
