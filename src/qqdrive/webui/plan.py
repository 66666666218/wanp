"""运行计划与投放参数：把「一天跑几轮 / 下次几点 / 每轮打几个」做进界面。

为什么单独一个模块：
  · 轮次频率**不在 `.env` 里**，它是 Windows 计划任务（`qqqindao-daily`）的触发器。
    界面上原来只有一句**写死的**「每 3 小时一轮 · 8 轮/天」—— 改了任务它不会变，
    属于"看起来是信息、其实是装饰"的那种坑。
  · 每轮打几个（`DAILY_ROLLOUT_TARGETS`）、每频道每天上限（`PUBLISH_DAILY_LIMIT`）
    在 `.env` 里，以前只能手动改文件 + 重启。

读任务的做法：**直接解析任务 XML**（`C:\\Windows\\System32\\Tasks\\qqqindao-daily`），
不调 `schtasks` / PowerShell。理由：XML 普通用户就能读（6862 字节，UTF-16），
不用起子进程、没有中文编码来回转、失败也能说清是哪一步。

⚠️ 加了/删了触发器之后，这里读到的东西立刻变 —— 因为读的就是系统里的真相，
   不是缓存，也不是我们自己的配置文件。
"""

from __future__ import annotations

import os
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from qqdrive.core.config import load_config
from qqdrive.services import envfile
from qqdrive.webui import data as D

TASK_NAME = "qqqindao-daily"
TASK_XML = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "Tasks" / TASK_NAME

#: 界面能改的参数：名字 → (环境变量键, 最小, 最大, 人话)
SPEC: dict[str, tuple[str, int, int, str]] = {
    "targets": ("DAILY_ROLLOUT_TARGETS", 1, 50, "每轮投放几个频道"),
    "per": ("DAILY_ROLLOUT_PER", 1, 5, "每个频道每轮发几条"),
    "limit": ("PUBLISH_DAILY_LIMIT", 1, 20, "每个频道每天最多几条"),
    "join_limit": ("DAILY_JOIN_LIMIT", 0, 50, "每天最多加入几个新频道"),
}

_TIME_RE = re.compile(r"<StartBoundary>([^<]+)</StartBoundary>")


class PlanError(ValueError):
    """参数不合法 / 没法写配置。给人话，直接显示在界面上。"""


# ---------- run.log 的写端 ----------
#
# 以前这两行是 `tools/daily.bat` 用 powershell `>>` 重定向写的。A 方案（计划任务
# 直接跑 exe `--daily`）之后没有 bat 了，得由程序自己写 —— 而**读端正则**
# （`webui/data.rounds` 的 `===== run at ... =====` 和 `=== [阶段] ===`）
# 早就定死了格式，所以这里必须逐字对齐：多一个空格，面板上那一轮就消失了。

def log_path() -> Path:
    """轮次日志路径 —— 直接复用读端那一个出口，不另算一遍。"""
    return D.log_path()


def round_header(now: datetime | None = None) -> str:
    """一轮的开头：`===== run at 2026-10-17 21:00:03 =====`。"""
    now = now or datetime.now()
    return f"===== run at {now:%Y-%m-%d %H:%M:%S} =====\n"


def round_footer(code: int = 0) -> str:
    """一轮的结尾：`exit=0`（任务计划程序的结果码只说明进程怎么退出，
    真正说明这轮干了什么的是 run.log 里的这几行）。"""
    return f"exit={int(code)}\n"


# ---------- 计划任务 ----------

def times_from_xml(text: str) -> list[str]:
    """从任务 XML 里抠出所有时间点（`HH:MM`，去重并排序）。

    ⚠️ **XML 里存的是 UTC**（`2026-10-15T16:00:00Z`），而用户看到的是本地时间。
    这个坑踩过：直接截第 12~16 个字符，会把 00:00 显示成 16:00（整整差 8 小时），
    面板和实际跑的时间全对不上。所以必须解析成带时区的 datetime 再 `astimezone()`。

    空值 / `0001-01-01`（未设置的登录、时间触发器等）一律跳过。
    """
    out: set[str] = set()
    for m in _TIME_RE.finditer(text):
        v = m.group(1).strip()
        if len(v) < 16 or v[10] not in "T ":
            continue
        try:
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            continue
        if dt.year <= 1:            # 0001-01-01 = 没设过
            continue
        if dt.tzinfo is not None:
            dt = dt.astimezone()    # UTC → 本机时区
        out.add(dt.strftime("%H:%M"))
    return sorted(out)


