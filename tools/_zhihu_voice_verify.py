"""知乎 unhuman 语音验证码：自动过 Q8J2L3（一次性工具）。

为什么走语音：图形是「依次点击」变形字符，要 CV 模型（还需 Python 3.10）；
语音是易盾公开 CDN 上的 mp3，读 10 位数字，ASR 就能转写。

流程（脚本自己只做确定性的部分，不做识别）：
  1. headful 打开 unhuman 页 → 点「开始验证」
  2. 点「切换至语音验证码」→「播放语音验证码」→ 抓到 mp3 地址
  3. 下载到 data/captcha/voice_latest.mp3，打印路径后**等你把答案写进
     data/captcha/answer.txt**（由外层 ASR 写出）
  4. 读到答案 → 填 `.yidun_voice__input` → 提交 → 检测墙是否消失
  5. 墙消失后用页面内 fetch 验读侧，并落盘 storage_state

★ 不猜答案、不暴力重试：一首音频只提交一次，失败就停（重试会加重风控）。
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

OUT_DIR = ROOT / "data" / "captcha"
ANSWER_FILE = OUT_DIR / "answer.txt"
AUDIO_FILE = OUT_DIR / "voice_latest.mp3"

WALL_MARKERS = ("请依次点击", "开始验证", "请完成安全验证", "安全验证")
PROBE_API = ("https://www.zhihu.com/api/v4/answers/"
             "2107921793524811230/voters?limit=1")


def _txt(page) -> str:
    try:
        return page.inner_text("body") or ""
    except Exception:  # noqa: BLE001
        return ""


def _on_wall(page) -> bool:
    if "/account/unhuman" in (page.url or ""):
        return True
    t = _txt(page)
    return any(m in t for m in WALL_MARKERS)


def _click_any(page, selectors, label: str, timeout: int = 4000) -> bool:
    for sel in selectors:
        try:
            page.click(sel, timeout=timeout)
            print(f"  点击成功：{label} ({sel})", flush=True)
            return True
        except Exception:  # noqa: BLE001
            continue
    print(f"  点击失败：{label}", flush=True)
    return False


def _probe(page) -> None:
    """用页面内 fetch 验读侧：自带同一份 cookie，比另起 session 更可信。"""
    try:
        res = page.evaluate(
            """async (u) => {
                try {
                    const r = await fetch(u, {credentials:'include'});
                    const t = await r.text();
                    return {status: r.status, body: t.slice(0, 160)};
                } catch (e) { return {status: -1, body: String(e)}; }
            }""", PROBE_API)
        print(f"   读侧探针 HTTP {res.get('status')}", flush=True)
        print("   返回:", re.sub(r"\s+", " ", str(res.get("body")))[:140], flush=True)
    except Exception as exc:  # noqa: BLE001
        print("   读侧探针失败:", exc, flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", type=int, default=5)
    ap.add_argument("--manual", action="store_true",
                    help="不自动识别：由人在窗口里听音频填数字并点验证")
    ap.add_argument("--url",
                    default="https://www.zhihu.com/question/1937210697902699763")
    ap.add_argument("--wait", type=int, default=420, help="等答案文件的最长秒数")
    args = ap.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for f in (ANSWER_FILE, AUDIO_FILE):
        f.unlink(missing_ok=True)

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
        page.goto(args.url, timeout=45000, wait_until="domcontentloaded")
        s.human_pause(2.0, 3.0)

        print("1) 点开验证弹窗", flush=True)
        _click_any(page, ("text=开始验证", 'button:has-text("开始验证")'), "开始验证")
        s.human_pause(2.5, 3.5)

        # 组件首拉失败很常见（「加载失败」）——先点刷新再试，最多 4 次
        for i in range(4):
            if "加载失败" not in _txt(page):
                break
            print(f"  组件加载失败，刷新第 {i + 1} 次", flush=True)
            _click_any(page, ("div.yidun_refresh", ".yidun_icon-refresh"),
                       "刷新", 2500)
            s.human_pause(2.0, 3.0)

        print("2) 切到语音验证", flush=True)
        if _click_any(page, ("text=切换至语音验证码", ".yidun_top__audio",
                             "div.yidun_voice__right"), "切换至语音验证码"):
            s.human_pause(1.5, 2.5)

        print("3) 播放并取音频地址", flush=True)
        _click_any(page, ("text=播放语音验证码", ".yidun_audio__refresh",
                          ".yidun_voice__refresh"), "播放语音验证码")
        s.human_pause(2.0, 3.0)

        src = ""
        for _ in range(6):
            try:
                src = page.evaluate(
                    """() => {
                        const a = [...document.querySelectorAll('audio')]
                            .map(x => x.src || x.currentSrc || '')
                            .filter(u => u && !u.includes('unhuman'));
                        return a[0] || '';
                    }""") or ""
            except Exception:  # noqa: BLE001
                src = ""
            if src:
                break
            s.human_pause(1.2, 2.0)

        if not src:
            print("  ✗ 没抓到音频地址", flush=True)
            print("  页面上可用的按钮：", flush=True)
            try:
                print("   ", page.eval_on_selector_all(
                    "button,div[class*=btn],div[class*=yidun][role=button]",
                    "els=>els.map(e=>(e.innerText||'').trim())"
                    ".filter(t=>t&&t.length<14).slice(0,12)"))
            except Exception:  # noqa: BLE001
                pass
            page.screenshot(path=str(OUT_DIR / "voice_fail.png"))
            db.close()
            return 2

        print("  mp3:", src[:100], flush=True)
        try:
            import requests

            r = requests.get(src, timeout=30)
            AUDIO_FILE.write_bytes(r.content)
            print(f"  已保存 {AUDIO_FILE} ({len(r.content)} 字节)", flush=True)
        except Exception as exc:  # noqa: BLE001
            print("  下载失败:", exc, flush=True)
            db.close()
            return 3

        print("=" * 56, flush=True)
        print("AUDIO_PATH=" + str(AUDIO_FILE), flush=True)
        print("=" * 56, flush=True)

        # ★ 人工模式：**不做识别**。ASR 对易盾这套语音有系统性数字混淆
        #   （实测 2907887 / 9970101 / 1991082 三次都被判「验证失败」，
        #    而填入与提交本身都是好的）⇒ 耳朵比模型可靠，交给人听一遍。
        if args.manual:
            print("请在弹出的窗口里：", flush=True)
            print("  1. 点「播放语音验证码」听数字（听不清就点刷新换一条）", flush=True)
            print("  2. 把听到的数字填进输入框", flush=True)
            print("  3. 点「验证」", flush=True)
            print(f"最长等 {args.wait}s，墙一消失我会自动复验读侧", flush=True)
            t0 = time.time()
            while time.time() - t0 < args.wait:
                time.sleep(3)
                if not _on_wall(page):
                    time.sleep(2)
                    if not _on_wall(page):
                        break
            ok = not _on_wall(page)
            print("验证墙" + ("已消失" if ok else "仍在"), flush=True)
            print("当前 URL:", (page.url or "")[:90], flush=True)
            print("页面文字:", re.sub(r"\s+", " ", _txt(page))[-110:], flush=True)
            _probe(page)
            page.screenshot(path=str(OUT_DIR / "voice_after.png"))
            db.close()
            return 0 if ok else 6

        print("等 ASR 结果写入:", ANSWER_FILE, flush=True)
        print("=" * 56, flush=True)

        t0 = time.time()
        ans = ""
        while time.time() - t0 < args.wait:
            if ANSWER_FILE.exists():
                ans = ANSWER_FILE.read_text(encoding="utf-8").strip()
                ans = re.sub(r"\D", "", ans)
                if ans:
                    break
            time.sleep(2)
        if not ans:
            print("✗ 没等到答案，放弃（不猜、不重试）", flush=True)
            db.close()
            return 4

        print(f"4) 填入答案 {ans} 并提交", flush=True)
        try:
            page.fill(".yidun_voice__input", ans)
        except Exception as exc:  # noqa: BLE001
            print("  填不进去:", exc, flush=True)
            db.close()
            return 5
        s.human_pause(0.8, 1.4)
        # 填完先回读一次：受控输入如果没触发 React 的 onChange，值会是空的，
        # 那种情况下点提交等于交白卷，必须能看出来。
        try:
            got = page.evaluate(
                "() => (document.querySelector('.yidun_voice__input')||{}).value || ''")
            print(f"  输入框回读: {got!r}", flush=True)
            if not got:
                page.click(".yidun_voice__input")
                page.type(".yidun_voice__input", ans, delay=120)
                got = page.evaluate(
                    "() => (document.querySelector('.yidun_voice__input')||{}).value || ''")
                print(f"  改用键盘输入后: {got!r}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print("  回读失败:", exc, flush=True)

        # ★ 提交键是 div.yidun_control（320×40），不是 button。
        #   不再按回车：回车会落在输入框上，可能把面板重置掉。
        _click_any(page, (".yidun_control", ".yidun_tips"), "提交(验证)")

        # 失败提示常常一闪而过 —— 逐秒抓，别只取最后一眼
        for i in range(8):
            time.sleep(0.9)
            snap = re.sub(r"\s+", " ", _txt(page))
            flag = [k for k in ("验证失败", "错误", "重试", "不正确", "失效") if k in snap]
            if flag:
                print(f"✗ 第 {i + 1} 秒看到判定：{flag} | {snap[-100:]}", flush=True)
                break
        page.screenshot(path=str(OUT_DIR / "voice_after.png"))
        passed = not _on_wall(page)
        print(f"5) 验证墙{'已消失' if passed else '仍在'}", flush=True)
        print("   当前 URL:", (page.url or "")[:90], flush=True)
        print("   页面文字:", re.sub(r"\s+", " ", _txt(page))[-120:], flush=True)

        try:
            res = page.evaluate(
                """async (u) => {
                    try {
                        const r = await fetch(u, {credentials:'include'});
                        const t = await r.text();
                        return {status: r.status, body: t.slice(0, 160)};
                    } catch (e) { return {status: -1, body: String(e)}; }
                }""", PROBE_API)
            print(f"   读侧探针 HTTP {res.get('status')}", flush=True)
            print("   返回:", re.sub(r"\s+", " ", str(res.get('body')))[:140],
                  flush=True)
        except Exception as exc:  # noqa: BLE001
            print("   读侧探针失败:", exc, flush=True)

        page.screenshot(path=str(OUT_DIR / "voice_after.png"))
        db.close()
    print("会话已关闭。", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
