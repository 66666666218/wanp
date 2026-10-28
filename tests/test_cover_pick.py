"""借封面: 优先级与封面提取。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline import cover_pick as cp  # noqa: E402
from sources.redian_source import Candidate  # noqa: E402


def _cd() -> Candidate:
    return Candidate(article_id=1, title="2026工作计划Excel模板", url="",
                     author="", content="", publish_at="",
                     pan_urls=[], my_pan_urls=[])


def test_best_cover_prefers_same_resource(monkeypatch):
    cp.clear_cache()
    cands = [
        cp.CoverPick(source_article_id=10, read_num=0, same_resource=False, sim=0.3),
        cp.CoverPick(source_article_id=11, read_num=5000, same_resource=True, sim=0.2),
    ]
    monkeypatch.setattr(cp, "candidates", lambda *a, **k: cands)
    monkeypatch.setattr(cp, "_urls_for", lambda ids: {10: "u10", 11: "u11"})
    monkeypatch.setattr(cp, "fetch_cover",
                        lambda u, **k: f"https://mmbiz.qpic.cn/{u}.jpg")
    got = cp.best_cover(_cd())
    assert got.source_article_id == 11
    assert got.same_resource is True
    assert got.url.endswith("u11.jpg")


def test_best_cover_prefers_high_read(monkeypatch):
    cp.clear_cache()
    cands = [
        cp.CoverPick(source_article_id=10, read_num=0, same_resource=False, sim=0.3),
        cp.CoverPick(source_article_id=11, read_num=800, same_resource=False, sim=0.2),
    ]
    monkeypatch.setattr(cp, "candidates", lambda *a, **k: cands)
    monkeypatch.setattr(cp, "_urls_for", lambda ids: {10: "u10", 11: "u11"})
    monkeypatch.setattr(cp, "fetch_cover",
                        lambda u, **k: f"https://mmbiz.qpic.cn/{u}.jpg")
    got = cp.best_cover(_cd(), min_read=100)
    assert got.source_article_id == 11
    assert "阅读 800" in got.note


def test_best_cover_falls_back_to_category(monkeypatch):
    cp.clear_cache()
    monkeypatch.setattr(cp, "candidates", lambda *a, **k: [])
    fake = cp.CoverPick(url="https://mmbiz.qpic.cn/x.jpg", read_num=500,
                        note="借自同类目高阅读文章 #7(阅读 500)")
    monkeypatch.setattr(cp, "_category_cover", lambda *a, **k: fake)
    got = cp.best_cover(_cd(), allow_category=True)
    assert got.ok
    assert "同类目" in got.note


def test_best_cover_returns_empty_when_no_candidates(monkeypatch):
    cp.clear_cache()
    monkeypatch.setattr(cp, "candidates", lambda *a, **k: [])
    got = cp.best_cover(_cd(), allow_category=False)
    assert got.ok is False


def test_extract_cover_from_msg_cdn_url():
    from sources.mp_fetcher import _extract_cover

    html = '<script>var msg_cdn_url = "https://mmbiz.qpic.cn/mmbiz_jpg/abc/0?wx_fmt=jpeg";</script>'
    assert _extract_cover(html).startswith("https://mmbiz.qpic.cn/")
    assert _extract_cover("<html>no cover</html>") == ""


def _row_with_html(tmp_path, html: str) -> dict:
    p = tmp_path / "v1_1.html"
    p.write_text(html, encoding="utf-8")
    return {"html_path": str(p), "article_id": 1, "src_title": "标题",
            "src_url": "", "src_author": "", "res_key": "", "my_links": ""}


def test_cover_for_task_prefers_stored_cover(tmp_path):
    """出稿时落库的封面优先 —— 投放不再从正文反推。"""
    row = _row_with_html(tmp_path, '<img src="https://mmbiz.qpic.cn/body.jpg">')
    row["cover_url"] = "https://mmbiz.qpic.cn/orig-cover.jpg"
    got = cp.cover_for_task(row)
    assert got.url == "https://mmbiz.qpic.cn/orig-cover.jpg"
    assert got.note == "出稿封面"


def test_cover_for_task_never_uses_body_image(tmp_path, monkeypatch):
    """正文首图可能是广告横幅/二维码/借来的图 —— 不能当封面。"""
    row = _row_with_html(
        tmp_path, '<img src="https://mmbiz.qpic.cn/qr-code.jpg">')
    monkeypatch.setattr(cp, "best_cover", lambda *a, **k: cp.CoverPick())
    monkeypatch.setattr(cp, "make_cover_file",
                        lambda title, subtitle="", key="": "/tmp/gen-cover.jpg")
    got = cp.cover_for_task(row)
    assert got.url == "/tmp/gen-cover.jpg"
    assert "qr-code" not in got.url


def test_cover_for_task_uses_local_generated_cover(tmp_path):
    """出稿时按标题生成的本地封面（<stem>_cover.jpg）优先于重新借图。"""
    row = _row_with_html(tmp_path, "<p>x</p>")
    (tmp_path / "v1_1_cover.jpg").write_bytes(b"\xff\xd8")
    got = cp.cover_for_task(row)
    assert got.url.endswith("v1_1_cover.jpg")
    assert got.note == "本地生成封面"


def test_cover_for_task_force_borrow_skips_local_cover(tmp_path, monkeypatch):
    row = _row_with_html(tmp_path, "<p>x</p>")
    (tmp_path / "v1_1_cover.jpg").write_bytes(b"\xff\xd8")
    monkeypatch.setattr(cp, "best_cover",
                        lambda cd, **k: cp.CoverPick(url="https://borrowed", note="借"))
    got = cp.cover_for_task(row, force_borrow=True)
    assert got.url == "https://borrowed"


def test_cover_for_task_never_borrows_across_category(tmp_path, monkeypatch):
    """跨类目兜底必须显式关闭：调用 best_cover 时传 allow_category=False。"""
    row = _row_with_html(tmp_path, "<p>x</p>")
    seen = {}

    def fake_best(cd, **kw):
        seen.update(kw)
        return cp.CoverPick()

    monkeypatch.setattr(cp, "best_cover", fake_best)
    monkeypatch.setattr(cp, "make_cover_file", lambda *a, **k: "")
    cp.cover_for_task(row)
    assert seen.get("allow_category") is False
