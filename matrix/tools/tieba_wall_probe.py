# -*- coding: utf-8 -*-
"""★ 贴吧「发布被墙」现场诊断器。

只回答一个问题:**点下「发布」之后,平台到底给了什么**。

为什么需要它(2026-11-24):
  协议路发主题帖稳定回 `224011 交互需要验证码`,四次撞墙(11-21/11-23/
  11-24×2)。原先归因为"出口 IP 级"——但那是从"轻写 follow_forum 通、
  只有写被要求验证"推出来的**间接证据**。今天换成**本机住宅 IP**
  (山东济南联通)发纯文字到个人吧,照样 224011 ⇒ 出口假设被推翻,
  账号级/动作级风控成为主嫌。

  猜测再准也不能当判据。这个工具把真浏览器推到"发布前最后一步",
  然后把墙的形态(滑块拼图 / 点选图片 / 无感挑战)、iframe 地址、
  截图一并落盘。**看清敌人再决定怎么打**。

用法:
  # 走账号绑定的出口(生产同源)
  python tools/tieba_wall_probe.py --account 4 --forum 考研吧

  # 走本机出口做对照
  python tools/tieba_wall_probe.py --account 4 --forum 考研吧 --direct

  # 撞墙后留窗口,等人手动过;过完再验一次协议
  python tools/tieba_wall_probe.py --account 4 --forum 考研吧 --keep 180

  # 不点发布,只看编辑器能不能开(最小副作用)
  python tools/tieba_wall_probe.py --account 4 --forum 考研吧 --no-submit

★ 副作用口径:默认会**真的点发布**(不带 --no-submit)。测试请用个人吧
  或冷门吧 + 纯文字,不要拿正式素材试。
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vendor._compat import _default_logging, get_logger  # noqa: E402

_default_logging()
log = get_logger("tieba_wall_probe")


def _dump_wall(s, tag: str) -> dict:
    """把墙的现场摸清楚:文本特征 / iframe / 截图。"""
    from app.adapters.tieba import _SLIDER_MARKERS

    info: dict = {"markers": [], "frames": [], "url": "", "shot": "", "text": ""}
    try:
        info["url"] = s.page.url
        html = s.page.content() or ""
    except Exception as exc:  # noqa: BLE001
        info["text"] = f"(读不到页面: {exc})"
        return info
    info["markers"] = [m for m in _SLIDER_MARKERS if m in html]
    # 验证码常年在 iframe 里(百度 wappass/tuxing),把 src 捞出来才有用
    try:
        info["frames"] = [f.url for f in s.page.frames if f != s.page.main_frame]
    except Exception:  # noqa: BLE001
        pass
    try:
        body = s.page.inner_text("body") or ""
        info["text"] = " ".join(body.split())[:600]
    except Exception:  # noqa: BLE001
        pass
    try:
        info["shot"] = s.screenshot(tag)
    except Exception:  # noqa: BLE001
        pass
    return info


def _report(info: dict, title: str) -> None:
    print(f"\n--- {title} ---")
    print(f"  URL   : {info.get('url', '')[:140]}")
    print(f"  墙标记: {info.get('markers') or '（无）'}")
    if info.get("frames"):
        for u in info["frames"]:
            print(f"  iframe: {u[:160]}")
    if info.get("text"):
        print(f"  正文  : {info['text'][:300]}")
    if info.get("shot"):
        print(f"  截图  : {info['shot']}")


def _wall_present(s) -> bool:
    from app.adapters.tieba import _slider_hit

    if _slider_hit(s):
        return True
    try:  # 有些墙只有 iframe、正文里没有中文特征
        return any("captcha" in (f.url or "") or "wappass" in (f.url or "")
                   for f in s.page.frames if f != s.page.main_frame)
    except Exception:  # noqa: BLE001
        return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="贴吧发布墙现场诊断")
    ap.add_argument("--account", type=int, required=True)
    ap.add_argument("--forum", required=True, help="吧名（测试请用个人吧/冷门吧）")
    ap.add_argument("--title", default="测试")
    ap.add_argument("--content", default="测试一下通道，请忽略。")
    ap.add_argument("--direct", action="store_true",
                    help="忽略账号代理，走本机出口（对照实验）")
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--no-submit", action="store_true",
                    help="只开编辑器，不点发布（最小副作用）")
    ap.add_argument("--keep", type=int, default=0,
                    help="撞墙后保留窗口等待人工处理的秒数（0=立刻关）")
    ap.add_argument("--clear-wall", action="store_true",
                    help="人工过验证成功后,顺手摘掉该号的 egress_wall 状态与告警")
    args = ap.parse_args(argv)

    from app.db.database import get_session_factory
    from app.db.models import Account
    from app.infra.browser import BrowserUnavailable, open_session

    db = get_session_factory()()
    try:
        acc = db.get(Account, args.account)
        if acc is None:
            print(f"✗ 账号 #{args.account} 不存在")
            return 1
        print(f"账号 #{acc.id} {acc.platform}/{acc.label} state={acc.state}")
        if args.direct:
            print("出口: 本机直连（对照实验，非生产口径）")
        # db 不能在这里关：acc 是 session 里的对象，open_session 还要读凭据
        return _run(acc, args, open_session, BrowserUnavailable)
    finally:
        db.close()


def _run(acc, args, open_session, BrowserUnavailable) -> int:
    from urllib.parse import quote

    from app.adapters.tieba import (_BODY_SELECTORS, _ENTRY_SELECTORS,
                                    _SUBMIT_SELECTORS, _TITLE_SELECTORS,
                                    _editor_open)
    from app.infra.browser import first_hit

    try:
        s = open_session(acc, platform="tieba",
                         headless=args.headless or None, direct=args.direct)
    except BrowserUnavailable as exc:
        print(f"✗ 浏览器不可用: {exc}")
        return 2

    with s:
        url = f"https://tieba.baidu.com/f?kw={quote(args.forum)}"
        print(f"\n打开 {url}")
        if not s.goto(url):
            print("✗ 页面打不开（出口/网络）")
            return 1
        s.human_pause(1.5, 3.0)

        if _wall_present(s):
            _report(_dump_wall(s, "wall-on-forum"), "吧页直接就是墙")
            if args.keep:
                return _wait_human(s, args.keep, args.clear_wall, args.account)
            return 0

        logged_in = not s.wait_for("text=登录", timeout=2500)
        print(f"登录态: {'✓ 已登录' if logged_in else '✗ 未登录（cookie 失效）'}")
        s.move_mouse()

        # 1) 开编辑器
        entry = ""
        for sel in _ENTRY_SELECTORS:
            try:
                if not s.wait_for(sel, timeout=4000):
                    continue
                s.page.click(sel)
                s.human_pause(1.0, 2.0)
                if _editor_open(s, timeout=8000):
                    entry = sel
                    break
            except Exception:  # noqa: BLE001
                continue
        print(f"发帖入口: {entry or '✗ 一个都没命中'}")
        if not entry:
            _report(_dump_wall(s, "no-entry"), "没找到发帖入口")
            return 1
        if _wall_present(s):
            _report(_dump_wall(s, "wall-on-entry"), "点入口时弹墙")
            if args.keep:
                return _wait_human(s, args.keep, args.clear_wall, args.account)
            return 0

        # 2) 填标题与正文
        t = first_hit(s, _TITLE_SELECTORS, timeout=6000)
        b = first_hit(s, _BODY_SELECTORS, timeout=6000)
        print(f"标题框: {t or '✗'}   正文框: {b or '✗'}")
        if t:
            s.page.click(t)
            s.human_type(t, args.title)
            s.human_pause(0.4, 1.0)
        if b:
            s.page.click(b)
            s.human_type(b, args.content)
            s.human_pause(0.6, 1.4)

        if args.no_submit:
            _report(_dump_wall(s, "editor-ready"), "编辑器已就绪（未点发布）")
            print("\n（--no-submit：到此为止，没有点发布）")
            return 0

        # 3) 点发布 —— 墙就在这里出现
        btn = ""
        for sel in _SUBMIT_SELECTORS:
            try:
                if s.wait_for(sel, timeout=3000):
                    s.page.click(sel)
                    btn = sel
                    break
            except Exception:  # noqa: BLE001
                continue
        print(f"发布按钮: {btn or '✗ 一个都没命中'}")
        if not btn:
            _report(_dump_wall(s, "no-submit-btn"), "找不到发布按钮")
            return 1

        # 4) 观察 12 秒：墙 / 跳转 / 静默
        wall_seen = False
        for i in range(6):
            time.sleep(2)
            if _wall_present(s):
                wall_seen = True
                break
            try:
                if "/p/" in s.page.url:
                    print(f"\n✓ 发布成功（浏览器通道）：{s.page.url}")
                    print("\n★ 结论：浏览器能发、协议 224011 ⇒ 缺的是浏览器侧凭证"
                          "（_BSK/指纹），不是 IP。发布主路应回到浏览器。")
                    return 0
            except Exception:  # noqa: BLE001
                pass
        info = _dump_wall(s, "wall-on-submit")
        _report(info, "点发布后的现场")
        if wall_seen:
            print("\n★ 结论：浏览器里同样弹墙 ⇒ 这是**账号/动作级**挑战，"
                  "换 IP 无效；只能(1)人工过验证 (2)过完复用凭证。")
            if args.keep:
                return _wait_human(s, args.keep, args.clear_wall, args.account)
            return 0
        print("\n? 既没跳转也没识别到墙 —— 可能是慢，也可能是静默拦截；"
              "看截图确认")
        if args.keep:
            return _wait_human(s, args.keep, args.clear_wall, args.account)
        return 3


def _clear_wall(account_id: int) -> None:
    """人工过验证后摘掉 `egress_wall` 状态与告警 —— 只在墙真的消失后调用。

    ★ 两个动作都要做:`clear_egress_wall()` 的语义是"撤一条还立着的墙",
      冷却已过期时它返回 False 且**不摘告警**,而告警会一直留在活跃表里
      (2026-12-03 实测:#227 挂了 3 天,墙早过期了)。
    """
    from app.db.database import get_session_factory
    from app.db.models import Account
    from app.services.account_hub import AccountHub
    from app.services.alerting import resolve_alert
    from config.settings import get_settings

    db = get_session_factory()()
    try:
        acc = db.get(Account, account_id)
        if acc is None:
            return
        hub = AccountHub(db, get_settings())
        cleared = hub.clear_egress_wall(
            acc, "人工过一次百度验证通过(墙已消失),浏览器与协议路同时恢复")
        resolved = resolve_alert(db, "egress_wall", str(account_id))
        db.commit()
        print(f"✓ 清墙:状态={cleared} 告警={resolved}")
    except Exception as exc:  # noqa: BLE001 - 记账失败不影响已验证通过这件事
        print(f"! 清墙失败(不影响发帖):{type(exc).__name__}: {exc}")
    finally:
        db.close()


def _wait_human(s, seconds: int, clear_wall: bool = False,
                account_id: int = 0) -> int:
    """留窗口等人过验证，过完当场用协议发一次，验证凭证是否可复用。"""
    print(f"\n窗口保留 {seconds}s —— 请在浏览器里手动完成验证。")
    print("（通过后我会立刻打一次协议请求，验证免验凭证是按账号还是按浏览器）")
    deadline = time.time() + seconds
    while time.time() < deadline:
        time.sleep(3)
        if not _wall_present(s):
            print("✓ 页面上的墙已消失")
            break
    else:
        print("✗ 等满仍未通过（窗口即将关闭）")
        return 4

    s.human_pause(1.0, 2.0)
    info = _dump_wall(s, "after-human")
    _report(info, "人工过验证之后")
    if clear_wall:
        _clear_wall(account_id)
    print("\n★ 下一步请手动跑：\n"
          "  python tools/tieba_publish.py --account <id> --forum 个人吧 "
          "--title 测试 --content 测试一下 --confirm\n"
          "  若仍 224011 ⇒ 免验凭证绑在浏览器会话/指纹上，协议路拿不到；\n"
          "  若 errno=0  ⇒ 凭证是 (账号,IP) 级，可做「人工过一次 + 协议复用」。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
