# -*- coding: utf-8 -*-
"""绿色版入口：把程序目录塞进 sys.path 再跑 app.main。

★ 为什么需要它：绿色包用的是 Python **embeddable**，目录里有 python313._pth
  时解释器进入 isolated 模式 —— cwd 和 PYTHONPATH 都不进 sys.path，
  直接 `python -m app.main` 会报 No module named 'app'。
  这里手工插一次路径，行为与普通安装版一致。
"""
import os
import runpy
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

runpy.run_module("app.main", run_name="__main__")
