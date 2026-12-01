"""自动流水线开关路由 —— 设置页一键开/关「出稿 / 发表 / 合并 / 养号单发」。

★ 背景（用户 2026-12-01「客户端要能完成闭环，不借助 AI」）：
  这些开关原先是 `.env` 里的键，改完还得重启服务才生效，安装版用户无从下手。
  这里提供读写接口：写 `.env`（持久化）+ 同步 `settings`（热生效）+ 起停调度线程
  （`start()`/`stop()` 幂等），让客户端界面能自助把整条流水线打开。

## 分段开启（依赖关系）

  * `wx_freepublish`（WX_ALLOW_FREEPUBLISH）是「能不能真的点发表」的总闸；
  * `publish_mass`（PUBLISH_ALLOW_MASS）是群发第二把钥匙，
    **只有总闸开着才允许打开**（否则群发永远跑不起来，开着没有意义）。
  * 其余开关可以单独打开，但线程是否真的跑起来由各调度器自己的 `_enabled()`
    决定 —— 例如 `merge` 打开而总闸没开，合并线程不会启动，状态里 `thread_alive`
    会一直是 false，前端据此提示「先开总闸」。

## 为什么危险项要二次确认

  打开 `wx_freepublish` / `publish_mass` 之后，调度器会**在到点时真的把内容发出去**
  （群发还会推给全部粉丝，每号每天一次，不可撤回）。前端必须让用户显式确认，
  所以这里要求 `confirm=true` 才接受这两个键的「打开」请求；关闭不需要确认。
"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException

from config.settings import HOME, settings
from core import envfile
from server.schemas import SwitchesIn

router = APIRouter(tags=["switches"])

_ENV_NOTE = "自动流水线开关(设置页写入; 1=开 / 0=关)"

#: 前端可切换的开关。键 = API 字段名，值 = (.env 键, settings 字段)。
SWITCHES: dict[str, tuple[str, str]] = {
    "wx_freepublish": ("WX_ALLOW_FREEPUBLISH", "wx_allow_freepublish"),
    "publish_mass": ("PUBLISH_ALLOW_MASS", "publish_allow_mass"),
    "merge": ("PUBLISH_AUTO_MERGE", "publish_auto_merge"),
    "nurture_publish": ("NURTURE_PUBLISH_ENABLED", "nurture_publish_enabled"),
    "generation": ("GENERATION_AUTO", "generation_auto"),
}

#: 打开前必须 `confirm=true` 的键（打开 = 自动发表/群发，发出去不可撤回）。
_DANGEROUS = ("wx_freepublish", "publish_mass")


def _env_path() -> Path:
    return Path(HOME) / ".env"


def _schedulers() -> dict[str, object]:
    """延迟导入，避免路由模块在被 lifespan 之前 import 时循环引用。"""
    from server.generation_scheduler import scheduler as gen
    from server.merge_scheduler import scheduler as merge
    from server.nurture_publish_scheduler import scheduler as nurture
    from server.publish_scheduler import scheduler as publish

    return {"generation": gen, "publish": publish, "merge": merge,
            "nurture_publish": nurture}


def _current() -> dict[str, bool]:
    return {
        "wx_freepublish": bool(getattr(settings, "wx_allow_freepublish", False)),
        "publish_mass": bool(getattr(settings, "publish_allow_mass", False)),
        "merge": bool(getattr(settings, "publish_auto_merge", False)),
        "nurture_publish": bool(getattr(settings, "nurture_publish_enabled", True)),
        "generation": bool(getattr(settings, "generation_auto", True)),
    }


def _threads() -> dict[str, bool]:
    return {k: bool(getattr(s, "status")()["thread_alive"]) for k, s in _schedulers().items()}


@router.get("/switches")
def get_switches() -> dict:
    """当前开关 + 各调度线程是否真的在跑（只读本地配置，不联网）。"""
    return {
        "switches": _current(),
        "threads": _threads(),
        "auto_tag": str(getattr(settings, "publish_auto_tag", "") or ""),
        "dangerous": list(_DANGEROUS),
        "note": (
            "出稿 06:00 → 合并 07:30 → 群发 08:00 → 养号 09:00（本地时间）。"
            "打开总闸 WX_ALLOW_FREEPUBLISH 后，调度器才会真的把内容发出去。"
        ),
    }


@router.post("/switches")
def set_switches(body: SwitchesIn) -> dict:
    """切换开关：写 .env 持久化 + 同步 settings 热生效 + 起停对应调度线程。

    body 形如 ``{"wx_freepublish": true, "merge": false, "confirm": true}``；
    未出现的键不动。``confirm=true`` 是打开危险开关（总闸/群发）的必要条件。
    """
    wanted = {k: v for k, v in body.model_dump().items()
              if k in SWITCHES and v is not None}
    confirm = bool(body.confirm)

    if not wanted:
        raise HTTPException(422, detail="至少给一个开关字段")

    turning_on = [k for k, v in wanted.items() if v and k in _DANGEROUS]
    if turning_on and not confirm:
        raise HTTPException(
            403,
            detail=(f"{'/'.join(turning_on)} 打开后到点会真的把内容发出去"
                    "（群发会推给全部粉丝、不可撤回）。确认请带 confirm=true。"),
        )
    # 群发钥匙依赖总闸：总闸没开（也不在这次打开）时，单独开群发没意义。
    if wanted.get("publish_mass") and not (
            wanted.get("wx_freepublish")
            or getattr(settings, "wx_allow_freepublish", False)):
        raise HTTPException(
            409, detail="群发开关依赖总开关：请先打开 WX_ALLOW_FREEPUBLISH。")

    updates = {SWITCHES[k][0]: ("1" if v else "0") for k, v in wanted.items()}
    changed = envfile.upsert_env(_env_path(), updates, note=_ENV_NOTE)
    for key, val in wanted.items():
        setattr(settings, SWITCHES[key][1], val)

    sched = _schedulers()
    started: dict[str, bool] = {}
    stopped: dict[str, bool] = {}
    for key, val in wanted.items():
        sch = sched.get(key)
        if sch is None:
            continue
        if val:
            # start() 自带幂等（禁用或已有线程直接返回 False），可以放心调。
            started[key] = bool(sch.start())
        else:
            sch.stop()
            stopped[key] = True

    return {
        "ok": True,
        "changed": changed,
        "switches": _current(),
        "threads": _threads(),
        "started": started,
        "stopped": stopped,
        "restart_required": False,
    }
