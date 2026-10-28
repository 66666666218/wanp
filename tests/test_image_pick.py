"""本地图片处理 / 上传 CDN / 借正文图（全离线）。"""
from __future__ import annotations

import io
import json

import pytest

from publishers import mp_draft
from publishers.mp_session import MPAccount


class Resp:
    status_code = 200

    def __init__(self, data):
        self.text = json.dumps(data, ensure_ascii=False)


class FakeSession:
    def __init__(self, data):
        self.data = data
        self.calls = []

    def post(self, url, params=None, files=None, timeout=None, headers=None, **kw):
        self.calls.append({"url": url, "params": params, "files": files})
        return Resp(self.data)


def _img(w=900, h=500, color=(240, 240, 240)):
    from PIL import Image
    return Image.new("RGB", (w, h), color)


def test_upload_cdn_image_returns_url(monkeypatch):
    fake = FakeSession({"errcode": 0, "url": "https://mmbiz.qlogo.cn/x/0?wx_fmt=jpeg"})
    monkeypatch.setattr(mp_draft, "session_from", lambda a: fake)
    acct = MPAccount(token="t", bizuin="1")
    r = mp_draft.upload_cdn_image(acct, b"jpegdata", "img.jpg")
    assert r.ok and r.media_id.startswith("https://")
    assert fake.calls[0]["params"]["t"] == "ajax-editor-upload-img"
    assert "upfile" in fake.calls[0]["files"]


def test_upload_cdn_image_rejects_non_url(monkeypatch):
    fake = FakeSession({"errcode": 0, "url": ""})
    monkeypatch.setattr(mp_draft, "session_from", lambda a: fake)
    r = mp_draft.upload_cdn_image(MPAccount(token="t", bizuin="1"), b"x")
    assert not r.ok


def test_center_crop_to_235():
    from pipeline import image_pick
    img = _img(1000, 1000)
    out = image_pick.center_crop_ratio(img, 2.35)
    assert abs(out.width / out.height - 2.35) < 0.03


def test_qr_filter():
    from pipeline import image_pick
    assert image_pick.is_probably_qr(_img(300, 300)) is True
    assert image_pick.is_probably_qr(_img(900, 500)) is False
    assert image_pick.is_probably_qr(_img(900, 500), "https://x/qrcode.png") is True


def test_crop_watermark_keeps_center():
    from pipeline import image_pick
    img = _img(1000, 700)
    out = image_pick.crop_watermark(img)
    assert out.height < img.height
    assert out.width <= img.width


def test_to_jpeg_returns_bytes():
    from pipeline import image_pick
    data = image_pick.to_jpeg(_img(2000, 1000))
    assert data[:2] == b"\xff\xd8"   # JPEG 头
    assert len(data) > 1000


def test_borrow_body_images_uploads_cropped(monkeypatch):
    from pipeline import image_pick, cover_pick
    from sources import mp_fetcher

    monkeypatch.setattr(cover_pick, "candidates", lambda cd, **k: [
        cover_pick.CoverPick(source_article_id=2, source_title="同资源",
                             source_url="https://mp.weixin.qq.com/s/x")])
    art = mp_fetcher.Article(images=["https://mmbiz.qpic.cn/x/1.jpg"],
                             cover="https://mmbiz.qpic.cn/x/cover.jpg")
    monkeypatch.setattr(mp_fetcher, "fetch_article", lambda u: art)
    monkeypatch.setattr(image_pick, "download_image",
                        lambda u, **k: _png_bytes(800, 500))
    monkeypatch.setattr(image_pick, "_upload",
                        lambda acct, img, key, cache: "https://cdn/body.jpg")
    acct = MPAccount(token="t", bizuin="1")
    from sources.redian_source import Candidate
    cd = Candidate(article_id=1, title="标题", url="", author="", content="",
                   publish_at="", pan_urls=[], my_pan_urls=[], res_key="k")
    got = image_pick.borrow_body_images(acct, cd, limit=2)
    assert got == ["https://cdn/body.jpg"]


def _png_bytes(w, h):
    buf = io.BytesIO()
    _img(w, h).save(buf, "PNG")
    return buf.getvalue()
