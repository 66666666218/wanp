# -*- coding: utf-8 -*-
"""9006 服务看门狗(2026-11-06)。

背景:从工具/终端会话里启动的服务进程,会在会话回收时被连带清杀
(2026-11-06 一小时内三次掉线,日志无任何报错 = 不是崩溃是外部 kill)。
治本:Windows 计划任务(Matrix9006Watchdog)每 5 分钟跑一次本脚本 ——
任务由 Task Scheduler 服务拉起,天然脱离会话进程树;服务由此路径启动后
不再依赖任何会话存活。

逻辑:9006 没有监听 → 以 DETACHED_PROCESS 分离式启动服务(脱离本进程
树,本脚本退出后子进程照活);有监听 → 静默退出。
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYTHON = Path(r"C:\Program Files\Python313\python.exe")
PORT = 9006

#: CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS —— 双保险:不跟随本进程
#: 的控制台/作业,本脚本退出后服务照活
DETACHED = 0x00000008 | 0x00000200


def port_alive(port: int, timeout: float = 2.0) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sk:
        sk.settimeout(timeout)
        return sk.connect_ex(("127.0.0.1", port)) == 0


def recently_started(ttl: float = 90.0) -> bool:
    """90 秒内有别的拉起动作(控制台受控重启)→ 本轮跳过。

    ★ 2026-12-01 实证:控制台重启时,helper 拉起新服务要十几秒才绑定端口,
      看门狗的 5 分钟巡检正好撞进这个空窗 → 又拉一个进程抢同一个端口,
      helper 拉的那个绑定失败退出。两者写同一个标记文件,谁先拉起都通知
      对方,就不会重复。这里内联读、不 import app(看门狗要保持独立轻量)。
    """
    flag = ROOT / "logs" / "service_starting.flag"
    try:
        return (time.time() - float(flag.read_text(
            encoding="utf-8").strip())) < ttl
    except (OSError, ValueError):
        return False


def main(force: bool = False) -> int:
    # ★ 2026-11-24 加固:计划任务环境目前是干净的,但 11-24 09:48 那次
    #   "解释器启动注入 shim 拒启"证明只要 PYTHONPATH 被污染,授权模块会
    #   直接拒启、服务全挂。守护进程必须在拉起子进程**之前**自己清干净,
    #   不能指望任务调度器的环境永远干净(同样适用于手工跑本脚本)。
    os.environ.pop("PYTHONPATH", None)
    if port_alive(PORT):
        return 0                     # 服务健康,无事可做
    if recently_started() and not force:
        # 控制台刚发起受控重启,新进程正在启动中 —— 本轮让路,别抢端口
        print("看门狗:90s 内已有拉起动作,跳过本轮(等新服务绑定端口)")
        return 0
    if not PYTHON.exists():
        print(f"python 不存在: {PYTHON}", file=sys.stderr)
        return 1
    # ★ 2026-11-20:stdout/stderr 以前是 DEVNULL —— **启动失败一点痕迹都没有**。
    #   实证:11-20 上午 09:37/09:42/09:52、11:02/11:07/11:12、12:02/12:07
    #   每隔 5 分钟就有一轮 "Scheduler started",说明端口一直没起来,而
    #   uvicorn 的绑定错误(端口占用/启动异常)全被丢掉了,日志里只剩
    #   "又启动了一次"。改成追加写文件:每次启动的进程号、uvicorn 的错误、
    #   启动耗时都留痕。文件不轮转 —— 单次几 KB,一天最多几 MB。
    log_dir = ROOT / "logs"
    log_dir.mkdir(exist_ok=True)
    (log_dir / "service_starting.flag").write_text(
        str(time.time()), encoding="utf-8")   # 与控制台重启共用同一把锁
    out_f = open(log_dir / "watchdog_service.out", "a", encoding="utf-8")
    err_f = open(log_dir / "watchdog_service.err", "a", encoding="utf-8")
    out_f.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} 拉起服务 =====\n")
    out_f.flush()
    proc = subprocess.Popen(
        [str(PYTHON), "-X", "utf8", "-m", "app.main", "--all"],
        cwd=str(ROOT),
        creationflags=DETACHED,
        stdout=out_f,
        stderr=err_f,
        stdin=subprocess.DEVNULL,
    )
    # 给 15s 起步时间,探一次活并记录结果(探不到也不杀 —— 刚启动慢是常态)
    time.sleep(15)
    ok = port_alive(PORT)
    note = f"看门狗拉起服务 pid={proc.pid}, 15s 后探活: {'OK' if ok else '未就绪(下次巡检再确认)'}"
    print(note)
    out_f.write(note + "\n")
    out_f.close()
    err_f.close()
    return 0


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="9006 看门狗")
    ap.add_argument("--force", action="store_true",
                    help="忽略启动标记的让路逻辑(控制台受控重启专用)")
    raise SystemExit(main(force=ap.parse_args().force))
