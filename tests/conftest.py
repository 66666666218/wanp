# -*- coding: utf-8 -*-
"""pytest 全局隔离(2026-11-27)。

★ 背景:项目此前**没有** conftest.py,而 `app/logs.py` 在 import 时就把一个
  `RotatingFileHandler` 挂到 **root logger**,指向生产 `logs/matrix.log`。
  所有测试的 logger 都向 root 传播 ⇒ 跑一遍全量测试,假告警
  (`account_unhuman/1`「小满上岸笔记」、`a/b`/`zzz-nobody` 这些假 uid、`甲`
  发的假帖)就混进生产日志,一秒刷 136 条,把真告警淹掉。

★ 这里用**模块级代码**而不是 autouse fixture:logger handler 是 import 时挂的,
  fixture 执行太晚。conftest.py 是 pytest 最早加载的文件,此时设环境变量
  `MATRIX_LOG_NO_FILE=1`,`app.logs.setup_logging()` 就只配控制台不落盘。

★ 只隔离日志,**不碰 DATABASE_URL**:大部分测试自带内存库;强行改全局
  DATABASE_URL 会踩 `config.settings` 单例(先 import 的一方锁定配置),
  反而把 `test_plan_targets.py` 的 `drop_all` 指到生产库 —— 那才是真删库。
  直连生产库的 `test_posts_metric_api.py` 单独改成内存库。
"""
import os

os.environ["MATRIX_LOG_NO_FILE"] = "1"
