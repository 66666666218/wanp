# -*- coding: utf-8 -*-
"""百度安全验证（滑块/拼图）墙：识别 + 现场求解。

## 为什么单独成一模块

2026-11-25 复盘 11-24 那次贴吧失败，发现链路里有个**断点**：

    协议路 cmd=309730 回 224011（要验证码）
      → `_publish_via_protocol` 返回 None（11-24 改的"交浏览器兜底"）
      → 浏览器打开吧页，整页被百度安全验证盖住
      → `_publish_in` 判 `wall`，**直接失败**
      → 记一条 `env:出口被百度安全验证拦截`，立 4h 冷却

而同一份仓库里 `tools/tieba_slide_solve.py` 早就能解这种拼图（本地 ONNX
缺口识别 conf≈0.95 + 拟人轨迹），只是它是**独立脚本**：自己重新触发一次
写请求拿票据、再开浏览器解。主流程撞墙时根本不知道有这套东西。

于是同一个"墙"，工具里是可解的题，主流程里是不可解的故障。本模块把求解
逻辑抽出来，让两边共用一份 DOM 判据、一份拖动曲线 —— 主流程撞墙时页面
**已经在验证页**，比工具还省一次写请求，可以直接就地解。

## 口径

- 缺口判据只认 `app.infra.captcha_gap`（captcha-recognizer ONNX），
  置信度 < 0.8 就放弃，绝不拿猜的答案去撞风控。
- 位移 = 缺口左缘 − 滑块块初始偏移（都对到 CSS 像素）。截图是渲染像素，
  设备像素比不是 1 时按 `图宽/CSS宽` 换算，不硬当 1:1。
- 拖动轨迹用 `app.infra.human_track`（峰值 75%、y 漂移 ≤6px、约 4% 静止帧）。
- **不重试**：一次求解只拖一次。拖完没过就老实返回 False，让上层记冷却；
  连拖三次只会把出口打得更脏。
"""
from __future__ import annotations

import random
import time
from pathlib import Path

#: 百度安全验证页的稳定文案特征（2026-11-04 真号实证，2026-11-24 复现）。
#: ★ 单一来源：`app/adapters/tieba.py` 的 `_SLIDER_MARKERS` 从这里取，
#:   不许两边各写一份 —— 改一处漏一处就会出现"这里判墙、那里判没墙"。
WALL_MARKERS = ("百度安全验证", "请完成下方验证后继续操作", "滑动完成拼图")

#: ★ 过关证据（2026-11-25 真号实证）。**不能只用 WALL_MARKERS 判"墙还在"**：
#:   验证框过关后那个外壳并不消失，`text` 仍是「百度安全验证 请完成下方验证后
#:   继续操作 **验证通过**」，背景图元素也还挂着(底下压着绿勾遮罩)。于是
#:   `is_wall()` 恒真 → 一次真实的过关被报成 ok=False → 主流程记 `env:` +
#:   4h 冷却，把"墙已破"写成"墙还在"（假红比报错贵）。
#:   实测那一发：dx=144 conf=0.959 拖完页面就是绿勾+「验证通过」，判 ok=False。
PASS_MARKERS = ("验证通过",)

#: 页面上拼图与滑块块的 class 特征（passMod 组件）
_BG_HINT = "puzzle-background"
_BLOCK_HINT = "puzzle-block"

#: ★ 旋转码页特征（2026-11-26 10:31 真号实证）：圆形图 +「拖动左侧滑块使图片
#:   为正」，页面上**没有** puzzle-background/puzzle-block —— 缺口求解器报
#:   "找不到拼图背景"不是 bug，是题型换了。旋转码本地没有可信解（自研启发式
#:   实测 111° vs 真值 180°，已弃），所以策略是**点页面自带的「刷新」换题**：
#:   换成缺口拼图就走下面已验证的 ONNX 路；换不出来就老实放弃，不拿瞎猜的
#:   角度去撞风控（纪律：求不到答案不给答案）。
ROTATE_MARKERS = ("使图片为正",)

#: ★ 2026-11-28 实证的第二种本地无解题型：「拖动滑块匹配曲线」
#:   （页面 text='百度安全验证 校验失败，请再试一次 拖动滑块匹配曲线 刷新'）。
#:   这时页面上 img 只有背景、没有 puzzle-background/puzzle-block，缺口求解器
#:   必然空手而归。与旋转码同样处理：点「刷新」换题，换出拼图再走 ONNX。
TRACK_MARKERS = ("拖动滑块匹配曲线",)

