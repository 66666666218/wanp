# -*- coding: utf-8 -*-
"""★ 浏览器发布通道的**选择器校准器**。

贴吧/知乎的发布只能走真浏览器(贴吧 `_BSK` 由页面 JS 生成,自研协议必被判
机器人)。而浏览器自动化的唯一脆弱点是**元素选择器**:前端一改版就漂。
本工具在真号环境下跑一次,回答三个问题:

1. 登录态对不对(有没有真的登进去);
2. 发帖所需的元素**哪些候选命中、哪些没命中**;
3. 页面上到底有哪些可输入框 / 可点元素(供人工挑新选择器)。

跑完会**截图**到 `data/screens/` —— 选择器这种事,看一眼页面比猜十次快。

```bash
python tools/browser_probe.py --platform tieba --account 1 --forum 考研吧
python tools/browser_probe.py --platform tieba --account 1 --tid 9123456789  # 回帖
```
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vendor._compat import _default_logging, get_logger  # noqa: E402

_default_logging()
log = get_logger("browser_probe")

#: JS:把页面上"能打字 / 能点"的元素摸一遍(只取前 N 个,避免刷屏)
_DUMP_JS = """() => {
  const out = [];
  const push = (el, kind) => {
    const id = el.id ? '#' + el.id : '';
    const cls = (el.className && typeof el.className === 'string')
      ? '.' + el.className.trim().split(/\\s+/).slice(0, 2).join('.') : '';
    const txt = (el.innerText || el.value || '').trim().slice(0, 20);
    out.push({kind, sel: (id || cls || el.tagName.toLowerCase()), txt});
  };
  document.querySelectorAll('input,textarea,[contenteditable="true"]')
    .forEach(el => push(el, 'input'));
  document.querySelectorAll('button,a').forEach(el => push(el, 'click'));
  return out.slice(0, 60);
}"""


def _probe_group(s, title: str, groups: dict[str, tuple[str, ...]]) -> dict:
    """逐个候选试,返回命中情况。**只报告,不改任何东西**。"""
    print(f"\n--- {title} ---")
    hits: dict[str, list[str]] = {}
    for name, sels in groups.items():
        hit = []
        for sel in sels:
            try:
                ok = s.wait_for(sel, timeout=2500)
            except Exception:  # noqa: BLE001 - 候选逐个试,失败即未命中
                ok = False
            print(f"  {'✓' if ok else '✗'} {sel}")
            if ok:
                hit.append(sel)
        hits[name] = hit
    return hits


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="浏览器发布通道选择器校准")
    ap.add_argument("--platform", required=True, help="tieba / zhihu")
    ap.add_argument("--account", type=int, required=True, help="账号 id")
    ap.add_argument("--forum", default="", help="吧名(校准发帖)")
    ap.add_argument("--tid", default="", help="帖子 id(校准回帖)")
    ap.add_argument("--headless", action="store_true",
                    help="无头跑(默认开真窗口,指纹更真)")
    args = ap.parse_args(argv)

    from app.db.database import get_session_factory
    from app.db.models import Account

    db = get_session_factory()()
    try:
        acc = db.get(Account, args.account)
        if acc is None:
            print(f"✗ 账号 #{args.account} 不存在")
            return 1
        try:
            from app.infra.browser import BrowserUnavailable, open_session
        except ImportError as exc:
            print(f"✗ {exc}")
            return 2

        print(f"账号 #{acc.id} {acc.platform}/{acc.label} "
              f"state={acc.state} warm={acc.warm_level}")
        try:
            s = open_session(acc, platform=args.platform,
                             headless=args.headless or None)
        except BrowserUnavailable as exc:
            print(f"✗ {exc}")
            return 2

        with s:
            if args.platform == "tieba":
                from urllib.parse import quote

                url = (f"https://tieba.baidu.com/p/{args.tid}" if args.tid
                       else f"https://tieba.baidu.com/f?kw={quote(args.forum)}")
                print(f"\n打开 {url}")
                if not s.goto(url):
                    print("✗ 页面打不开(代理?网络?)")
                    return 1
                s.human_pause(1.5, 3.0)

                # 1 登录态:页面上还有"登录"按钮 = 没登进去
                logged_in = not s.wait_for("text=登录", timeout=2500)
                print(f"登录态: {'✓ 已登录' if logged_in else '✗ 未登录(凭据失效?)'}")

                # 2 候选命中
                from app.adapters.tieba import (_BODY_SELECTORS,
                                                _ENTRY_SELECTORS,
                                                _REPLY_SELECTORS,
                                                _REPLY_SUBMIT_SELECTORS,
                                                _SUBMIT_SELECTORS,
                                                _TITLE_SELECTORS)
                if args.tid:
                    hits = _probe_group(s, "回帖元素", {
                        "回帖框": _REPLY_SELECTORS,
                        "提交": _REPLY_SUBMIT_SELECTORS})
                else:
                    # ★ 发帖要先点开编辑器,所以先进入口再看标题/正文
                    from app.adapters.tieba import TiebaAdapter

                    opened = TiebaAdapter()._open_editor(s, args.forum)
                    # ★ 2026-11-11 起返回原因码(空串=成功),不能再当 bool 用
                    print(f"\n发帖编辑器: "
                          f"{'✓ 已打开' if not opened else f'✗ {opened}'}")
                    hits = _probe_group(s, "发帖元素", {
                        "标题": _TITLE_SELECTORS,
                        "正文": _BODY_SELECTORS,
                        "发表": _SUBMIT_SELECTORS})
                    if not opened:
                        _probe_group(s, "发表新帖入口", {"入口": _ENTRY_SELECTORS})
            elif args.platform == "zhihu":
                # ★ 知乎发**专栏文章**,所以校准的是写文章页,不需要 --forum
                from app.adapters.zhihu import (_ZH_BODY_SELECTORS,
                                                _ZH_EDITOR_SELECTORS,
                                                _ZH_SUBMIT_SELECTORS,
                                                _ZH_TITLE_SELECTORS,
                                                _ZH_WRITE_URL)

                print(f"\n打开 {_ZH_WRITE_URL}")
                if not s.goto(_ZH_WRITE_URL):
                    print("✗ 页面打不开(代理?网络?)")
                    return 1
                s.human_pause(2.0, 4.0)      # 编辑器是 SPA,比静态页慢
                # 1 登录态:被踢到登录页 = 凭据失效(写文章页未登录会跳登录)
                cur = s.page.url or ""
                logged_in = ("zhihu.com/signin" not in cur
                             and "未登录" not in cur
                             and not s.wait_for("text=立即登录", timeout=2500))
                print(f"当前 URL: {cur[:90]}")
                print(f"登录态: {'✓ 已登录' if logged_in else '✗ 未登录(凭据失效?)'}")
                hits = _probe_group(s, "写文章元素", {
                    "编辑器": _ZH_EDITOR_SELECTORS,
                    "标题": _ZH_TITLE_SELECTORS,
                    "正文": _ZH_BODY_SELECTORS,
                    "发布": _ZH_SUBMIT_SELECTORS})
                if not hits:
                    print("(一个都没命中 → 多半是被踢到登录页,或选择器全漂了)")
            else:
                print(f"✗ {args.platform} 的发布通道还没接(先接适配器再校准)")
                return 1

            # 3 dump 页面上可输入/可点元素,供人工挑选择器
            try:
                els = s.page.evaluate(_DUMP_JS) or []
            except Exception as exc:  # noqa: BLE001
                els = []
                print(f"(元素 dump 失败: {exc})")
            if els:
                print("\n--- 页面元素(前 60,挑选择器用)---")
                for e in els:
                    print(f"  [{e.get('kind')}] {e.get('sel')} "
                          f"{('| ' + e['txt']) if e.get('txt') else ''}")

            shot = s.screenshot(f"probe-{args.platform}-{args.forum or args.tid}")
            print(f"\n截图: {shot}")
            miss = [k for k, v in hits.items() if not v]
            if miss:
                print(f"\n✗ 以下元素没有任何候选命中: {miss}")
                print("  把上面 dump 里对得上的选择器提到 "
                      "app/adapters/tieba.py 对应列表的最前面。")
                return 1
            print("\n✓ 全部命中 —— 这个号的发布通道可用")
            return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
