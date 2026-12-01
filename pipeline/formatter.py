"""稿件排版: 结构化 sections → 微信可渲染的内联样式 HTML + Markdown

微信编辑器限制:
- 不支持 <style>/class/外部 CSS, 所有样式必须 inline
- 不支持 position/float/grid 等布局属性
- 图片必须走微信 CDN(外部图会被拦截或显示异常)
"""
from __future__ import annotations

import re
from html import escape

from pipeline.rewriter import RewriteOutput, Section

# ---------------------------------------------------------------- 排版主题
# 多版本稿件除了文字风格不同, 视觉也应可区分, 便于人工挑选。
# 每个主题只改"点缀色/标题装饰/引用底色", 正文一律保持深色浅底以保证手机可读性。
THEMES: dict[str, dict[str, str]] = {
    "green": {
        "label": "清新绿",
        "accent": "#07c160",
        "head": "#1a1a1a",
        "sub": "#2b2b2b",
        "text": "#333",
        "quote_bg": "#f2faf5",
        "quote_text": "#4a6b56",
        "quote_bar": "#07c160",
        "cap": "#999",
    },
    "blue": {
        "label": "理性蓝",
        "accent": "#2f6fd0",
        "head": "#16233a",
        "sub": "#243a5e",
        "text": "#333",
        "quote_bg": "#f1f5fb",
        "quote_text": "#42597a",
        "quote_bar": "#2f6fd0",
        "cap": "#8a94a6",
    },
    "warm": {
        "label": "暖橙",
        "accent": "#e8833a",
        "head": "#2b211a",
        "sub": "#4a382c",
        "text": "#38322e",
        "quote_bg": "#fdf4ec",
        "quote_text": "#7a5b40",
        "quote_bar": "#e8833a",
        "cap": "#a3948a",
    },
}
DEFAULT_THEME = "green"
S_IMG = "max-width:100%;height:auto;display:block;margin:16px auto;border-radius:6px;"
S_WRAP = "padding:0 4px;font-family:-apple-system,BlinkMacSystemFont,'Helvetica Neue',sans-serif;"


def theme_names() -> list[str]:
    return list(THEMES.keys())


def _t(theme: str) -> dict[str, str]:
    return THEMES.get(theme, THEMES[DEFAULT_THEME])


def theme_label(theme: str) -> str:
    """主题中文名(日志/界面展示用)。"""
    return _t(theme)["label"]


def _styles(theme: str) -> dict[str, str]:
    """按主题生成一整套内联样式(微信只认 inline, 不能用 class)。"""
    t = _t(theme)
    return {
        "p": (f"margin:0 0 18px;padding:0;font-size:16px;line-height:1.85;"
              f"color:{t['text']};letter-spacing:.5px;"),
        "h2": (f"margin:28px 0 14px;padding:0 0 0 12px;font-size:19px;font-weight:bold;"
               f"color:{t['head']};border-left:4px solid {t['accent']};line-height:1.5;"),
        "h3": (f"margin:22px 0 12px;font-size:17px;font-weight:bold;"
               f"color:{t['sub']};line-height:1.5;"),
        "li": f"margin:0 0 10px;font-size:16px;line-height:1.8;color:{t['text']};",
        "quote": (f"margin:20px 0;padding:14px 16px;background:{t['quote_bg']};"
                  f"border-left:3px solid {t['quote_bar']};border-radius:6px;"
                  f"font-size:15px;color:{t['quote_text']};line-height:1.8;"),
        "a": (f"color:{t['accent']};text-decoration:none;font-weight:bold;word-break:break-all;"),
        "cap": f"margin:8px 0 20px;text-align:center;font-size:13px;color:{t['cap']};",
        # 加粗: 不换字号, 只加重字重并染主题色, 避免把整段读成"满屏重点"
        "strong": f"font-weight:bold;color:{t['accent']};",
        # 信息卡: 一句话结论/关键参数。左侧色条 + 浅底 + 圆角, 和普通段落拉开层次
        "card": (f"margin:22px 0;padding:16px 18px;background:{t['quote_bg']};"
                 f"border-left:4px solid {t['accent']};border-radius:8px;"
                 f"font-size:16px;color:{t['head']};line-height:1.8;"),
        # 获取方式卡: 变现入口, 需要比正文更醒目 —— 实心底色 + 居中
        "cta": (f"margin:26px 0;padding:18px 16px;background:{t['accent']};"
                f"border-radius:10px;text-align:center;font-size:16px;"
                f"color:#fff;line-height:1.9;"),
        "cta_a": "color:#fff;text-decoration:underline;font-weight:bold;word-break:break-all;",
        "cta_h": "display:block;font-size:13px;letter-spacing:2px;opacity:.9;margin-bottom:8px;",
        "hr": f"border:none;border-top:1px dashed {t['cap']};margin:26px 0;",
    }