#: 刷新控件候选（2026-11-26 实证页面文案「扫码验证 | 意见反馈 | 刷新」）
_REFRESH_CANDIDATES = ("text=刷新", "[class*='refresh']", "text=换一张")

#: 旋转码页最多点几次刷新换题。多了会把出口打得更脏，且票据可能一次作废。
MAX_REROLLS = 2

#: 求不到缺口时不给答案（上游据此放弃拖动）
MIN_CONFIDENCE = 0.8

_DUMP_JS = r"""() => {
  const box = el => { const r = el.getBoundingClientRect();
    return {x: Math.round(r.x), y: Math.round(r.y),
            w: Math.round(r.width), h: Math.round(r.height)}; };
  const imgs = [];
  document.querySelectorAll('img').forEach(el => imgs.push({
      cls: el.className || '', src: (el.currentSrc || el.src || '').slice(0, 160),
      rect: box(el)}));
  const clickables = [];
  document.querySelectorAll('[class*="slider"],[class*="slide"],[class*="btn"]')
    .forEach(el => { if (el.offsetParent !== null) clickables.push({
        tag: el.tagName, cls: el.className || '', rect: box(el)}); });
  let text = '';
  try { text = (document.body.innerText || '').replace(/\s+/g, ' ').slice(0, 300); }
  catch (e) {}
  return {imgs, clickables, text, url: location.href};
}"""


def is_wall(html: str | None) -> bool:
    """页面 HTML/文本里是否含百度安全验证特征。读不到一律 False。"""
    if not html:
        return False
    return any(m in html for m in WALL_MARKERS)


def passed(html: str | None) -> bool:
    """页面是否已给出**过关证据**。

    过关后验证框外壳文案仍在（`is_wall()` 还是 True），所以「过关」必须
    **优先级高于**「像验证页」——先看这一句，再判 still_wall。
    """
    if not html:
        return False
    return any(m in html for m in PASS_MARKERS)


def is_rotate(html: str | None) -> bool:
    """页面是否为**本地无解、可换题**的题型（旋转码 / 曲线匹配）。

    读不到一律 False —— 判不出题型就按原样报"找不到拼图元素"，
    不许把未知页当成可换题去点刷新。
    """
    if not html:
        return False
    return any(m in html for m in (*ROTATE_MARKERS, *TRACK_MARKERS))


def _reroll(page) -> bool:
    """点验证页自带的「刷新」换一张题，返回是否真的点成了。"""
    for sel in _REFRESH_CANDIDATES:
        try:
            loc = page.locator(sel)
            if loc.count():
                loc.first.click()
                page.wait_for_timeout(random.randint(1200, 1800))
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def dump(page) -> dict:
    """读一次页面元素。读不到返回空结构（调用方按"没看清"处理）。"""
    try:
        info = page.evaluate(_DUMP_JS) or {}
    except Exception:  # noqa: BLE001
        return {"imgs": [], "clickables": [], "text": "", "url": ""}
    info.setdefault("imgs", [])
    info.setdefault("clickables", [])
    info.setdefault("text", "")
    info.setdefault("url", "")
    return info


def _pick(info: dict) -> tuple[dict | None, dict | None]:
    bg = next((i for i in info["imgs"] if _BG_HINT in (i["cls"] or "")), None)
    blk = next((i for i in info["imgs"] if _BLOCK_HINT in (i["cls"] or "")), None)
    return bg, blk


_HANDLE_CANDIDATES = ("[class*='slider'] [class*='btn']",
                      "[class*='slide'] [class*='btn']",
                      ".passMod_slider",
                      "[class*='slider-btn']")


def _find_handle(page, info: dict) -> str:
    for sel in _HANDLE_CANDIDATES:
        try:
            if page.locator(sel).count():
                return sel
        except Exception:  # noqa: BLE001
            continue
    for c in info["clickables"]:
        r = c["rect"]
        if 20 <= r["w"] <= 70 and 20 <= r["h"] <= 70 and c["cls"]:
            return f"{c['tag'].lower()}.{c['cls'].split()[0]}"
    return ""


def _image_width(png: Path) -> int:
    """截图像素宽。PIL 不在时返回 0（调用方按 1:1 处理）。"""
    try:
        from PIL import Image

        with Image.open(png) as im:
            return int(im.width)
    except Exception:  # noqa: BLE001
        return 0


