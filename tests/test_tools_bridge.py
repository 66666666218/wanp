# -*- coding: utf-8 -*-
"""app/tools 边界收口回归（纯导入与静态检查，不碰账号/DB）。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.infra import tools_bridge  # noqa: E402


def test_bridge_reexports_the_original_symbol():
    # 必须是同一个类对象，不能是包装/复制，否则 except 抓不到
    from tools import tieba_publish, zhihu_draft

    assert tools_bridge.EmptyContentError is tieba_publish.EmptyContentError
    assert tools_bridge.publish_thread_sync is tieba_publish.publish_thread_sync
    assert tools_bridge.sign is zhihu_draft.sign
    assert tools_bridge.answer_sync is zhihu_draft.answer_sync


def test_unregistered_symbol_is_rejected():
    with pytest.raises(AttributeError, match="未登记"):
        _ = tools_bridge.some_random_name


def test_no_scattered_tools_imports_in_production():
    # 唯一允许出现 from tools.* 的地方就是桥本身（它的说明文字里）
    bad = []
    for p in (ROOT / "app").rglob("*.py"):
        if p.name == "tools_bridge.py":
            continue
        text = p.read_text(encoding="utf-8")
        if "from tools." in text or "import tools." in text:
            bad.append(str(p.relative_to(ROOT)))
    assert bad == [], bad


def test_api_uses_single_platform_app(monkeypatch):
    import uvicorn

    from app import main, platform

    seen = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.append(app))
    # run_api 内部是局部 import，patch 定义处才生效
    monkeypatch.setattr("config.settings.get_settings", lambda: type(
        "S", (), {"web_host": "127.0.0.1", "web_port": 9006,
                  "log_level": "info"})())
    main.run_api()
    assert seen and seen[0] is platform.app
