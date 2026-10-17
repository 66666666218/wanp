# -*- coding: utf-8 -*-
"""群引流：`.env` 就地改写 / 二维码解码 / 最终那一行怎么拼。

需求（2026-10-17）：「加入群的功能，供用户提供链接或者群二维码」。
落地产出必须是**一行带链接的文案** —— 帖子里的二维码要读者先存图再扫，
中间掉一半人；而且贴图要走 CLI 的分片上传协议，MCP 直连通道没有那个能力。
所以二维码只是**输入方式**，最终发出去的是链接。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from qqdrive.services import envfile
from qqdrive.services.group_invite import (
    QrError, decode_qr, looks_like_group_url, resolve,
)


# ---------------- .env 就地改写 ----------------

_ORIG = (
    "# 头注释：这份注释是唯一的使用说明，不能被吃掉\r\n"
    "A=1\r\n"
    "\r\n"
    "# 简介块\r\n"
    "PUBLISH_INTRO=老简介\r\n"
    "B=\"quoted\"\r\n"
)


def _write(p: Path, text: str) -> None:
    p.write_bytes(text.encode("utf-8"))


def test_update_replaces_in_place_and_keeps_comments(tmp_path: Path) -> None:
    p = tmp_path / ".env"
    _write(p, _ORIG)

    envfile.update_values(p, {"PUBLISH_INTRO": "新简介"})
    raw = p.read_bytes().decode("utf-8")

    assert "PUBLISH_INTRO=新简介" in raw
    assert "# 头注释" in raw and "# 简介块" in raw, "注释被吃掉 = 用户再也想不起来为什么这么填"
    assert 'B="quoted"' in raw, "别的行必须原样不动"
    # 顺序也不能变（注释与它解释的那个键要在相邻位置）
    assert raw.index("# 简介块") < raw.index("PUBLISH_INTRO=") < raw.index('B="quoted"')


def test_update_preserves_crlf(tmp_path: Path) -> None:
    p = tmp_path / ".env"
    _write(p, _ORIG)
    envfile.update_values(p, {"PUBLISH_INTRO": "x"})
    raw = p.read_bytes()
    assert raw.count(b"\r\n") == raw.count(b"\n"), "混进 LF 会让整份文件在 diff 里翻一遍"


def test_update_appends_missing_keys(tmp_path: Path) -> None:
    p = tmp_path / ".env"
    _write(p, _ORIG)
    envfile.update_values(p, {"PUBLISH_GROUP_URL": "https://qun.qq.com/a"})
    raw = p.read_bytes().decode("utf-8")
    assert "PUBLISH_GROUP_URL=https://qun.qq.com/a" in raw
    assert raw.rstrip().endswith("https://qun.qq.com/a")
    assert envfile.read_values(p)["A"] == "1"


def test_update_deletes_key_when_value_is_none(tmp_path: Path) -> None:
    p = tmp_path / ".env"
    _write(p, _ORIG)
    envfile.update_values(p, {"PUBLISH_INTRO": None})
    raw = p.read_bytes().decode("utf-8")
    assert "PUBLISH_INTRO=" not in raw
    assert "# 简介块" in raw, "删键不删注释"


def test_update_flattens_newlines(tmp_path: Path) -> None:
    """值里带换行会把后面所有行顶掉 —— 等于毁配置，必须压成一行。"""
    p = tmp_path / ".env"
    _write(p, _ORIG)
    envfile.update_values(p, {"PUBLISH_GROUP_INVITE": "第一行\n第二行\r\n三"})
    vals = envfile.read_values(p)
    assert "\n" not in vals["PUBLISH_GROUP_INVITE"]
    assert "第一行" in vals["PUBLISH_GROUP_INVITE"]
    assert envfile.read_values(p)["B"] == "quoted"


def test_update_makes_backup_once(tmp_path: Path) -> None:
    p = tmp_path / ".env"
    _write(p, _ORIG)
    envfile.update_values(p, {"A": "2"})
    bak = tmp_path / ".env.bak"
    assert bak.exists() and "A=1" in bak.read_text(encoding="utf-8")

    # 第二次不再覆盖备份（别把"上次的好状态"冲掉）
    envfile.update_values(p, {"A": "3"})
    assert "A=1" in bak.read_text(encoding="utf-8")


def test_update_leaves_no_temp_file(tmp_path: Path) -> None:
    p = tmp_path / ".env"
    _write(p, _ORIG)
    envfile.update_values(p, {"A": "9"})
    assert not (tmp_path / ".env.tmp").exists()


def test_update_creates_file_when_missing(tmp_path: Path) -> None:
    p = tmp_path / ".env"
    envfile.update_values(p, {"PUBLISH_GROUP_URL": "https://qun.qq.com/a"})
    assert envfile.read_values(p)["PUBLISH_GROUP_URL"] == "https://qun.qq.com/a"


# ---------------- 二维码 ----------------

def _make_qr(path: Path, text: str) -> bool:
    qr = pytest.importorskip("qrcode")
    try:
        qr.make(text).save(str(path))
        return True
    except Exception:  # noqa: BLE001
        return False


def test_decode_group_qr(tmp_path: Path) -> None:
    p = tmp_path / "g.png"
    if not _make_qr(p, "https://qun.qq.com/abcDEF"):
        pytest.skip("qrcode 生成失败")
    assert decode_qr(p) == "https://qun.qq.com/abcDEF"


def test_decode_plain_image_fails_loudly(tmp_path: Path) -> None:
    """纯色图（没有二维码）要给**人话**原因，不能抛底层异常。"""
    from PIL import Image

    p = tmp_path / "blank.png"
    Image.new("RGB", (200, 200), (255, 255, 255)).save(p)
    with pytest.raises(QrError) as ei:
        decode_qr(p)
    assert "二维码" in str(ei.value)


def test_decode_missing_file(tmp_path: Path) -> None:
    with pytest.raises(QrError):
        decode_qr(tmp_path / "nope.png")


def test_decode_too_big(tmp_path: Path) -> None:
    p = tmp_path / "big.png"
    p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * (9 * 1024 * 1024))
    with pytest.raises(QrError) as ei:
        decode_qr(p)
    assert "太大" in str(ei.value)


# ---------------- 拼那一行 ----------------

def test_url_wins_over_everything() -> None:
    r = resolve(caption="加群领全套", url="https://qun.qq.com/x",
                qr_path="whatever.png")
    assert r.source == "url"
    assert r.text == "加群领全套 https://qun.qq.com/x"
    assert r.warning == ""


def test_url_only_gets_default_caption() -> None:
    r = resolve(url="https://qun.qq.com/x")
    assert "加群" in r.text and "https://qun.qq.com/x" in r.text


def test_caption_already_has_url_not_duplicated() -> None:
    r = resolve(caption="加群 https://qun.qq.com/x", url="https://qun.qq.com/x")
    assert r.text.count("https://qun.qq.com/x") == 1


def test_text_only_kept_verbatim() -> None:
    """老口径：`PUBLISH_GROUP_INVITE` 写什么就发什么（向后兼容）。"""
    r = resolve(caption="更多资源 + 失效补链，加群：123456789")
    assert r.text == "更多资源 + 失效补链，加群：123456789"
    assert r.source == "text"


def test_empty_means_no_line() -> None:
    r = resolve()
    assert r.text == "" and r.empty and r.source == "none"


def test_qr_becomes_link(tmp_path: Path) -> None:
    p = tmp_path / "g.png"
    if not _make_qr(p, "https://qun.qq.com/fromQR"):
        pytest.skip("qrcode 生成失败")
    r = resolve(caption="加群领全套", qr_path=str(p))
    assert r.source == "qr"
    assert r.text == "加群领全套 https://qun.qq.com/fromQR"


def test_broken_qr_falls_back_to_caption(tmp_path: Path) -> None:
    """二维码读不出来**不能把整条帖子的文案也搞丢** —— 退回纯文案并给警告。"""
    r = resolve(caption="加群领全套", qr_path=str(tmp_path / "nope.png"))
    assert r.text == "加群领全套"
    assert "二维码没读出来" in r.warning


def test_qr_not_a_group_link_is_flagged(tmp_path: Path) -> None:
    p = tmp_path / "pay.png"
    if not _make_qr(p, "wxp://f2f0abcdef"):
        pytest.skip("qrcode 生成失败")
    r = resolve(qr_path=str(p))
    assert "不是群链接" in r.warning


def test_qr_with_plain_group_number(tmp_path: Path) -> None:
    """有些群码里就是一串群号 —— 那就写成「QQ群 123」，让人搜得到。"""
    p = tmp_path / "num.png"
    if not _make_qr(p, "123456789"):
        pytest.skip("qrcode 生成失败")
    r = resolve(qr_path=str(p))
    assert "123456789" in r.text
    assert r.warning == ""


def test_looks_like_group_url() -> None:
    assert looks_like_group_url("https://qun.qq.com/abc")
    assert looks_like_group_url("https://qm.qq.com/q/abc")
    assert not looks_like_group_url("https://pan.quark.cn/s/abc")
    assert not looks_like_group_url("")


# ---------------- 运营台设置层 ----------------

@pytest.fixture()
def fresh_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from qqdrive.webui import data as D

    monkeypatch.setattr(D, "app_root", lambda: tmp_path)
    (tmp_path / ".env").write_bytes(_ORIG.encode("utf-8"))
    for k in ("PUBLISH_GROUP_INVITE", "PUBLISH_GROUP_URL", "PUBLISH_GROUP_QR"):
        monkeypatch.delenv(k, raising=False)
    return tmp_path


def test_settings_reads_env(fresh_root: Path) -> None:
    from qqdrive.webui import group as G

    envfile.update_values(fresh_root / ".env",
                          {"PUBLISH_GROUP_URL": "https://qun.qq.com/z"})
    s = G.settings()
    assert s["url"] == "https://qun.qq.com/z"
    assert s["enabled"] is True and s["source"] == "url"


def test_save_writes_env_and_os_environ(fresh_root: Path) -> None:
    """⚠️ 只写文件不写 `os.environ` 的后果：界面显示已保存、发出去的还是旧链接。

    `load_dotenv()` 的规则是"已存在的环境变量不覆盖"，服务启动时已经读过一遍
    `.env` 了 —— 所以必须同时改内存里那一份。
    """
    import os

    from qqdrive.webui import group as G

    s = G.save(caption="加群领全套", url="https://qun.qq.com/new")
    assert s["url"] == "https://qun.qq.com/new"
    assert os.environ["PUBLISH_GROUP_URL"] == "https://qun.qq.com/new"
    assert envfile.read_values(fresh_root / ".env")["PUBLISH_GROUP_URL"] == \
        "https://qun.qq.com/new"
    assert "# 简介块" in (fresh_root / ".env").read_text(encoding="utf-8")


def test_save_qr_writes_url_and_file(fresh_root: Path) -> None:
    from qqdrive.webui import group as G

    p = fresh_root / "src.png"
    if not _make_qr(p, "https://qun.qq.com/fromupload"):
        pytest.skip("qrcode 生成失败")
    out = G.save_qr(p.read_bytes(), "src.png")
    assert not out.get("error"), out
    assert out["url"] == "https://qun.qq.com/fromupload"
    assert out["qr_exists"] is True
    assert (fresh_root / "config" / "group_qr.png").is_file()


def test_save_qr_rejects_bad_image_without_touching_config(fresh_root: Path) -> None:
    """贴了张打赏码 / 糊图：**配置一个字节都不能改** —— 拿能用的链接去换废图是纯亏。"""
    from PIL import Image

    from qqdrive.webui import group as G

    envfile.update_values(fresh_root / ".env",
                          {"PUBLISH_GROUP_URL": "https://qun.qq.com/good"})
    G.save(caption="加群领全套", url="https://qun.qq.com/good")

    p = fresh_root / "blank.png"
    Image.new("RGB", (120, 120), (255, 255, 255)).save(p)
    out = G.save_qr(p.read_bytes(), "blank.png")

    assert out.get("error")
    assert out["url"] == "https://qun.qq.com/good", "好的链接被换掉了"
    assert not (fresh_root / "config" / "group_qr.png").exists(), "废图不该留在盘上"


def test_save_qr_swaps_old_extension(fresh_root: Path) -> None:
    """换图必须把旧扩展名的文件删掉，否则会命中一张过期的码。"""
    from qqdrive.webui import group as G

    p1 = fresh_root / "a.png"
    if not _make_qr(p1, "https://qun.qq.com/one"):
        pytest.skip("qrcode 生成失败")
    G.save_qr(p1.read_bytes(), "a.png")
    assert (fresh_root / "config" / "group_qr.png").exists()

    # 同一张图以 .jpg 名字再传一次（内容仍是 PNG，按 magic 认 PNG）
    G.save_qr(p1.read_bytes(), "b.jpg")
    files = sorted(x.name for x in (fresh_root / "config").glob("group_qr.*"))
    assert files == ["group_qr.png"], files


def test_drop_qr_clears_everything(fresh_root: Path) -> None:
    from qqdrive.webui import group as G

    p = fresh_root / "a.png"
    if not _make_qr(p, "https://qun.qq.com/one"):
        pytest.skip("qrcode 生成失败")
    G.save_qr(p.read_bytes(), "a.png")

    s = G.save(caption="", url="", drop_qr=True)
    assert s["enabled"] is False
    assert not (fresh_root / "config" / "group_qr.png").exists()


def test_settings_json_safe(fresh_root: Path) -> None:
    """接口直接返回它，必须能 JSON 序列化（别塞 Path 进去）。"""
    from qqdrive.webui import group as G

    json.dumps(G.settings(), ensure_ascii=False)