def drag(page, dx: float, *, x0: float, y0: float) -> None:
    """从 (x0,y0) 起按拟人轨迹拖 `dx` 像素并松开。

    抽成公开函数是为了让 `tools/tieba_slide_solve.py` 的**人工给 dx** 路径
    也走同一份曲线 —— 否则自动路径一套轨迹、人工路径另一套，调参时会发现
    "改了这个没改那个"，等于没单一来源。
    """
    from app.infra.human_track import human_track

    page.mouse.move(x0, y0)
    page.wait_for_timeout(random.randint(140, 280))
    page.mouse.down()
    page.wait_for_timeout(random.randint(60, 140))
    for ddx, ddy in human_track(dx):
        page.mouse.move(x0 + ddx, y0 + ddy, steps=1)
        time.sleep(random.uniform(0.012, 0.030))
    # 末端回弹（真人松手前的微调），幅度 0.6~1.6px
    back = random.uniform(0.6, 1.6)
    page.mouse.move(x0 + dx - back, y0, steps=2)
    page.wait_for_timeout(random.randint(150, 300))
    page.mouse.move(x0 + dx, y0, steps=2)
    page.wait_for_timeout(random.randint(100, 220))
    page.mouse.up()


def drag_touch(page, dx: float, *, x0: float, y0: float) -> None:
    """用 **CDP touch 事件**拖 `dx` 像素（移动端验证码只认真的触摸事件）。

    ★ 为什么要单独一条（2026-12-04 实测）：aiCode 票据页在移动端 UA 下渲染，
    wappass 那套 cap SDK 只挂 `touchstart/touchmove/touchend`，`page.mouse`
    发的是 mouse 事件 —— 拖完截图里滑块**回到起点**，等于这次拖动根本没被
    接收。必须走 `Input.dispatchTouchEvent`。

    轨迹来源与 mouse 版共用 `human_track()`，不另起一套曲线。
    """
    from app.infra.human_track import human_track

    cdp = page.context.new_cdp_session(page)
    try:
        def _send(kind: str, x: float, y: float) -> None:
            cdp.send("Input.dispatchTouchEvent", {
                "type": kind,
                "touchPoints": ([] if kind == "touchEnd"
                                else [{"x": x, "y": y, "id": 1}]),
            })

        _send("touchStart", x0, y0)
        page.wait_for_timeout(random.randint(60, 130))
        for ddx, ddy in human_track(dx):
            _send("touchMove", x0 + ddx, y0 + ddy)
            time.sleep(random.uniform(0.012, 0.030))
        back = random.uniform(0.6, 1.6)
        _send("touchMove", x0 + dx - back, y0)
        page.wait_for_timeout(random.randint(140, 280))
        _send("touchMove", x0 + dx, y0)
        page.wait_for_timeout(random.randint(90, 200))
        _send("touchEnd", x0 + dx, y0)
    finally:
        try:
            cdp.detach()
        except Exception:  # noqa: BLE001
            pass


def _handle_moved(page, handle: str, x_before: float) -> bool:
    """滑块是否真的被拖动了（用于判定鼠标事件有没有被 SDK 接收）。

    ★ 判不出来一律当"动过"：这个函数只用来决定**要不要补一次 touch**，
      不是过关判据。宁可少补一次，也不要在结构变化的页面上多拖一遍。
    """
    try:
        b = page.locator(handle).first.bounding_box()
        if not b:
            return True
        return abs((b["x"] + b["width"] / 2) - x_before) > 6
    except Exception:  # noqa: BLE001
        return True


def _pass_from_shot(png: str | Path) -> bool:
    """从过关截图里找**亮绿色圆标**（绿勾 + 验证通过图标）。

    ★ 2026-11-26 实测第二种假红：aiCode 票据页过关后，「验证通过」几个字
      画在图片遮罩层里，`innerText` 抓不到 —— 文本判据漏判（绿勾截图
      wall-after-1126-112451.png 为证）。文本判据失效时靠截图颜色兜底：
      高饱和高亮度的绿色块（圆标 ≥ 几百像素），棕榈树那种暗绿/浅绿轨道
      都够不到阈值。
    """
    try:
        import cv2

        img = cv2.imread(str(png))
        if img is None:
            return False
        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
        h, s, v = hsv[..., 0], hsv[..., 1], hsv[..., 2]
        mask = (h >= 35) & (h <= 85) & (s >= 120) & (v >= 140)
        return int(mask.sum()) >= 200
    except Exception:  # noqa: BLE001
        return False


