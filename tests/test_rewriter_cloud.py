"""云端模式下，主洗稿只发结构化参数，不再把完整 prompt 发出去。"""
from __future__ import annotations

from config.settings import settings
from core import cloud_license
from pipeline import rewriter


def test_rewrite_uses_cloud_structured_task(monkeypatch):
    monkeypatch.setattr(settings, "llm_via_license_server", True)
    seen: dict = {}

    def gen(payload, decision_token=""):
        seen.update(payload)
        seen["decision_token"] = decision_token
        return ('{"title":"云端标题","digest":"摘要","sections":[{"type":"paragraph","text":"正文"}]}',
                "deepseek-flash", 12)

    monkeypatch.setattr(cloud_license, "policy_check",
                        lambda *a, **k: ("allow", [], "policy-tok"))
    monkeypatch.setattr(cloud_license, "generate_rewrite", gen)
    out = rewriter.rewrite("原标题", "一段测试素材，长度不长。", {},
                           image_count=0, mode="expand", style="practical",
                           min_images=0, extra_instruction="附加要求")
    assert out.title == "云端标题"
    assert out.model == "deepseek-flash"
    assert seen["mode"] == "expand"
    assert seen["title"] == "原标题"
    assert seen["extra_instruction"] == "附加要求"
    assert seen["decision_token"] == "policy-tok"
    assert "content" in seen and "placeholders" in seen


def test_rewrite_blocks_on_cloud_deny(monkeypatch):
    monkeypatch.setattr(settings, "llm_via_license_server", True)
    monkeypatch.setattr(cloud_license, "policy_check",
                        lambda *a, **k: ("deny", ["影视/短剧红线"], ""))
    monkeypatch.setattr(cloud_license, "generate_rewrite",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应调用生成")))
    try:
        rewriter.rewrite("第3集", "正文", {}, image_count=0, mode="expand",
                         style="practical", min_images=0)
    except rewriter.RewriteError as exc:
        assert "影视/短剧红线" in str(exc)
    else:
        raise AssertionError("云端拒绝时没有抛错")
