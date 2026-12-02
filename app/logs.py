# -*- coding: utf-8 -*-
"""日志落盘(RotatingFileHandler)。

## 为什么需要它
调度器是**守护进程**:跑几天几夜,stdout 早滚没影了。出问题时
"昨天下午那个告警"只存在于某个已经翻过去的终端缓冲里 = 没发生过。
告警服务把事件落进了 `alerts` 表,但**过程日志**(门禁为什么拦、
哪条帖子什么时候死的、LLM 归因的原文)也得有地方可查。

## 三条纪律
1. **幂等**:`--all` 模式下 API 和调度都经过 `main()`,重复调用不能叠 handler
   (叠了就是同一行日志打两遍,文件还双倍涨)
2. **控制台不丢**:前台跑 `--all` 时人要看屏幕,落盘是附加不是替换
3. **UTF-8**:日志里全是中文(告警文案、目标位 key),Windows 默认 gbk 会
   在 emoji / 特殊字符上直接抛异常把进程搞崩
"""
from __future__ import annotations

import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

#: 项目根目录(本文件在 app/ 下,退一级)
_ROOT = Path(__file__).resolve().parent.parent
#: 日志目录 / 文件。logs/ 已在 .gitignore 里
LOG_DIR = _ROOT / "logs"
LOG_FILE = LOG_DIR / "matrix.log"

#: 单文件 5MB × 3 个轮转 ≈ 15MB 上限,够跑一个月的过程日志
_MAX_BYTES = 5 * 1024 * 1024
_BACKUPS = 3

_FMT = "%(asctime)s %(levelname)-7s %(name)s | %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S"

#: 幂等护栏:同一个进程里只配一次
_DONE = False

#: ★ 2026-11-27:测试隔离开关。pytest 环境下所有测试共用 root logger,
#:   而 root 上挂着指向生产 logs/matrix.log 的 RotatingFileHandler ——
#:   测试里的假告警(`account_unhuman/1`「小满上岸笔记」+ `a/b` 这种假 uid)
#:   就一起写进了生产日志,把真告警淹掉(实测一秒 136 条)。
#:   `tests/conftest.py` 在收集前设 `MATRIX_LOG_NO_FILE=1`,这里就不挂文件
#:   handler;控制台照常,不影响测试断言。脚本模式(smoke.py / CLI)不设这个
#:   变量,落盘行为完全不变 —— smoke 那条"日志真实落盘"检查仍成立。
_NO_FILE_ENV = "MATRIX_LOG_NO_FILE"


def _file_log_disabled() -> bool:
    return os.environ.get(_NO_FILE_ENV, "").strip().lower() in ("1", "true", "yes")


def setup_logging(level: str | None = None) -> Path:
    """配置根 logger:控制台 + 轮转文件。返回日志文件路径。

    ★ 在 `main()` 最前面调用一次即可;任何模块 import 时也会自动兜底
      (见文件末尾),脚本模式(`python tools/doctor.py`)不会丢日志。
    ★ `MATRIX_LOG_NO_FILE=1` 时只配控制台,不碰生产日志文件(测试专用)。
    """
    global _DONE
    root = logging.getLogger()
    if not root.handlers:
        # 控制台:stdout(和 vendor._default_logging 同一目的地,不重复加)
        console = logging.StreamHandler(sys.stdout)
        console.setFormatter(logging.Formatter(_FMT, _DATEFMT))
        root.addHandler(console)

    lvl = _level_of(level)
    root.setLevel(lvl)

    if _file_log_disabled():
        # 测试模式:清掉可能已存在的旧文件 handler(同进程先跑过落盘路径),
        # 保证哪怕 handler 被别处挂上也不会污染生产日志。
        for h in list(root.handlers):
            if isinstance(h, RotatingFileHandler) and h.baseFilename == str(LOG_FILE):
                root.removeHandler(h)
                h.close()
        return LOG_FILE

    if not _DONE:
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            fh = RotatingFileHandler(LOG_FILE, maxBytes=_MAX_BYTES,
                                     backupCount=_BACKUPS, encoding="utf-8")
            fh.setFormatter(logging.Formatter(_FMT, _DATEFMT))
            fh.setLevel(lvl)
            root.addHandler(fh)
            _DONE = True
            logging.getLogger(__name__).info(
                "日志已落盘:%s(单文件 %dMB × %d 轮转)",
                LOG_FILE, _MAX_BYTES // 1024 // 1024, _BACKUPS)
        except OSError as exc:
            # ★ 落盘失败不许把进程搞崩 —— 日志系统挂了的正确行为是
            #   退回纯控制台,不是跟着业务一起死
            logging.getLogger(__name__).warning(
                "日志文件创建失败(%s),退回纯控制台输出", exc)
    return LOG_FILE


def _level_of(level: str | None) -> int:
    """设置里的 log_level("INFO"/"DEBUG"...) → logging 级。认不出的退回 INFO。"""
    from config.settings import get_settings

    name = (level or get_settings().log_level or "INFO").upper()
    return getattr(logging, name, logging.INFO)


#: import 即兜底:任何入口(api / scheduler / tools 脚本)只要 import 了
#: app.logs 就有落盘。main() 会再显式调一次(幂等,不会叠 handler)。
try:
    setup_logging()
except Exception:  # noqa: BLE001 - 日志初始化失败不能阻止 import
    pass
