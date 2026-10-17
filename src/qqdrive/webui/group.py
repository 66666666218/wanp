"""「群引流」设置：读 / 存 `.env` 里的那三个键，以及接收二维码图片。

为什么单独一个模块而不是塞进 `data.py`：`data.py` 的纪律是**只读**聚合看板数据，
只有两个显式动作破例。这里是"改配置 + 落一个图片文件"，两码事。

⚠️ **写完 `.env` 还必须同步改 `os.environ`**（最容易漏的一步）：
`load_dotenv()` 的规则是"已存在的环境变量不覆盖"，而服务启动时已经读过一遍
`.env` 了 —— 只改文件的话，`load_config()` 读到的仍是启动时那份，
界面上显示"已保存"、下一轮发出去的帖子却还是旧链接。
"""

from __future__ import annotations

import os
from pathlib import Path

from qqdrive.services import envfile
from qqdrive.services.group_invite import (
    MAX_QR_BYTES, QrError, decode_qr, looks_like_group_url, resolve,
)

#: `.env` 里的三个键
KEY_CAPTION = "PUBLISH_GROUP_INVITE"
KEY_URL = "PUBLISH_GROUP_URL"
KEY_QR = "PUBLISH_GROUP_QR"

#: 群二维码落盘目录/基名（保留原扩展名；换图时先删旧的）
QR_DIR = "config"
QR_STEM = "group_qr"
QR_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".bmp")

_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"\xff\xd8\xff", ".jpg"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
    (b"BM", ".bmp"),
)


def warmup() -> None:
    """预热解码器。

    `Pillow` + `zxing-cpp` 的**首次 import**（尤其后者是编译扩展）要几百毫秒到
    几秒。如果等到用户第一次上传二维码时才在请求线程里 import，界面会卡在
    「识别中…」好几秒 —— 看着像卡死，其实在等 import。启动时后台线程先热一遍。
    """
    try:
        import PIL  # noqa: F401
        import zxingcpp  # noqa: F401

        _ = zxingcpp.read_barcodes
    except Exception:  # noqa: BLE001 —— 缺依赖只影响上传，不影响看板
        pass


# ---------- 路径 ----------

def env_path() -> Path:
    """`.env` 的绝对路径（= 程序所在目录，不是 CWD）。"""
    from qqdrive.webui import data as D

    return D.app_root() / ".env"


def _qr_dir() -> Path:
    from qqdrive.webui import data as D

    p = D.app_root() / QR_DIR
    p.mkdir(parents=True, exist_ok=True)
    return p


def existing_qr() -> Path | None:
    d = _qr_dir()
    for ext in QR_EXTS:
        f = d / f"{QR_STEM}{ext}"
        if f.is_file():
            return f
    return None


def _detect_ext(raw: bytes, fallback: str = ".png") -> str:
    for magic, ext in _MAGIC:
        if raw.startswith(magic):
            return ext
    return fallback if fallback in QR_EXTS else ".png"


# ---------- 读 ----------

def settings() -> dict:
    """当前设置 + **解析后的最终一行**（界面直接显示这个）。"""
    vals = envfile.read_values(env_path())
    caption = vals.get(KEY_CAPTION, "")
    url = vals.get(KEY_URL, "")
    qr = vals.get(KEY_QR, "")
    if not qr:
        found = existing_qr()
        qr = str(found) if found else ""

    line = resolve(caption=caption, url=url, qr_path=qr)
    return {
        "caption": caption,
        "url": url,
        "qr": qr,
        "qr_exists": bool(qr) and Path(qr).is_file(),
        "line": line.text,                 # 不含 👥，那由 composer 加
        "source": line.source,             # url / qr / text / none
        "warning": line.warning,
        "url_ok": looks_like_group_url(url) if url else False,
        "enabled": bool(line.text),
        "env_file": str(env_path()),
    }


# ---------- 写 ----------

def _apply_env(updates: dict[str, str]) -> list[str]:
    """写 `.env` + 同步 `os.environ`（否则要重启进程才生效）。"""
    changed = envfile.update_values(env_path(), updates)
    for k, v in updates.items():
        os.environ[k] = v
    return sorted(changed)


def save(caption: str = "", url: str = "", *, drop_qr: bool = False) -> dict:
    """保存文案与链接。`url` 传空 = 关掉链接（回到只用文案 / 二维码）。

    `drop_qr=True` 连二维码一起清掉（界面上就是"关掉群引流"）。
    """
    cap = (caption or "").strip()
    link = (url or "").strip()
    updates = {KEY_CAPTION: cap, KEY_URL: link}

    if drop_qr:
        updates[KEY_QR] = ""
        q = existing_qr()
        if q is not None:
            try:
                q.unlink()
            except OSError:
                pass
    elif not link:
        # 没有链接时把已有的二维码路径重新钉回 `.env`（用户可能手动删过这一行）
        q = existing_qr()
        if q is not None:
            updates[KEY_QR] = str(q)

    _apply_env(updates)
    return settings()


def save_qr(raw: bytes, filename: str = "") -> dict:
    """收一张二维码图片：落盘 → 解码 → 把解出来的链接写进 `.env`。

    返回的 `decoded` 是解出来的原文，前端可以回填到链接输入框让人确认；
    `error` 非空表示没解出来或不是群链接 —— 此时**配置一个字节都没改**
    （拿一个能用的链接去换一张读不出的图是纯亏）。
    """
    if not raw:
        raise QrError("没有收到图片内容")
    if len(raw) > MAX_QR_BYTES:
        raise QrError(f"图片太大（{len(raw) // 1024 // 1024} MB），请裁到只留二维码")

    ext = _detect_ext(raw, (Path(filename).suffix or "").lower())
    d = _qr_dir()
    target = d / f"{QR_STEM}{ext}"

    # 换图先删旧的：留着旧扩展名会让 existing_qr() 命中一张过期的码
    for old in d.glob(f"{QR_STEM}.*"):
        if old != target:
            try:
                old.unlink()
            except OSError:
                pass
    target.write_bytes(raw)

    try:
        text = decode_qr(target)
    except QrError as exc:
        try:
            target.unlink()
        except OSError:
            pass
        out = settings()
        out["error"] = str(exc)
        return out

    if looks_like_group_url(text):
        _apply_env({KEY_URL: text, KEY_QR: str(target)})
    elif text.isdigit():
        # 二维码里是纯群号：写进**文案**位（链接位留给真链接）
        cap = (envfile.read_values(env_path()).get(KEY_CAPTION, "") or "").strip()
        if str(text) not in cap:
            cap = f"{cap} QQ群 {text}" if cap else f"想第一时间拿到新资源？QQ群 {text}"
        _apply_env({KEY_CAPTION: cap, KEY_URL: "", KEY_QR: str(target)})
    else:
        # 不是群链接（比如贴了张打赏码）：退回去，别把废链接钉进配置
        try:
            target.unlink()
        except OSError:
            pass
        out = settings()
        out["error"] = f"图里的二维码不是群链接：{text[:60]}"
        out["decoded"] = text
        return out

    out = settings()
    out["decoded"] = text
    out["saved_to"] = str(target)
    return out
