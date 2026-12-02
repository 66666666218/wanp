# -*- coding: utf-8 -*-
"""控制台「重启服务」的受控执行器(2026-12-01)。

## 为什么只有"kill"这一步由 helper 做,拉起交给看门狗
一个 HTTP 请求里 kill 当前进程,响应就发不出去,前端只看到"网络错误"。
所以 API 拉起一个脱离进程树的 helper,让它在响应发出后延迟 kill 旧进程。

**拉起新服务完全交给已有的 Windows 计划任务 Matrix9006Watchdog** —— 它每
5 分钟由 Task Scheduler 拉起,脱离会话进程树,已稳定运行数月。

★ 2026-12-01 四次实证:helper 自己 spawn 服务(无论直接 Popen `-m app.main`、
  调 watchdog 脚本、还是 schtasks/Start-ScheduledTask 触发计划任务)都失败 ——
  从会话内 DETACHED helper 派生的进程活不住,schtasks 还撞 WinError 5。
  唯一可靠的是**等已有的看门狗下一轮巡检**:实测停服后 100 秒自动恢复。
  "让系统的长驻守护接管"比"在请求进程树里再造一个守护"可靠得多。

## 环境纪律
PYTHONPATH 必须清掉:2026-11-24 曾因注入 shim 被污染导致授权模块拒启。
"""
from __future__ import annotations

import argparse
import os
import socket
import subprocess
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
PYTHON = Path(r"C:\Program Files\Python313\python.exe")
PORT = 9006

#: CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS —— 不跟随父进程的控制台/作业
DETACHED = 0x00000008 | 0x00000200

LOG_DIR = ROOT / "logs"


def port_alive(port: int = PORT, timeout: float = 1.0) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sk:
        sk.settimeout(timeout)
        return sk.connect_ex(("127.0.0.1", port)) == 0


def clean_env() -> dict:
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    return env


def _open_log(name: str):
    LOG_DIR.mkdir(exist_ok=True)
    return open(LOG_DIR / name, "a", encoding="utf-8")


def spawn_helper(old_pid: int) -> dict:
    """从 API 进程调用:拉起 helper 后立即返回,不等待重启完成。"""
    if not PYTHON.exists():
        raise RuntimeError(f"找不到 Python 解释器: {PYTHON}")
    f = _open_log("restart_helper.log")
    try:
        f.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} "
                f"请求重启(旧 PID={old_pid}) =====\n")
        f.flush()
        proc = subprocess.Popen(
            [str(PYTHON), "-X", "utf8", "-m", "app.infra.service_restart",
             "--old-pid", str(old_pid)],
            cwd=str(ROOT),
            creationflags=DETACHED,
            # helper 内部自己写 restart_helper.log,stdout 不再指向同一文件
            # (两个句柄各维护偏移会写出重复/截断行,2026-12-01 实证)。
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            env=clean_env(),
        )
        return {"ok": True, "helper_pid": proc.pid, "old_pid": old_pid,
                "message": "重启已启动,看门狗将在数分钟内自动拉起服务"}
    finally:
        f.close()


def apply_restart(old_pid: int, wait: float = 1.5) -> dict:
    """helper 主体:延迟 → 终止旧进程 → 等看门狗接管。

    不 spawn 任何服务进程 —— 交给 Matrix9006Watchdog 计划任务(见模块说明)。
    """
    log = _open_log("restart_helper.log")
    try:
        time.sleep(wait)          # 给 HTTP 响应写完的时间
        if old_pid and old_pid > 0:
            try:
                os.kill(old_pid, 15)   # Windows 上 SIGTERM = TerminateProcess
                log.write(f"已终止旧进程 PID={old_pid}\n")
            except (ProcessLookupError, PermissionError, OSError) as exc:
                log.write(f"终止旧进程 PID={old_pid} 失败(可能已退出):{exc}\n")
        else:
            log.write("无效旧 PID,跳过 kill\n")
        log.write("已交由看门狗(Matrix9006Watchdog)下次巡检拉起服务\n")
        log.flush()
        return {"ok": True}
    finally:
        log.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="9006 受控重启 helper")
    ap.add_argument("--old-pid", type=int, required=True)
    args = ap.parse_args(argv)
    apply_restart(args.old_pid)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
