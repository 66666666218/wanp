# -*- coding: utf-8 -*-
"""跑全量测试的解释器守卫 —— 防止"少测一大片还显示 passed"的假绿。

2026-11-24 实测：WorkBuddy 内置 python 只有 pytest，没有 sqlalchemy/cv2/
captcha-recognizer，拿它跑全量会静默漏掉数据库与模型相关用例。本用例在
那种解释器上**直接红**，并给出正确命令；系统 Python 上绿。
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def test_full_suite_interpreter_is_complete():
    required = ("sqlalchemy", "fastapi", "cv2", "numpy", "captcha_recognizer")
    missing = [m for m in required if importlib.util.find_spec(m) is None]
    assert not missing, (
        f"当前解释器缺 {missing}，跑全量会静默漏测（假绿）。"
        r'请用系统 Python：env -u PYTHONPATH "C:\Program Files\Python313\python.exe" '
        "-X utf8 -m pytest -q"
    )