#: 卡片段落的前缀标记。正文里以 `[卡片]` 开头的段落渲染成信息卡,
#: 以 `[获取]` 开头的渲染成获取方式 CTA 卡 —— 纯文本约定, 模型能写, 也不用改 JSON 结构。
CARD_MARK = "[卡片]"
CTA_MARK = "[获取]"


def _linkify(text: str, a_style: str) -> str:
    """把裸链接渲染成可点击 <a>(微信正文不支持外链跳转, 但保留样式与可复制文本)。

    ★ 必须用 core.constants.URL_RE: 宽松正则会连链接后面的中文一起做成超链接,
    整句话变成蓝色粗体下划线(实测出现过)。
    """
    from core.constants import URL_RE, clean_url

    def rep(m: re.Match) -> str:
        raw = m.group(0)
        u = clean_url(raw)
        tail = raw[len(u):]          # 正则里包含的 ASCII 尾部标点留在链接外
        return f'<a href="{u}" style="{a_style}">{u}</a>{tail}'

    return URL_RE.sub(rep, text)


#: `**重点**` 的成对标记。先配对, 落单的 `**` 在最后统一丢掉。
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*", re.S)


def _inline(text: str, st: dict[str, str], a_style: str) -> str:
    """段落内联渲染: 转义 → 加粗 → 链接。

    ★ 顺序不能反: 必须先 `escape()` 再做 `**`/链接替换, 否则正文里写个 `<script>`
      会被当成真标签渲染出去。先转义后, `<` 已变 `&lt;`, 后续只处理我们自己
      生成的标签, 注入面收窄到 0。
    """
    raw = escape(text)
    parts: list[str] = []
    pos = 0
    for m in _BOLD_RE.finditer(raw):
        parts.append(_linkify(raw[pos:m.start()], a_style))
        parts.append(f'<strong style="{st["strong"]}">'
                     f'{_linkify(m.group(1), a_style)}</strong>')
        pos = m.end()
    parts.append(_linkify(raw[pos:], a_style))
    # 落单的 `**`(模型只写了一半)不留在正文里, 否则读者会看到两个星号
    return "".join(parts).replace("**", "")


