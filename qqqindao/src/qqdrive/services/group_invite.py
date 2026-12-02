"""「加群」引流：把用户给的**链接**或**群二维码**变成帖子里那一行字。

三种来源，优先级从高到低：
  1. `PUBLISH_GROUP_URL` —— 用户直接粘的群链接（最可信，不用猜）；
  2. `PUBLISH_GROUP_QR`  —— 群二维码图片；**当场解出链接**再用；
  3. `PUBLISH_GROUP_INVITE` —— 纯文案（老用法，原样输出）。

⚠️ 为什么二维码要**解码成链接**而不是把图片贴进帖子：
  微信/QQ 的二维码是给**另一个设备**扫的。帖子在手机上，读者得先长按存图、
  再去扫一扫里选相册 —— 中间掉一半人。直接把链接写在正文里，
  点一下就进群确认页，转化路径短得多。
  另有一条硬限制：图片发帖要走 CLI 的**分片上传协议**（`apply_media_upload`
  + `sliceupload`），那是 CLI 自己用 Go 实现的，MCP 直连通道没有这个能力；
  而我们的多号轮换全建立在 MCP 直连上（每个号一份 token 单独发），
  换成 CLI 就等于把多号废掉。所以「解码成链接」不是妥协，是唯一正解。

解码器用 `zxing-cpp`：对**带中心 logo、圆点、彩色**的二维码识别率明显好于
OpenCV 自带的 `QRCodeDetector`（实测那种码 OpenCV 常解不出，被误判成"图糊"）。
它需要一张图 → 用 Pillow 读像素（`zxingcpp` 不接受文件路径，只收二维/三维缓冲）。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

#: 群里能用的链接形态（**只用来提示，不用来拦截** —— 拦截会把新形态挡在门外）
GROUP_URL_HINTS = (
    "qun.qq.com",          # QQ 群官方加群链接
    "qm.qq.com/q/",        # 老版群分享短链
    "qq.com/qun",
    "mqqapi://",
    "tim.qq.com",
)

#: 超过这个大小就不是"一张二维码截图"了，直接拒（别让 50MB 的图把界面卡死）
MAX_QR_BYTES = 8 * 1024 * 1024


class QrError(RuntimeError):
    """二维码读不出来（图糊 / 不是二维码 / 缺依赖）。文案要能直接给人看。"""


@dataclass(slots=True)
class InviteLine:
    """最终要塞进帖子的那一行。"""

    text: str = ""          #: 完整文案（**不含**前面的 👥，那由 composer 加）
    url: str = ""           #: 生效的群链接（空 = 只有文案）
    source: str = ""        #: url / qr / text / none —— 给界面显示"这链接哪来的"
    warning: str = ""       #: 不像群链接之类的提醒（不阻止保存）

    @property
    def empty(self) -> bool:
        return not self.text


def decode_qr(path: str | Path) -> str:
    """把二维码图片解成文本。解不出就抛 `QrError`（带人话原因）。"""
    p = Path(path)
    if not p.is_file():
        raise QrError(f"找不到图片：{p}")
    size = p.stat().st_size
    if size <= 0:
        raise QrError("图片是空的")
    if size > MAX_QR_BYTES:
        raise QrError(f"图片太大（{size // 1024 // 1024} MB），请裁到只留二维码")
    try:
        import zxingcpp
    except Exception as exc:  # noqa: BLE001
        raise QrError(
            "缺少二维码解码组件（zxing-cpp），请直接把群链接粘进来") from exc
    try:
        from PIL import Image
    except Exception as exc:  # noqa: BLE001
        raise QrError("缺少图片解码组件（Pillow），请直接把群链接粘进来") from exc

    try:
        with Image.open(p) as im:
            im.load()
            # 转灰度再解：带底图/彩色码的识别率更高，也更省内存
            rs = zxingcpp.read_barcodes(im.convert("L"))
    except Exception as exc:  # noqa: BLE001
        raise QrError(f"读图失败：{type(exc).__name__}: {exc}") from exc

    if not rs:
        raise QrError("这张图里没找到二维码（糊了 / 截太小 / 只是群头像截图）")
    for r in rs:
        txt = (r.text or "").strip()
        if txt:
            return txt
    raise QrError("二维码解出来是空的")


def looks_like_group_url(url: str) -> bool:
    u = (url or "").strip().lower()
    return bool(u) and any(h in u for h in GROUP_URL_HINTS)


def _join(caption: str, url: str) -> str:
    cap = (caption or "").strip()
    u = (url or "").strip()
    if not u:
        return cap
    if not cap:
        return f"想第一时间拿到新资源？加群 {u}"
    # 文案已经自带链接就别重复贴一遍（用户可能把整句写进了 PUBLISH_GROUP_INVITE）
    if u in cap:
        return cap
    return f"{cap} {u}"


def resolve(caption: str = "", url: str = "", qr_path: str = "") -> InviteLine:
    """按优先级决定最终那一行。**永不抛异常** —— 解不出二维码就退回文案。"""
    cap = (caption or "").strip()
    u = (url or "").strip()
    if u:
        line = _join(cap, u)
        return InviteLine(text=line, url=u, source="url",
                          warning="" if looks_like_group_url(u)
                          else "这条链接不像 QQ 群链接，确认一下会不会被读者当成网盘链")

    q = (qr_path or "").strip()
    if q:
        try:
            txt = decode_qr(q)
        except QrError as exc:
            return InviteLine(text=cap, url="", source="text",
                              warning=f"二维码没读出来（{exc}），这条只发了文案")
        line = _join(cap, txt)
        warn = "" if looks_like_group_url(txt) else (
            f"二维码里的内容不是群链接：{txt[:40]}")
        # 二维码里是纯群号（一串数字）也能用：写成「群号 123」让人搜得到
        if txt.isdigit():
            line = f"{cap} QQ群 {txt}" if cap else f"想第一时间拿到新资源？QQ群 {txt}"
            warn = ""
        return InviteLine(text=line, url=txt, source="qr", warning=warn)

    return InviteLine(text=cap, url="", source="text" if cap else "none")
