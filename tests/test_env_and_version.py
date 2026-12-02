# -*- coding: utf-8 -*-
"""版本字段与启动环境加固的静态回归（2026-11-24 §5.5）。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def test_health_build_is_current():
    from app.version import APP_BUILD

    # 允许之后再往前更新，但不许回退到 11-20 那个过期值
    assert APP_BUILD >= "2026-11-24", APP_BUILD


def test_service_task_clears_pythonpath_before_python():
    text = (ROOT / "tools" / "service_task.cmd").read_text(encoding="utf-8")
    clean_at = text.find("set PYTHONPATH=")
    run_at = text.find("python.exe")
    assert clean_at >= 0
    assert clean_at < run_at, "必须在起服务之前清，否则授权模块仍会拒启"


def test_env_autonomy_defined_once():
    keys = [ln.strip() for ln in (ROOT / ".env").read_text(encoding="utf-8").splitlines()
            if ln.startswith("AGENT_AUTONOMY=")]
    assert keys == ["AGENT_AUTONOMY=L2"], keys