def ensure_images(
    out: RewriteOutput,
    images: list[str] | None,
    min_images: int = 2,
) -> tuple[RewriteOutput, int, str]:
    """配图保障: 公众号图文没配图阅读体验极差, 这里强制补齐。

    处理三件事:
    1. LLM 给的 image index 越界 → 取模修正(否则整张图会静默丢失)
    2. 配图数量不足 → 在段落之间均匀补插未使用的图片
    3. 可用图片本身为 0 → 返回警告文案, 由上层决定(标记/AI 生图/人工补)

    返回 (新的 out, 实际补插数量, 警告信息)
    """
    images = images or []
    avail = len(images)
    warn = ""

    # 1) 越界修正
    for s in out.sections:
        if s.type == "image_slot" and avail:
            if s.index >= avail or s.index < 0:
                s.index = s.index % avail

    if avail == 0:
        # 没有可用图: 把无效槽位清掉, 避免渲染出空图
        out.sections = [s for s in out.sections if s.type != "image_slot"]
        return out, 0, "原文无可用配图, 成稿未插图(可人工补图或开启 AI 生图)"

    used = {s.index for s in out.sections if s.type == "image_slot"}
    have = len([s for s in out.sections if s.type == "image_slot"])
    need = min(min_images, avail)
    inserted = 0

    # 2) 补插: 优先用没被用到的图, 均匀撒在非标题节点之间
    if have < need:
        free = [i for i in range(avail) if i not in used]
        anchors = [k for k, s in enumerate(out.sections)
                   if s.type in ("paragraph", "list", "quote")]
        if not anchors:
            anchors = [len(out.sections)]
        step = max(len(anchors) // max(need - have, 1), 1)
        pos_list = anchors[::step][: need - have]

        for idx, pos in zip(free, pos_list):
            # ★ 以前补插的图 caption 一律是"配图", 渲染出来每张图下面都顶着
            #   同样的两个字, 一眼就能看出是机器塞的。改成取最近的上级小节标题
            #   (没有标题就取上一段的开头), 至少和图所在的位置对得上。
            out.sections.insert(
                pos + inserted + 1, _mk_image_slot(idx, _auto_caption(out.sections, pos)))
            inserted += 1

    if have + inserted < min_images:
        warn = f"可用配图仅 {avail} 张, 低于目标 {min_images} 张"

    return out, inserted, warn


def _auto_caption(sections: list[Section], pos: int) -> str:
    """给补插的图找一句像人写的说明: 最近的标题 > 上一段开头 > 列表首项。

    找不到就返回空串 —— 渲染层会跳过空 caption, 这比硬写一个"配图"好。
    """
    for s in reversed(sections[:max(pos, 0)]):
        text = (s.text or "").strip()
        if s.type == "heading" and text:
            return _head_prefix(text, 20)
        if s.type in ("paragraph", "quote") and text:
            return _head_prefix(text, 16)
        if s.type == "list" and s.items:
            first = (s.items[0] or "").strip()
            if first:
                return _head_prefix(first, 16)
    return ""


_LINK_START = re.compile(r"(?i)(?:[a-z][a-z0-9+.-]*://|(?:https?|ftp|mailto|tel):|\bwww\.)")
# 与 mp_link_targets 的裸链识别同源：任何像域名的片段都不能被截断成半截地址。
_HOST_LIKE = re.compile(r"(?i)(?:(?:[\w-]+\.)+(?:xn--[a-z0-9-]+|[a-z]{2,63})"
                        r"|(?<![a-z0-9])[0-9]+\.[0-9]+(?:\.[0-9]+)+)")


def _head_prefix(text: str, limit: int) -> str:
    """按 `limit` 字取前缀，但**绝不把地址截成半截**。

    2026-12-01 实测（10 号 `100000107`）：模型把「入口链接：https://pan.xunlei.com/…」
    写进正文，自动图注按 16 字切正好切出 `入口链接：https://pan…` —— 这既不是
    真链接，又会被发表的裸链审查当成本篇之外的地址而整批拦死。规则：前缀里
    一出现地址开头（协议头、`www.`、裸域名/IP）就在地址**之前**截止；截完末尾
    只剩标点或空白就整个不要（宁可空图注，也不留半截地址）。
    """
    if len(text) <= limit:
        return text
    cut = text[:limit]
    match = _LINK_START.search(cut) or _HOST_LIKE.search(cut)
    if match:
        cut = text[:match.start()]
    cut = cut.rstrip().rstrip("：:，,、；;（(【[「《<").rstrip()
    # 只剩标点/空白的前缀没有信息量；图注直接留空由渲染层跳过。
    if not re.search(r"\w", cut):
        return ""
    return cut + "\u2026"


def _mk_image_slot(index: int, caption: str = ""):
    return Section(type="image_slot", index=index, caption=caption)


def count_images(out: RewriteOutput) -> int:
    return len([s for s in out.sections if s.type == "image_slot"])


def _para_html(text: str, st: dict[str, str], which: str) -> str:
    """把一段文字渲染成卡片 / CTA 卡 / 普通段落。

    ★ `[获取]` 卡里链接用白字下划线: 卡片底色就是主题色, 再用主题色写链接
      等于隐形 —— 这是获取入口, 必须一眼看见才能点/复制。
    """
    if which == "cta":
        return (f'<section style="{st["cta"]}">'
                f'<span style="{st["cta_h"]}">获取方式</span>'
                f'{_inline(text, st, st["cta_a"])}</section>')
    if which == "card":
        return f'<section style="{st["card"]}">{_inline(text, st, st["a"])}</section>'
    return f'<p style="{st["p"]}">{_inline(text, st, st["a"])}</p>'


def to_html(out: RewriteOutput, images: list[str] | None = None,
            theme: str = DEFAULT_THEME) -> str:
    """渲染成微信正文 HTML(图片用原文外链, 投草稿时会被替换为微信 CDN)。"""
    images = images or []
    st = _styles(theme)
    parts: list[str] = []

    for s in out.sections:
        if s.type == "heading":
            lv = min(max(s.level, 2), 3)
            style = st["h2"] if lv == 2 else st["h3"]
            parts.append(f'<h{lv} style="{style}">{_inline(s.text, st, st["a"])}</h{lv}>')
        elif s.type == "list":
            items = "".join(f'<li style="{st["li"]}">{_inline(i, st, st["a"])}</li>'
                            for i in s.items)
            parts.append(f'<ul style="margin:0 0 18px;padding-left:22px;">{items}</ul>')
        elif s.type == "quote":
            parts.append(f'<blockquote style="{st["quote"]}">'
                         f'{_inline(s.text, st, st["a"])}</blockquote>')
        elif s.type == "image_slot":
            if s.index < len(images):
                src = images[s.index]
                parts.append(f'<img src="{escape(src)}" style="{S_IMG}" />')
                if s.caption:
                    parts.append(f'<p style="{st["cap"]}">{escape(s.caption)}</p>')
        else:
            text = s.text.strip()
            if not text:
                continue
            if text.startswith(CTA_MARK):
                parts.append(_para_html(text[len(CTA_MARK):].strip(), st, "cta"))
            elif text.startswith(CARD_MARK):
                parts.append(_para_html(text[len(CARD_MARK):].strip(), st, "card"))
            else:
                parts.append(_para_html(text, st, "p"))

    body = "\n".join(parts)
    return f'<section style="{S_WRAP}">{body}</section>'


def to_markdown(out: RewriteOutput, images: list[str] | None = None) -> str:
    images = images or []
    lines: list[str] = [f"# {out.title}", ""]
    if out.digest:
        lines += [f"> {out.digest}", ""]
    for s in out.sections:
        if s.type == "heading":
            lines += [f"{'#' * min(max(s.level, 2), 3)} {s.text}", ""]
        elif s.type == "list":
            lines += [f"- {i}" for i in s.items] + [""]
        elif s.type == "quote":
            lines += [f"> {s.text}", ""]
        elif s.type == "image_slot":
            if s.index < len(images):
                lines += [f"![{s.caption}]({images[s.index]})", ""]
        else:
            text = s.text.strip()
            if not text:
                continue
            # 卡片标记在 HTML 里变成卡片, 在 Markdown 里变成引用块/加粗, 但**不能**
            # 把 `[卡片]` 这种内部标记漏进成品文本。
            if text.startswith(CTA_MARK):
                lines += [f"**获取方式**: {text[len(CTA_MARK):].strip()}", ""]
            elif text.startswith(CARD_MARK):
                lines += [f"> {text[len(CARD_MARK):].strip()}", ""]
            else:
                lines += [text, ""]
    return "\n".join(lines).strip() + "\n"


def preview_html(out: RewriteOutput, images: list[str] | None = None,
                 theme: str = DEFAULT_THEME) -> str:
    """本地预览页(浏览器打开, 模拟手机宽度)。"""
    body = to_html(out, images, theme)
    t = _t(theme)
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(out.title)}</title>
<style>
  body{{margin:0;background:#ededed;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;}}
  .phone{{max-width:420px;margin:24px auto;background:#fff;padding:22px 18px;border-radius:12px;
         box-shadow:0 2px 16px rgba(0,0,0,.08);}}
  .meta{{border-bottom:3px solid {t['accent']};padding-bottom:14px;margin-bottom:18px;}}
  .meta h1{{font-size:21px;margin:0 0 8px;line-height:1.4;color:{t['head']};}}
  .meta .d{{font-size:13px;color:#999;line-height:1.7;}}
  .badge{{display:inline-block;font-size:11px;color:#fff;background:{t['accent']};
         border-radius:10px;padding:2px 9px;margin-bottom:8px;}}
</style></head><body>
<div class="phone">
  <div class="meta">
    <span class="badge">排版主题: {escape(t['label'])}</span>
    <h1>{escape(out.title)}</h1>
    <div class="d">{escape(out.digest)}</div>
  </div>
  {body}
</div></body></html>"""
