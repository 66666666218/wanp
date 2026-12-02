# -*- coding: utf-8 -*-
"""贴吧滑块墙：识别 + 就地求解 + 发帖流程自愈。

## 这组测试钉的是什么

2026-11-25 发现的链路断点，修完之后必须保证三件事不再回退：

1. **"墙"的判据是单一来源** —— `app/infra/tieba_slider.WALL_MARKERS`
   与 `app/adapters/tieba._SLIDER_MARKERS` 必须是同一份。
   两边各写一份的直接后果：求解器判"页面上还有墙"、适配器判"没墙"，
   一次成功的自愈会被报成"入口没找到(选择器漂移)"。
2. **求解失败必须是"这次不可用"，不是"账号有病"** —— 返回 ok=False 时
   只带 note，不抛异常、不改状态。
3. **撞墙分支必须在 `if why:` 之前独立处理** —— 解墙成功后 `why` 变 `""`，
   若还留在 `if why:` 块里，会一路落到"入口没找到"分支。

浏览器/ONNX 全部打桩，纯逻辑跑。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.infra import tieba_slider as ts  # noqa: E402


class _FakeLocator:
    def __init__(self, page):
        self._page = page

    @property
    def first(self):
        return self

    def count(self) -> int:
        return self._page.locator_count

    def screenshot(self, path: str) -> None:
        Path(path).write_bytes(b"png")

    def bounding_box(self):
        return self._page.handle_box

    def click(self) -> None:
        self._page.clicks += 1
        if self._page.click_hook is not None:
            self._page.click_hook()


class _FakeMouse:
    def __init__(self, page):
        self._page = page

    def move(self, x, y, steps=1):
        self._page.moves.append((round(x, 1), round(y, 1)))

    def down(self):
        self._page.down += 1

    def up(self):
        self._page.up += 1


class _FakePage:
    """够用的假 page：dump 由 `info` 决定，拖动只记账。"""

    def __init__(self, info, *, locator_count=1, handle_box=None):
        self.info = info
        self.locator_count = locator_count
        self.handle_box = handle_box or {"x": 40, "y": 300, "width": 40, "height": 40}
        self.moves: list[tuple[float, float]] = []
        self.down = 0
        self.up = 0
        self.clicks = 0
        self.click_hook = None
        self.mouse = _FakeMouse(self)
        self._info_calls = 0

    def evaluate(self, _js):
        return self.info

    def locator(self, _sel):
        return _FakeLocator(self)

    def wait_for_timeout(self, _ms):
        return None

    def screenshot(self, path):
        return path

    def content(self):
        return self.info.get("text", "")


def _wall_info():
    return {
        "imgs": [
            {"cls": "passMod_puzzle-background", "src": "", "rect": {"x": 20, "y": 100, "w": 300, "h": 150}},
            {"cls": "passMod_puzzle-block", "src": "", "rect": {"x": 30, "y": 130, "w": 50, "h": 50}},
        ],
        "clickables": [],
        "text": "百度安全验证 请完成下方验证后继续操作",
        "url": "https://wappass.baidu.com/static/captcha/tuxing.html",
    }


def _clean_info():
    return {"imgs": [], "clickables": [], "text": "考研吧", "url": "https://tieba.baidu.com/f?kw=考研"}


# ---------------------------------------------------------------- 判据单一来源
def test_wall_markers_is_single_source():
    """适配器必须引用模块里的常量，不许自己再写一份。"""
    from app.adapters import tieba

    assert tieba._SLIDER_MARKERS is ts.WALL_MARKERS


def test_is_wall_reads_markers():
    assert ts.is_wall("<title>百度安全验证</title>")
    assert ts.is_wall("请完成下方验证后继续操作")
    assert ts.is_wall("滑动完成拼图")
    assert not ts.is_wall("考研吧 首页 精华")
    assert not ts.is_wall("")
    assert not ts.is_wall(None)


# ---------------------------------------------------------------- 求解失败路径
def test_solve_without_puzzle_elements_reports_note():
    out = ts.solve(_FakePage({"imgs": [], "clickables": [], "text": "", "url": ""}))
    assert out["ok"] is False
    assert "找不到拼图背景" in out["note"]


def test_solve_gives_up_on_low_confidence(monkeypatch, tmp_path):
    """置信度不够就放弃，绝不拿猜的 dx 去撞风控。"""
    monkeypatch.setattr(
        "app.infra.captcha_gap.gap_from_image",
        lambda png, **kw: {"x": 100.0, "confidence": 0.35, "engine": "onnx", "why": ""},
    )
    out = ts.solve(_FakePage(_wall_info()), screens_dir=tmp_path)
    assert out["ok"] is False
    assert out["dx"] == 0.0
    assert "放弃" in out["note"]


def test_solve_skips_drag_when_dx_out_of_range(monkeypatch, tmp_path):
    """dx 超出轨道宽度 = 算错了，不拖（宁可放弃也不乱试）。"""
    monkeypatch.setattr(
        "app.infra.captcha_gap.gap_from_image",
        lambda png, **kw: {"x": 9999.0, "confidence": 0.99, "engine": "onnx", "why": ""},
    )
    page = _FakePage(_wall_info())
    out = ts.solve(page, screens_dir=tmp_path)
    assert out["ok"] is False
    assert page.down == 0, "dx 不合理时不许按下鼠标"


# ---------------------------------------------------------------- 求解成功路径
def test_solve_drags_and_detects_pass(monkeypatch, tmp_path):
    """识出缺口 → 拖一次 → 页面不再像验证页 → ok=True。"""
    monkeypatch.setattr(
        "app.infra.captcha_gap.gap_from_image",
        lambda png, **kw: {"x": 160.0, "confidence": 0.95, "engine": "onnx", "why": ""},
    )
    calls = {"n": 0}
    page = _FakePage(_wall_info())

    # 第一次 dump 是验证页，之后（拖完）是干净页
    def _evaluate(_js):
        calls["n"] += 1
        return _wall_info() if calls["n"] == 1 else _clean_info()

    page.evaluate = _evaluate
    out = ts.solve(page, screens_dir=tmp_path)
    assert out["ok"] is True
    assert page.down == 1 and page.up == 1, "只许拖一次"
    assert out["dx"] > 0


def test_solve_reports_still_wall_when_nothing_changes(monkeypatch, tmp_path):
    """拖完还在验证页 → ok=False 且说明原因（上层据此立冷却）。"""
    monkeypatch.setattr(
        "app.infra.captcha_gap.gap_from_image",
        lambda png, **kw: {"x": 160.0, "confidence": 0.95, "engine": "onnx", "why": ""},
    )
    out = ts.solve(_FakePage(_wall_info()), screens_dir=tmp_path)
    assert out["ok"] is False
    assert "仍在验证页" in out["note"]


def _passed_info():
    """2026-11-25 真号过关后的 dump（照抄那次工具打印的 text）。

    ★ 关键：过关后验证框的**外壳文案没消失**，背景图元素也还挂着（下面压着
      绿勾遮罩）。只按 `is_wall()` 判就会把这次真实过关报成失败。
    """
    info = _wall_info()
    info["text"] = "百度安全验证 请完成下方验证后继续操作 验证通过"
    return info


def test_solve_treats_pass_marker_as_success(monkeypatch, tmp_path):
    """过关文案优先于墙特征：外壳还在也算过关，不许判假红。

    这条钉的是 2026-11-25 16:27 的实战：dx=144 conf=0.959，拖动后页面就是
    绿勾 +「验证通过」，`solve()` 却返 ok=False —— 主流程据此记 `env:` +
    4h 冷却，把"墙已破"写成"墙还在"。
    """
    monkeypatch.setattr(
        "app.infra.captcha_gap.gap_from_image",
        lambda png, **kw: {"x": 160.0, "confidence": 0.95, "engine": "onnx", "why": ""},
    )
    calls = {"n": 0}
    page = _FakePage(_wall_info())

    def _evaluate(_js):
        calls["n"] += 1
        return _wall_info() if calls["n"] == 1 else _passed_info()

    page.evaluate = _evaluate
    out = ts.solve(page, screens_dir=tmp_path)
    assert out["ok"] is True, "过关文案在、外壳也在，必须判过关"
    assert page.down == 1 and page.up == 1, "只许拖一次"


def test_passed_marker_is_narrow():
    """「验证通过」之外不许放宽，否则会拿别的页面的字样当过关。"""
    assert ts.passed("百度安全验证 请完成下方验证后继续操作 验证通过")
    assert not ts.passed("百度安全验证 请完成下方验证后继续操作 请向右滑动完成拼图")
    assert not ts.passed("")
    assert not ts.passed(None)


# ---------------------------------------------------------------- 旋转码（2026-11-26）
def _rotate_info():
    """2026-11-26 10:31 真号实证：旋转码页没有 puzzle-background/block。

    文案「拖动左侧滑块使图片为正」，圆形图，imgs 里只有装饰图 —— 缺口求解器
    在这里报"找不到拼图背景"不是 bug，是题型换了。
    """
    return {
        "imgs": [
            {"cls": "passMod_rotate-img", "src": "", "rect": {"x": 480, "y": 260, "w": 118, "h": 118}},
        ],
        "clickables": [],
        "text": ("百度安全验证 请完成下方验证后继续操作 图片由AI生成 "
                 "拖动左侧滑块使图片为正 扫码验证 | 意见反馈 | 刷新"),
        "url": "https://wappass.baidu.com/static/captcha/xuanzhuan.html",
    }


def test_is_rotate_reads_markers():
    assert ts.is_rotate("拖动左侧滑块使图片为正")
    assert not ts.is_rotate("请向右滑动完成拼图")
    assert not ts.is_rotate("")
    assert not ts.is_rotate(None)


def test_solve_rerolls_rotate_then_solves_gap(monkeypatch, tmp_path):
    """旋转码页 → 点「刷新」换成缺口拼图 → 正常求解拖动。

    钉的是 2026-11-26 的主流程断点：旋转码页直接报"找不到拼图背景"记 env:
    24h，而页面明明自带刷新控件可以换题。
    """
    monkeypatch.setattr(
        "app.infra.captcha_gap.gap_from_image",
        lambda png, **kw: {"x": 160.0, "confidence": 0.95, "engine": "onnx", "why": ""},
    )
    page = _FakePage(_rotate_info())
    state = {"info": _rotate_info()}
    page.click_hook = lambda: state.update(info=_wall_info())

    def _evaluate(_js):
        if page.up:  # 拖完松手后页面变干净
            return _clean_info()
        return state["info"]

    page.evaluate = _evaluate
    out = ts.solve(page, screens_dir=tmp_path)
    assert page.clicks == 1, "旋转码页应点一次刷新换题"
    assert out["ok"] is True
    assert out.get("rerolls") == 1
    assert page.down == 1 and page.up == 1, "换到拼图后拖一次"


def test_solve_gives_up_when_reroll_keeps_rotate(tmp_path):
    """刷新两次仍是旋转码 → 放弃，绝不拿瞎猜的角度去拖。"""
    page = _FakePage(_rotate_info())
    out = ts.solve(page, screens_dir=tmp_path)
    assert out["ok"] is False
    assert "仍未换成拼图" in out["note"]
    assert page.down == 0 and page.up == 0, "没求出答案不许拖"
    assert page.clicks == ts.MAX_REROLLS


def test_solve_gives_up_when_no_refresh_control(tmp_path):
    """旋转码页但刷新控件点不到 → 说明卡点后放弃，不误报成"找不到拼图"。"""
    page = _FakePage(_rotate_info(), locator_count=0)
    out = ts.solve(page, screens_dir=tmp_path)
    assert out["ok"] is False
    assert "刷新控件" in out["note"]
    assert page.clicks == 0


# ---------------------------------------------------------------- 截图绿标判据（2026-11-26）
def _shot_with_green_mark(path, *, green=True):
    """造一张过关截图：灰底 +（绿圆标）或（暗棕榈色干扰块）。"""
    import cv2
    import numpy as np

    img = np.full((400, 300, 3), 120, dtype=np.uint8)
    if green:
        cv2.circle(img, (150, 100), 24, (60, 170, 70), -1)      # BGR 亮绿
    else:
        cv2.rectangle(img, (100, 60), (220, 160), (45, 60, 50), -1)  # 暗橄榄绿
    cv2.imwrite(str(path), img)


def test_pass_from_shot_detects_green_mark(tmp_path):
    """过关绿勾画在图里、innerText 抓不到时，截图绿标必须兜底。

    钉 2026-11-26 11:24 实战：dx=163 拖完页面就是绿勾+验证通过（画在遮罩图里），
    文本判据报 ok=False，主流程差点又记一次假红。
    """
    png = tmp_path / "pass.png"
    _shot_with_green_mark(png, green=True)
    assert ts._pass_from_shot(png) is True


def test_pass_from_shot_ignores_dark_photo_greens(tmp_path):
    """照片里的暗绿色块不许误判成过关绿标。"""
    png = tmp_path / "photo.png"
    _shot_with_green_mark(png, green=False)
    assert ts._pass_from_shot(png) is False


def test_pass_from_shot_handles_missing_file(tmp_path):
    assert ts._pass_from_shot(tmp_path / "nope.png") is False



# ---------------------------------------------------------------- 流程自愈
def test_publish_in_clears_wall_then_continues():
    """撞墙 → 解墙成功 → 继续开编辑器，必须**不**落进"入口没找到"。

    这是本次修的核心 bug：解墙成功后 why 变 ""，若仍留在 if why: 块里，
    会一路走到 no-editor 分支，把自愈报成选择器漂移。
    """
    from app.adapters import tieba as tb

    class _S:
        page = object()

        def move_mouse(self):
            pass

        def human_pause(self, *_a):
            pass

        def screenshot(self, tag):
            return f"/tmp/{tag}.png"

    seq = iter(["wall", ""])
    adapter = tb.TiebaAdapter()

    def _editor(s, forum):
        return next(seq)

    adapter._open_editor = _editor
    # 后续流程第一站是 _ensure_forum，返回 False 就会走"选吧失败"分支——
    # 那说明确实越过了墙，只是后面流程没走完，正是本测试要证明的。
    adapter._ensure_forum = lambda s, forum: False
    import app.adapters.tieba as mod

    cleared = {"ok": True, "note": "已通过验证页", "dx": 120.0, "confidence": 0.95}
    orig = mod._try_clear_wall
    mod._try_clear_wall = lambda s, url: cleared
    try:
        res = adapter._publish_in(_S(), "考研吧", "标题", "正文")
    finally:
        mod._try_clear_wall = orig
    assert "滑块墙" not in (res.error or ""), "解墙成功后不该再报墙"
    assert "入口没找到" not in (res.error or ""), \
        "解墙成功后必须继续流程，不能落进 no-editor"
    # 走到了选吧阶段 → 说明墙确实被越过（后续失败是桩不够，不是墙）
    assert "选吧" in (res.error or "")
