"""原文章封面提取测试(全离线)。

背景: cookie(mp 后台)路线的图片上传端点 `/cgi-bin/uploadimg2img` 已 404
⇒ 本地生成的封面 jpg **传不上去** ⇒ 凡"原文无图"的稿投出去都是无封面草稿。

解法不是去修上传(那是微信侧的外部限制, 修不了), 而是换个来源:
mp 文章页里本来就有 `var msg_cdn_url`, 那是**现成的微信 CDN 外链**,
引用即可, 一步上传都不需要。

这组测试钉三件事:
  1. 能从真实形态的文章页 HTML 里抠出封面地址;
  2. **只认微信自家 CDN**(mmbiz/qpic 域) —— 站外图微信不一定收;
  3. 拿不到就返回空串, 绝不抛异常、不返回半个坏 URL。
"""
from __future__ import annotations

import pytest

from sources.mp_fetcher import _extract_cover


# ---------------------------------------------------------------- 能抠出来
def test_msg_cdn_url_double_quotes():
    html = ('<html><head><title>t</title></head><body>'
            '<script>var msg_cdn_url = "https://mmbiz.qpic.cn/mmbiz_jpg/abc123";</script>'
            '</body></html>')
    assert _extract_cover(html) == "https://mmbiz.qpic.cn/mmbiz_jpg/abc123"


def test_msg_cdn_url_single_quotes():
    html = "<script>var msg_cdn_url = 'https://mmbiz.qpic.cn/sz_mmbiz_jpg/xyz';</script>"
    assert _extract_cover(html) == "https://mmbiz.qpic.cn/sz_mmbiz_jpg/xyz"


def test_falls_back_to_og_image():
    """没有 msg_cdn_url 时退到 og:image。"""
    html = '<meta property="og:image" content="https://mmbiz.qpic.cn/mmbiz_png/og1" />'
    assert _extract_cover(html) == "https://mmbiz.qpic.cn/mmbiz_png/og1"


def test_unescapes_amp():
    """HTML 转义的 &amp; 必须还原 —— 否则拿到的 URL 是坏的, 且报错看不出原因。"""
    html = '<script>var msg_cdn_url = "https://mmbiz.qpic.cn/a?x=1&amp;y=2";</script>'
    assert _extract_cover(html) == "https://mmbiz.qpic.cn/a?x=1&y=2"


# ---------------------------------------------------------------- 只认微信 CDN
@pytest.mark.parametrize("url", [
    "https://example.com/pic.jpg",          # 站外图
    "https://img.some-cdn.cn/a.png",        # 非微信 CDN
    "",                                      # 空
])
def test_rejects_non_wechat_cdn(url):
    html = f'<script>var msg_cdn_url = "{url}";</script>'
    assert _extract_cover(html) == ""


# ---------------------------------------------------------------- 拿不到就空着, 不炸
@pytest.mark.parametrize("html", [
    "",
    "<html></html>",
    "<script>nothing here</script>",
])
def test_returns_empty_when_absent(html):
    assert _extract_cover(html) == ""


def test_accepts_both_mmbiz_and_qpic():
    for host in ("mmbiz.qpic.cn", "mmbiz.qlogo.cn"):
        html = f'<script>var msg_cdn_url = "https://{host}/x.jpg";</script>'
        assert _extract_cover(html) == f"https://{host}/x.jpg"
