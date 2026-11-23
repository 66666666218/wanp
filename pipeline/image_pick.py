"""正文配图 / 封面处理 —— 借图、去水印、裁剪、上传微信 CDN。

背景（2026-10-26）：
- 同行资源稿中位 3 张图，本项目成稿中位 0 张；
- cookie 路线以前传不了本地图，所以只能"原文有图就用、没有就空着"；
- 现在 `mp_draft.upload_cdn_image()` 打通了 `/cgi-bin/uploadimg2cdn`，
  本地生成的速览卡、裁剪过的同行截图都能拿到微信 CDN 外链。

策略：
1. 原文有图 → 直接用（不经过本模块）；
2. 原文无图 → 从**同资源/同类高阅读**文章借图：下载 → 去水印裁边 →
   （可选）按比例裁切 → 上传 CDN；
3. 借不到 → 由 runner 生成本地速览卡并上传（100% 自有素材，无水印）。
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import time
from pathlib import Path

from core.log import log as _log
from sources.redian_source import Candidate

CACHE_PATH = Path("data/image_pool.json")
_QR_RE = re.compile(r"(qrcode|qr_code|erweima|二维码|/qr/)", re.I)

#: 公众号封面展示比例 2.35:1，偏差在这个范围内视为已合规（不必重传）。
COVER_RATIO = 2.35
COVER_RATIO_TOL = 0.05
#: 居中裁成 2.35:1 时至少要保住这个比例的宽度占比，否则不裁（方图只剩 43%，太惨）。
COVER_CROP_MIN_RATIO = 1.2


def _load_cache() -> dict:
    try:
        return json.loads(CACHE_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _save_cache(d: dict) -> None:
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        CACHE_PATH.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def download_image(url: str, timeout: int = 20) -> bytes | None:
    try:
        from core.net_safety import safe_get

        r = safe_get(url, timeout=timeout, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/131.0.0.0 Safari/537.36",
            "Referer": "https://mp.weixin.qq.com/",
        })
        if r.status_code == 200 and r.content and len(r.content) > 2000:
            return r.content
    except Exception:  # noqa: BLE001
        return None
    return None


def _open(data: bytes):
    from PIL import Image
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
        return img.convert("RGB")
    except Exception:  # noqa: BLE001
        return None


def is_probably_qr(img, url: str = "") -> bool:
    """过滤二维码/小图标：太小的图、近似正方形且尺寸不大、URL 像二维码。"""
    if _QR_RE.search(url or ""):
        return True
    w, h = img.size
    if min(w, h) < 300:
        return True
    ratio = w / max(h, 1)
    return 0.92 <= ratio <= 1.08 and max(w, h) < 700


def crop_watermark(img, bottom: float = 0.10, side: float = 0.02, top: float = 0.02):
    """裁掉常见水印区（底部一条 + 左右细边）。

    ★ 只裁边，不动主体；裁完面积仍要 > 原图 70%，否则放弃裁剪。
    """
    w, h = img.size
    box = (int(w * side), int(h * top), int(w * (1 - side)), int(h * (1 - bottom)))
    if box[2] - box[0] < 100 or box[3] - box[1] < 100:
        return img
    area = (box[2] - box[0]) * (box[3] - box[1])
    if area < w * h * 0.7:
        return img
    return img.crop(box)


def center_crop_ratio(img, ratio: float = 2.35):
    """按目标宽高比居中裁切（封面 2.35:1）。"""
    w, h = img.size
    cur = w / max(h, 1)
    if abs(cur - ratio) < 0.02:
        return img
    if cur > ratio:
        nw = int(h * ratio)
        x = (w - nw) // 2
        return img.crop((x, 0, x + nw, h))
    nh = int(w / ratio)
    y = (h - nh) // 2
    return img.crop((0, y, w, y + nh))


def to_jpeg(img, quality: int = 88, max_w: int = 1280) -> bytes:
    from PIL import Image
    if img.width > max_w:
        img = img.resize((max_w, int(img.height * max_w / img.width)), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def _upload(acct, img, key: str, cache: dict) -> str:
    """裁剪后的图上传到微信 CDN；同一张源图只传一次。"""
    from publishers import mp_draft

    hit = cache.get(key)
    if hit and hit.get("url") and time.time() - float(hit.get("ts") or 0) < 30 * 86400:
        return str(hit["url"])
    data = to_jpeg(img)
    r = mp_draft.upload_cdn_image(acct, data, filename="img.jpg")
    if not r.ok:
        _log(f"  ! 配图上传失败: {r.error}")
        return ""
    cache[key] = {"url": r.media_id, "ts": time.time()}
    _save_cache(cache)
    return r.media_id


def borrow_body_images(acct, cd: Candidate, limit: int = 2, days: int = 60) -> list[str]:
    """从同资源/同类高阅读文章借正文图（去水印 → 上传 CDN）。"""
    if limit <= 0:
        return []
    from pipeline import cover_pick
    from sources.mp_fetcher import fetch_article

    cache = _load_cache()
    out: list[str] = []
    cands = cover_pick.candidates(cd, days=days, limit=max(limit * 4, 8))
    for c in cands:
        if len(out) >= limit:
            break
        if not c.source_url:
            continue
        try:
            art = fetch_article(c.source_url)
        except Exception:  # noqa: BLE001
            continue
        for u in art.images:
            if len(out) >= limit:
                break
            if not u.startswith(("http://", "https://")):
                continue
            if art.cover and u == art.cover:
                continue
            data = download_image(u)
            if not data:
                continue
            img = _open(data)
            if img is None or is_probably_qr(img, u):
                continue
            img = crop_watermark(img)
            key = hashlib.sha1(u.encode()).hexdigest()
            cdn = _upload(acct, img, key, cache)
            if cdn:
                out.append(cdn)
                _log(f"  · 正文配图: 借自 #{c.source_article_id}「{c.source_title[:20]}」")
    return out


def cover_ratio(img) -> float:
    """图片宽高比（高度为 0 时返回 0）。"""
    w, h = img.size
    return (w / h) if h else 0.0


def cover_ratio_ok(img) -> bool:
    """这张图直接当公众号封面是否合格（2.35:1 ± 容差）。"""
    return abs(cover_ratio(img) - COVER_RATIO) <= COVER_RATIO_TOL


def cover_croppable(img) -> bool:
    """裁成 2.35:1 后还能保住大部分画面吗？

    居中裁切保留的面积比例是 `min(1, 原比例/2.35)`：
      - 16:9 (1.78) → 保留 76%，裁掉的是上下留白，主体还在；
      - 1:1 (1.0)   → 只剩 43%，等于把方图砍成一条横带，比不裁更糟。
    所以低于阈值时不裁，交由调用方按标题重新生成 —— 封面上的字就是标题，
    不存在"裁掉半张图"的问题。
    """
    return cover_ratio(img) >= COVER_CROP_MIN_RATIO


def prepare_cover(acct, url: str) -> str:
    """把封面统一成 2.35:1，返回**可直接使用**的封面 URL。

    返回值语义：
      - 原图比例已合规 → 原样返回 url（0 次上传，省一次 CDN 往返）；
      - 比例可裁（如 16:9）→ 居中裁切后重新上传，返回新链接；
      - 方图/无法下载/上传失败 → 空串，调用方应改走"按标题生成"。

    ★ 2026-11-23 修：这里以前用 `"qlogo.cn" in url` 当"已经是合格封面"的判据。
      实测 qlogo 确实是微信 CDN，但 **qpic 里也有大量 1:1 方图**（源站自己上传的
      方形首图，共 14 张 / 29 张 qpic 封面）。白名单把它们原样放过，前台按
      2.35:1 展示时上下被裁掉 —— 实测「七宗罪测试」封面只剩"耐心/懒惰"两个残字。
      现在改看**真实像素比例**，与来源域名无关。
    """
    if not url:
        return ""
    cache = _load_cache()
    key = "cover|" + hashlib.sha1(url.encode()).hexdigest()
    hit = cache.get(key)
    if hit and hit.get("url") and time.time() - float(hit.get("ts") or 0) < 30 * 86400:
        return str(hit["url"])

    data = download_image(url)
    if not data:
        return ""
    img = _open(data)
    if img is None:
        return ""

    if cover_ratio_ok(img):
        cache[key] = {"url": url, "ts": time.time()}
        _save_cache(cache)
        return url
    if not cover_croppable(img):
        return ""
    return _upload(acct, center_crop_ratio(crop_watermark(img), COVER_RATIO), key, cache)


def make_cover_url(acct, title: str, subtitle: str = "", key: str = "") -> str:
    """按**标题**生成 2.35:1 封面并上传 CDN，返回外链（失败返回空串）。

    给"历史草稿补封面"用：草稿箱里的旧封面只能证明某篇有图，不能证明
    它和当前这篇对得上；按标题现生成才能保证封面上的字就是本文标题。
    """
    from pipeline import cover_pick

    p = cover_pick.make_cover_file(title, subtitle, key)
    if not p:
        return ""
    try:
        data = Path(p).read_bytes()
    except Exception:  # noqa: BLE001
        return ""
    img = _open(data)
    if img is None:
        return ""
    k = "titlecover|" + hashlib.sha1(f"{title}|{subtitle}".encode()).hexdigest()
    return _upload(acct, img, k, _load_cache())


def make_card_url(acct, title: str, lines: list[str], key: str,
                  tag: str = "资源速览") -> str:
    """生成本地内容速览卡并上传 CDN（自有素材，无水印）。"""
    from core.cover import make_card

    cache = _load_cache()
    k = "card|" + str(key)
    hit = cache.get(k)
    if hit and hit.get("url"):
        return str(hit["url"])
    p = Path("outputs/_cards") / str(key) / "fix.jpg"
    cp = make_card(title, lines, p, tag=tag)
    if not cp:
        return ""
    data = Path(cp).read_bytes()
    img = _open(data)
    if img is None:
        return ""
    return _upload(acct, img, k, cache)