def next_run(times: list[str], now: datetime | None = None) -> dict[str, Any]:
    """下一个触发点。今天没有就落到明天第一个。"""
    now = now or datetime.now()
    for t in times:
        cand = now.replace(hour=int(t[:2]), minute=int(t[3:]), second=0, microsecond=0)
        if cand > now:
            return {"at": t, "today": True,
                    "in_min": int((cand - now).total_seconds() // 60)}
    if times:
        cand = (now + timedelta(days=1)).replace(
            hour=int(times[0][:2]), minute=int(times[0][3:]), second=0, microsecond=0)
        return {"at": times[0], "today": False,
                "in_min": int((cand - now).total_seconds() // 60)}
    return {"at": "", "today": False, "in_min": 0}


def schedule(now: datetime | None = None) -> dict[str, Any]:
    """计划任务的真实现状。读不到就如实说，不猜。"""
    times: list[str] = []
    note = ""
    try:
        times = times_from_xml(TASK_XML.read_bytes().decode("utf-16", errors="replace"))
        if not times:
            note = f"任务 {TASK_NAME} 里没有时间触发器"
    except FileNotFoundError:
        note = (f"没找到计划任务 {TASK_NAME} —— 可能没装过，或者被删了。"
                f"装了才有自动发帖，界面里的「手动跑一轮」仍然能用。")
    except Exception as exc:  # noqa: BLE001 —— 读不到不该让整个面板崩掉
        note = f"读不到计划任务（{type(exc).__name__}）"

    return {
        "task": TASK_NAME,
        "installed": bool(times),
        "times": times,
        "rounds": len(times),
        "next": next_run(times, now),
        "note": note,
    }


# ---------- 今日进度 ----------

def day_progress(limit_rounds: int = 40, now: datetime | None = None) -> dict[str, Any]:
    """今天计划里哪几轮跑过了、哪几轮还没到。

    「跑过」以 `run.log` 里的 `===== run at ... =====` 为准（任务计划程序里的
    结果码只说明进程怎么结束，不说明这一轮干成了什么）。
    """
    now = now or datetime.now()
    today = now.strftime("%Y-%m-%d")
    rounds = [r for r in D.rounds(limit_rounds) if r.get("date") == today]
    rounds.reverse()          # `D.rounds` 是最近在前，这里要时间正序
    done = [r["started_at"][11:16] for r in rounds]

    sched = schedule(now)
    planned: list[dict[str, Any]] = []
    for t in sched["times"]:
        item: dict[str, Any] = {"time": t, "ran": t in done, "state": ""}
        if t in done:
            r = rounds[done.index(t)]
            item["ok"] = r["ok"]
            item["rate_limited"] = r["rate_limited"]
            item["blocked"] = r["blocked"]
            item["not_joined"] = r["not_joined"]
            # 正常一轮的最后一个阶段是「存活巡检」；没走到它就说明被中断了
            # （关窗口 / 被杀 / 崩了）。别用"有没有投放段"判断 —— 死在投放里的
            # 恰恰有投放段，那样会把中断的轮次算成跑完了。
            item["state"] = "done" if "存活巡检" in r["stages_seen"] else "cut"

        elif t > now.strftime("%H:%M"):
            item["state"] = "later"
        else:
            item["state"] = "missed"
        planned.append(item)

    extra = [t for t in done if t not in sched["times"]]
    return {
        "date": today,
        "planned": planned,
        "ran": len(rounds),
        "planned_count": len(sched["times"]),
        "extra": extra,       # 手动补跑 / 不在计划表里的轮次
        "ok": sum(r["ok"] for r in rounds),
        "rounds": [
            {"at": r["started_at"][11:16], "ok": r["ok"],
             "rate_limited": r["rate_limited"], "blocked": r["blocked"],
             "not_joined": r["not_joined"], "retired": r["retired"],
             "stages": r["stages_seen"]}
            for r in rounds
        ],
    }


# ---------- 参数 ----------

def params() -> dict[str, Any]:
    """界面上的四个数（读的是当前进程里的配置，和实际投放用的是同一份）。"""
    c = load_config()
    cur = {
        "targets": c.daily.rollout_targets,
        "per": c.daily.rollout_per,
        "limit": c.publish.daily_limit,
        "join_limit": c.daily.join_limit,
    }
    return {
        "values": cur,
        "bounds": {k: [lo, hi] for k, (_env, lo, hi, _d) in SPEC.items()},
        "labels": {k: d for k, (_env, _lo, _hi, d) in SPEC.items()},
    }


def set_params(changes: dict[str, Any]) -> dict[str, Any]:
    """改参数：写 `.env` **并且**写进 `os.environ`。

    ⚠️ 只写 `.env` 不写 `os.environ` 的话，本进程里 `load_config()` 读到的还是旧值
    （`load_dotenv` 不覆盖已存在的环境变量）—— 界面上"保存成功"、实际下一轮还用旧数。
    所以两个都要改；下一轮由计划任务新起的进程再读 `.env`，也就跟上了。
    """
    updates: dict[str, str] = {}
    for key, raw in (changes or {}).items():
        if key not in SPEC:
            continue
        env_key, lo, hi, label = SPEC[key]
        try:
            val = int(str(raw).strip())
        except (TypeError, ValueError) as exc:
            raise PlanError(f"{label}要填整数，收到的是「{raw}」") from exc
        if not lo <= val <= hi:
            raise PlanError(f"{label}要在 {lo}~{hi} 之间（收到 {val}）")
        updates[env_key] = str(val)

    if not updates:
        raise PlanError("没有要改的项")

    path = Path(D.app_root()) / ".env"
    if not path.is_file():
        raise PlanError(f"找不到 {path} —— 没有配置文件，先把软件跑一次让它自举出来")
    try:
        envfile.update_values(path, updates)
    except Exception as exc:  # noqa: BLE001
        raise PlanError(f"写 .env 失败：{exc}") from exc

    for k, v in updates.items():
        os.environ[k] = v
    return params()


def summary() -> dict[str, Any]:
    """一次给全：计划 + 今日进度 + 参数（界面一个请求就能画完）。"""
    return {
        "schedule": schedule(),
        "progress": day_progress(),
        "params": params(),
        # 计划任务换了之后要重启软件才用得上新配置的，是"每轮怎么跑"以外的东西；
        # 这里改的都是环境变量，当前进程已同步，所以不需要重启 —— 但仍然告诉前端平台。
        "platform": sys.platform,
    }
