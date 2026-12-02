# -*- coding: utf-8 -*-
"""入口。

    python -m app.main --api          # 只起 Web
    python -m app.main --scheduler    # 只起调度
    python -m app.main --all          # 两个都起(默认)
    python -m app.main --initdb       # 只建表
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def run_api() -> None:
    import uvicorn

    from app import logs
    from app.platform import app
    from config.settings import get_settings

    logs.setup_logging()      # ★ 幂等:落盘 + 控制台,重复调用不叠 handler
    st = get_settings()
    # ★ 用 platform 的模块级单例，不要再 create_app()：
    #   原写法 import 时建一个、这里再建一个，两个 app 各有自己的 startup
    #   钩子与路由表（2026-11-24 审计 §7 末尾）。`--all` 下调度与 Web 同进程，
    #   重复实例只会让"哪个 app 真在跑"变得不可判定。
    uvicorn.run(app, host=st.web_host, port=st.web_port,
                log_level=st.log_level.lower())


def run_scheduler(blocking: bool = True):
    """守护进程。★ 每个作业跑完落 `job_heartbeats` —— "该来没来"本身就是信号。

    `blocking=False` 时返回 scheduler 对象(给 `--all` 在同一进程里起两个用)。
    """
    from apscheduler.schedulers.background import BackgroundScheduler
    from apscheduler.schedulers.blocking import BlockingScheduler

    from app import logs
    from app.services import scheduler as sch

    logs.setup_logging()      # ★ 守护进程的日志必须落盘,stdout 滚过去就没了
    cls = BlockingScheduler if blocking else BackgroundScheduler
    sched = cls(timezone="Asia/Shanghai")
    sch.register(sched)
    print("[scheduler] 已启动,作业:", [j.id for j in sched.get_jobs()])
    if blocking:
        try:
            sched.start()
        except (KeyboardInterrupt, SystemExit):
            print("\n[scheduler] 已停止")
        return None
    sched.start()
    return sched


def run_all() -> None:
    """★ `--all`:同一进程里跑调度 + Web。

    分两个进程也行,但那样两边各持有自己的熔断单例 —— 一边熔断了另一边不知道,
    风控就漏了。放一个进程里才是"一个大脑"。

    ★ 续费模式下**只起 Web**:授权都失效了还在排期发帖,是自相矛盾的;
      而且那时候客户要的是买卡,不是继续发。
    """
    from app.infra.license import current_mode

    if current_mode() != "full":
        print("[授权] 续费模式:不启动调度器,只启动控制台(可自助购买/续费)。")
        run_api()
        return
    sched = run_scheduler(blocking=False)
    try:
        run_api()
    finally:
        if sched is not None:
            sched.shutdown(wait=False)


def main() -> int:
    from app import logs

    logs.setup_logging()      # ★ 最先做:后面的 print/日志才有落盘
    # ★ 卡密授权闸(2026-10-31):`LICENSE_REQUIRED=1` 时启动前验卡,
    #   不过直接退出;通过后挂上每小时心跳线程(远程禁用→退出)。
    #   自用(`LICENSE_REQUIRED` 未设)这行是无操作,零开销。
    from app.infra.license import guard
    guard()
    ap = argparse.ArgumentParser(description="网盘资源矩阵系统")
    ap.add_argument("--api", action="store_true")
    ap.add_argument("--scheduler", action="store_true")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--initdb", action="store_true")
    args = ap.parse_args()

    if args.initdb:
        from app.db.database import init_db

        p = init_db()
        print(f"[initdb] 已建表:{p}")
        return 0

    if args.scheduler:
        from app.infra.license import current_mode

        if current_mode() != "full":
            # 单独起调度器(比如计划任务只跑 --scheduler)也必须拦:
            # 续费模式下它一启动就会继续采集/发帖,比不启动更糟。
            print("[授权] 续费模式:调度器不启动,请先续费激活。")
            return 0
        run_scheduler()
        return 0
    if args.all:
        run_all()
        return 0
    if args.api:
        run_api()
        return 0
    run_api()
    return 0


if __name__ == "__main__":
    sys.exit(main())