def solve(page, *, screens_dir: str | Path | None = None,
          timeout_ms: int = 3000) -> dict:
    """在**当前已在验证页**的 page 上就地解一次拼图。

    返回 `{ok, dx, confidence, note, shot}`。语义：

    - `ok=True`  页面已经不像验证页了（文案特征消失 / URL 变了）——
                 调用方可以继续原流程（重新进吧页/开编辑器）。
    - `ok=False` 没解掉，`note` 说明卡在哪（找不到块/置信度低/拖完没过）。
                 **不代表账号有问题** —— 这条通道本次不可用而已。

    ★ 只拖一次。连拖会让出口更脏，且验证失败通常是一次性票据失效，重拖无效。
    """
    from app.infra.captcha_gap import drag_dx, gap_from_image

    out: dict = {"ok": False, "dx": 0.0, "confidence": 0.0, "note": "", "shot": ""}
    info = dump(page)
    bg, blk = _pick(info)
    # ★ 2026-11-28 修「初始加载中解空票」：AIcode 票据页的验证码 SDK 是动态
    #   加载的，刚 goto 进来时 puzzle-background/block 元素已存在但尺寸是 0x0
    #   （页面显示"加载中..."）。此时截图是空白、ONNX 必报 conf=0.000 ⇒ 白解
    #   一次，还把这张一次性票据用掉。必须先等 bg/blk 有实际渲染尺寸再解。
    #   判据用文本"加载中"而不是盲等：非 puzzle 题型（spin/track）没有 bg/blk，
    #   文本也不含"加载中"，第一轮就跳出，不影响原有分诊。
    for _ in range(20):
        if bg and blk and bg["rect"]["w"] > 60 and blk["rect"]["w"] > 8:
            break
        if "加载中" not in (info.get("text") or ""):
            break
        page.wait_for_timeout(700)
        info = dump(page)
        bg, blk = _pick(info)

    # ★ 题型分诊：缺口拼图直接往下走；旋转码 / 曲线匹配没有拼图元素是
    #   **正常形态**，先点「刷新」换题（最多 MAX_REROLLS 次），换不出缺口
    #   就放弃 —— 不猜角度、不猜曲线。过关态/未知页各走各的出口，不许误判。
    rerolls = 0
    while bg is None or blk is None:
        text = info.get("text", "")
        if passed(text):
            out["ok"] = True
            out["note"] = "页面已是过关态(未拖动)"
            return out
        if not is_rotate(text):
            out["note"] = ("页面上找不到拼图背景/滑块块"
                           f"(imgs={len(info['imgs'])} text={text[:60]!r})")
            return out
        if rerolls >= MAX_REROLLS:
            out["note"] = f"本地无解题型：刷新 {rerolls} 次仍未换成拼图，放弃拖动"
            return out
        if not _reroll(page):
            out["note"] = "本地无解题型：找不到刷新控件，放弃拖动"
            return out
        rerolls += 1
        info = dump(page)
        bg, blk = _pick(info)
    out["rerolls"] = rerolls

    out_dir = Path(screens_dir) if screens_dir else Path("data/screens")
    out_dir.mkdir(parents=True, exist_ok=True)
    png = out_dir / f"wall-bg-{time.strftime('%m%d-%H%M%S')}.png"

    cls = (bg["cls"] or "").split()[0]
    try:
        page.locator(f".{cls}").first.screenshot(path=str(png))
    except Exception as exc:  # noqa: BLE001
        out["note"] = f"背景图截图失败: {exc}"
        return out

    gap = gap_from_image(png)
    if gap["x"] is None or float(gap["confidence"]) < MIN_CONFIDENCE:
        out["confidence"] = float(gap["confidence"] or 0.0)
        out["note"] = f"缺口识别放弃: {gap['why'] or '低置信'}"
        return out
    out["confidence"] = float(gap["confidence"])

    # 图是渲染像素（含 DPR），DOM 是 CSS 像素 —— 按宽度比例换算
    img_w = _image_width(png)
    css_w = bg["rect"]["w"] or img_w or 1
    scale = (img_w / css_w) if img_w else 1.0
    gap_x_css = float(gap["x"]) / (scale or 1.0)
    block_offset = float(blk["rect"]["x"] - bg["rect"]["x"])
    dx = drag_dx(gap_x_css, block_offset)
    out["dx"] = dx
    if dx < 20 or dx > css_w - 20:
        out["note"] = f"dx={dx:.0f} 超出合理范围(0~{css_w:.0f})，不拖"
        return out

    handle = _find_handle(page, info)
    if not handle:
        out["note"] = "找不到滑块按钮"
        return out
    try:
        b = page.locator(handle).first.bounding_box()
    except Exception as exc:  # noqa: BLE001
        out["note"] = f"滑块定位失败: {exc}"
        return out
    if not b:
        out["note"] = "滑块不可见"
        return out

    x0 = b["x"] + b["width"] / 2
    y0 = b["y"] + b["height"] / 2
    before_url = info.get("url") or ""
    try:
        drag(page, dx, x0=x0, y0=y0)
    except Exception as exc:  # noqa: BLE001
        out["note"] = f"拖动异常: {exc}"
        return out
    # ★ 2026-12-04：移动端 UA 下 cap SDK 只监听 touch，mouse 拖了等于没拖
    #   （截图里滑块弹回起点）。判据是**滑块 DOM 有没有位移**，不是"有没有过关"
    #   —— 位移为 0 说明事件根本没进 SDK，这次票据还没被消耗，补一次 touch 是
    #   修同一个动作，不是重试。
    out["drag"] = "mouse"
    if not _handle_moved(page, handle, x0):
        out["drag"] = "touch"
        try:
            drag_touch(page, dx, x0=x0, y0=y0)
        except Exception as exc:  # noqa: BLE001
            # 补拖失败不改结论：mouse 那次已经发出去了，过没过由下面的
            # 页面判据决定。这里只记账，不把一次可能的成功判成失败。
            out["drag"] = "mouse(touch失败:%s)" % type(exc).__name__

    # ★ 2026-11-26 修「判早了」：拖完页面常先转「加载中...」（过场动画/下一题
    #   加载/过关跳转），11-26 11:17 实测拖完 3s 就 dump，把一次可能已过的验证
    #   判成"仍在验证页"。改为**等文本稳定再判**：含「加载中」就继续等，最多
    #   再等 ~8s；假 page（wait_for_timeout 是 noop、文本不变）第一轮就跳出，
    #   行为与旧版一致。
    after = dump(page)
    for _ in range(10):
        after_text = after.get("text", "")
        if "加载中" not in after_text:
            break
        page.wait_for_timeout(800)
        after = dump(page)

    page.wait_for_timeout(timeout_ms)
    # ★ 2026-11-28 修「截图判绿标永远失效」：Playwright 的 page.screenshot()
    #   返回 **bytes**，str(bytes) 得到 "b'\x89PNG...'" 这一长串——旧代码把它
    #   当路径塞进 out["shot"]，cv2.imread 拿这个伪路径读不到图，
    #   `_pass_from_shot()` 恒 False（还有 348KB 的 imread 警告刷屏）。
    #   亲眼实证：AIcode 票据页拖动已 pass:true、objc:jsAiCodeBack 已回传 stk，
    #   solve 却报 ok=False「拖完仍在验证页」。必须落盘后把**真实路径**交出去。
    try:
        shot_path = out_dir / f"wall-after-{time.strftime('%m%d-%H%M%S')}.png"
        page.screenshot(path=str(shot_path))
        out["shot"] = str(shot_path)
    except Exception:  # noqa: BLE001
        pass

    after_text = after.get("text", "")
    # ★ 先认"过关证据"，再判"还在验证页"：过关后外壳文案仍在（见 PASS_MARKERS
    #   注释），顺序反了就会把绿勾判成失败。
    if passed(after_text):
        out["ok"] = True
        out["note"] = "已通过验证页(过关文案)"
        return out
    # ★ 文本没带过关字样时再问一次截图：过关提示画在图里的题型（2026-11-26
    #   aiCode 票据页实证）靠绿标兜底，别把真过关判成假红。
    if out.get("shot") and _pass_from_shot(out["shot"]):
        out["ok"] = True
        out["note"] = "已通过验证页(截图绿标)"
        return out
    still_wall = is_wall(after_text) or bool(_pick(after)[0])
    if still_wall and (after.get("url") or "") == before_url:
        out["note"] = f"拖完仍在验证页(text={after_text[:60]!r})"
        return out

    out["ok"] = True
    out["note"] = "已通过验证页"
    return out
