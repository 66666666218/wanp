"""人工接手验证（一次性工具，不进生产链路）。

用法：
    python -X utf8 tools/_zhihu_verify_handoff.py --account 5

行为：
  1. headful 打开浏览器（可见窗口），带账号存档的 UA / 代理 / cookie
  2. 跳到指定问题页，若撞上安全验证就点开「开始验证」
  3. **等你在窗口里手动完成验证**（图形「依次点击」或切语音验证码听数字）
  4. 每 5s 轮询：验证墙消失即视为通过，立刻用页面内 fetch 验一次读侧
  5. 退出时 `open_session` 会把 storage_state 落盘，验证标记下次会话自动带上

★ 只用写一个「检测到墙→等你→验一次」，不实现自动过验证码。
  自动过验证是另一个决定（ASR/CV），这里不做。
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

WALL_MARKERS = ("请依次点击", "开始验证", "请完成安全验证", "安全验证", "拖动滑块")
#: 读侧探针：这个 id 是已知存活的回答（#28），403 才是被压
PROBE_API = ("https://www.zhihu.com/api/v4/answers/"
             "2107921793524811230/voters?limit=1")


def _text_of(page) -> str:
    try:
        return page.inner_text("body") or ""
    except Exception:  # noqa: BLE001
        return ""


def _on_wall(page) -> bool:
    url = (page.url or "")
    if "/account/unhuman" in url:
        return True
    txt = _text_of(page)
    return any(m in txt for m in WALL_MARKERS)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", type=int, default=5)
    ap.add_argument("--url", default="https://www.zhihu.com/question/1937210697902699763")
    ap.add_argument("--wait", type=int, default=1200, help="等人工的最长秒数")
    args = ap.parse_args()

    from app.db.database import get_session_factory
    from app.db.models import Account
    from app.infra.browser import open_session

    db = get_session_factory()()
    acc = db.get(Account, args.account)
    if acc is None:
        print(f"账号 #{args.account} 不存在")
        return 1

    print(f"账号 #{acc.id} {acc.nickname or acc.label} —— 打开浏览器…", flush=True)
    with open_session(acc, platform="zhihu", headless=False) as s:
        page = s.page
        try:
            page.goto(args.url, timeout=45000)
        except Exception as exc:  # noqa: BLE001
            print("goto 异常:", exc, flush=True)
        s.human_pause(2.0, 3.0)

        if _on_wall(page):
            print("命中验证墙，尝试点开「开始验证」…", flush=True)
            for sel in ("text=开始验证", 'button:has-text("开始验证")'):
                try:
                    page.click(sel, timeout=4000)
                    print("已点击:", sel, flush=True)
                    break
                except Exception:  # noqa: BLE001
                    continue
            s.human_pause(1.5, 2.5)
        else:
            print("当前页没有验证墙（可能已通过）", flush=True)

        print("=" * 56, flush=True)
        print("请在弹出的浏览器窗口里完成验证：", flush=True)
        print("  图形：按顺序点击提示的字符", flush=True)
        print("  听不清：点「切换至语音验证码」，听数字后填进输入框", flush=True)
        print("完成后不用关窗口，脚本会自动检测（最长 %ds）" % args.wait, flush=True)
        print("=" * 56, flush=True)

        passed = False
        t0 = time.time()
        refreshes = 0
        while time.time() - t0 < args.wait:
            time.sleep(5)
            try:
                if not _on_wall(page):
                    # 墙消失后再稳 3s，避免刚好在切换瞬间误判
                    time.sleep(3)
                    if not _on_wall(page):
                        passed = True
                        break
                    continue
                # ★ 组件首拉失败常见（截图里的「加载失败」）——自动点刷新重试，
                #   别让人手工去点那个小图标。上限 8 次，避免刷太快被当机器。
                if "加载失败" in _text_of(page) and refreshes < 8:
                    for sel in ("div.yidun_refresh", ".yidun_icon-refresh",
                                "div[class*=refresh]"):
                        try:
                            page.click(sel, timeout=2500)
                            refreshes += 1
                            print(f"检测到「加载失败」，已点刷新（第 {refreshes} 次）",
                                  flush=True)
                            break
                        except Exception:  # noqa: BLE001
                            continue
                    time.sleep(1.5)
            except Exception:  # noqa: BLE001
                continue

        print(f"--- 轮询结束：{'墙已消失' if passed else '超时仍在墙上'} "
              f"({int(time.time() - t0)}s)", flush=True)
        print("当前 URL:", (page.url or "")[:100], flush=True)

        # 用页面内 fetch 验读侧：自带同一份 cookie，比另起 session 更可信
        try:
            res = page.evaluate(
                """async (u) => {
                    try {
                        const r = await fetch(u, {credentials:'include'});
                        const t = await r.text();
                        return {status: r.status, body: t.slice(0, 160)};
                    } catch (e) { return {status: -1, body: String(e)}; }
                }""", PROBE_API)
            print(f"读侧探针 HTTP {res.get('status')}", flush=True)
            body = re.sub(r"\s+", " ", str(res.get("body") or ""))
            print("  返回:", body[:150], flush=True)
        except Exception as exc:  # noqa: BLE001
            print("读侧探针失败:", exc, flush=True)

        if passed:
            print("验证墙已通过，浏览器档案将在退出时落盘。", flush=True)
        db.close()
    print("会话已关闭，storage_state 已保存。", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
