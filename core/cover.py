"""封面图生成 —— 原文没配图时, 草稿不能有"无封面"

公众号图文没封面, 在会话列表和转发卡片里就是一块灰, 点击率明显吃亏。
原文无可用图时, 用标题生成一张干净的封面(纯色渐变 + 大标题 + 小标签)。

依赖: Pillow(可选)。装了才启用, 没装不影响其它功能。
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

# 配色: 浅色底 + 深色字, 与文章内联样式同一套视觉
PALETTES = [
    ("#07c160", "#eafaf0", "#0f5132"),   # 微信绿
    ("#2f6fed", "#eaf1ff", "#1a3f8f"),   # 蓝
    ("#f0813d", "#fff3ea", "#8a451a"),   # 橙
    ("#8b5cf6", "#f3edff", "#4c2a8a"),   # 紫
    ("#e0483d", "#ffeeec", "#8a231b"),   # 红
]
FONT_CANDIDATES = [
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
]

W, H = 900, 500          # 正文速览卡
COVER_W, COVER_H = 900, 383   # 公众号封面推荐 2.35:1（微信编辑器会校验这个比例）


def _font(size: int):
    from PIL import ImageFont

    for p in FONT_CANDIDATES:
        if Path(p).exists():
            try:
                return ImageFont.truetype(p, size)
            except Exception:  # noqa: BLE001
                continue
    return ImageFont.load_default()


def _wrap(draw, text: str, font, max_w: int) -> list[str]:
    """换行：中文按字宽换，英文按单词换（不能把 WinDynamicDesktop 砍成两半）。"""
    lines: list[str] = []
    cur = ""
    # 英文/数字连成 token；中文逐字；空白单独成 token（换行时丢弃行首空格）
    for tok in re.findall(r"[A-Za-z0-9][A-Za-z0-9_.:+/#'’\-]*|\s+|[一-鿿]|.",
                          text or "", re.S):
        if tok == "\n":
            lines.append(cur.rstrip())
            cur = ""
            continue
        cand = cur + tok
        if cur and draw.textlength(cand, font=font) > max_w:
            lines.append(cur.rstrip())
            cur = tok.lstrip() if tok.isspace() else tok
        else:
            cur = cand
    if cur.strip():
        lines.append(cur.rstrip())
    return lines


def _wrap_balanced(draw, text: str, font, max_w: int) -> list[str]:
    """先按宽度换行, 再把"末行只剩一两个字"的情况重新均分 —— 孤字行很难看。"""
    lines = _wrap(draw, text, font, max_w)
    # 含英文的标题不能按字数均分，否则会把完整单词拆开
    if len(lines) > 1 and len(lines[-1]) <= 2 and not re.search(r"[A-Za-z]", text or ""):
        chars = "".join(lines)
        n = len(lines)
        per = (len(chars) + n - 1) // n
        lines = [chars[i * per:(i + 1) * per] for i in range(n)]
        lines = [x for x in lines if x]
    return lines


def _palette(title: str) -> tuple[str, str, str]:
    """同一标题固定用同一配色, 避免每次重跑换色"""
    idx = int(hashlib.md5(title.encode("utf-8")).hexdigest(), 16) % len(PALETTES)
    return PALETTES[idx]


def make_card(title: str, lines: list[str], out_path: str | Path,
              tag: str = "") -> str:
    """生成一张"内容速览"卡(正文配图用), 返回路径; 失败返回空串。

    为什么要它: 抖音等外站源**没有原图**, 正文 0 图投出去既违反本项目的
    "配图强制"原则, 草稿里也是一整屏干文字。这张卡取文章自己的小节标题/
    要点, 是正文内容的视觉化, 不是编造素材。

    与 make_cover 的区别: 封面是大标题居中(列表/转发卡片用), 这张是
    标题在上一小块、要点逐行列出(正文里当目录/提要), 两图不重复。
    lines 为空时退化成纯标题卡。
    """
    try:
        from PIL import Image, ImageDraw
    except Exception:  # noqa: BLE001
        return ""

    title = (title or "未命名").strip()[:40]
    accent, bg, fg = _palette(title + "|card")

    img = Image.new("RGB", (W, H), bg)
    d = ImageDraw.Draw(img)

    d.rectangle([0, 0, W, 8], fill=accent)
    d.rectangle([0, H - 8, W, H], fill=accent)

    y = 58
    if tag:
        f_tag = _font(20)
        tw = d.textlength(tag, font=f_tag)
        d.rounded_rectangle([64, y - 10, 64 + tw + 28, y + 34], radius=8, fill=accent)
        d.text((64 + 14, y - 4), tag, font=f_tag, fill="#ffffff")
        y += 56

    f_title = _font(38 if len(title) <= 20 else 32)
    for ln in _wrap_balanced(d, title, f_title, W - 150)[:2]:
        d.text((64, y), ln, font=f_title, fill=fg)
        y += f_title.size + 10

    items = [x.strip() for x in (lines or []) if (x or "").strip()][:5]
    if items:
        y += 24
        d.line([64, y, W - 64, y], fill=accent, width=2)
        y += 22
        f_li = _font(26)
        for it in items:
            if y + f_li.size > H - 50:
                break
            d.ellipse([64, y + f_li.size // 2 - 4, 72, y + f_li.size // 2 + 4], fill=accent)
            for ln in _wrap(d, it[:30], f_li, W - 200)[:2]:
                d.text((88, y), ln, font=f_li, fill=fg)
                y += f_li.size + 6
            y += 8

    p = Path(out_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    img.save(p, "JPEG", quality=88)
    return str(p)


def make_cover(title: str, out_path: str | Path, subtitle: str = "") -> str:
    """生成封面图, 返回文件路径。失败返回空串(不阻断主流程)。"""
    try:
        from PIL import Image, ImageDraw
    except Exception:  # noqa: BLE001
        return ""

    title = (title or "未命名").strip()[:30]
    accent, bg, fg = _palette(title)

    img = Image.new("RGB", (COVER_W, COVER_H), bg)
    d = ImageDraw.Draw(img)

    # 顶部/底部装饰条
    d.rectangle([0, 0, COVER_W, 8], fill=accent)
    d.rectangle([0, COVER_H - 8, COVER_W, COVER_H], fill=accent)

    # 左侧竖条
    d.rectangle([60, 90, 66, COVER_H - 90], fill=accent)

    f_title = _font(56 if len(title) <= 14 else 44)
    lines = _wrap_balanced(d, title, f_title, COVER_W - 200)[:3]

    total_h = len(lines) * (f_title.size + 18)
    y = (COVER_H - total_h) // 2 - 10
    for ln in lines:
        w = d.textlength(ln, font=f_title)
        d.text(((COVER_W - w) / 2, y), ln, font=f_title, fill=fg)
        y += f_title.size + 18

    if subtitle:
        f_sub = _font(22)
        st = subtitle[:24]
        w = d.textlength(st, font=f_sub)
        d.text(((COVER_W - w) / 2, y + 14), st, font=f_sub, fill=accent)

    p = Path(out_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    img.save(p, "JPEG", quality=88)
    return str(p)
