# -*- coding: utf-8 -*-
"""扫码接一个新号:建号 → 取二维码 → 你手机扫 → 自动接（凭据/昵称/UA）。

为什么单独一个工具(2026-11-09):
  `login_account.py --login` 靠"窗口里手动输入账号密码",但这个环境的浏览器
  窗口不一定在用户眼前。**把二维码截成图片**交给用户扫,才是唯一可靠的人机
  接口:用户只需一部装了 App 的手机,不依赖能看到窗口。

  ★ 二维码必须从 canvas 内部像素取(dataURL),不能按 CSS 尺寸截屏 ——
    知乎二维码 DOM 只有 138px,截屏出来的图手机扫不动。

  ★ 登录现场必须"与未来发帖同源":同一个浏览器档案、同一条代理、同一套 UA。
    新号若直连登录、日后走代理发帖,登录地突变本身就是风控信号。

用法:
  python -X utf8 tools/scan_login.py --platform zhihu --label zh3 \
      --domain 考研资料 --minutes 10
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import time
from pathlib import Path

sys.path.insert(0, ".")

from sqlalchemy import select  # noqa: E402

from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Account, AccountEvent, AccountProfile, Proxy  # noqa: E402

_LOGIN_URL = {
    "zhihu": "https://www.zhihu.com/signin?next=%2F",
    # ★ 微博的登录正门是 passport 域(2026-11-10 实测):`weibo.com/login.php`
    #   会重定向到游客首页(newlogin),那里**没有二维码**;而
    #   `passport.weibo.com/sso/signin` 的页面上有「扫描二维码登录」和一个
    #   `<img src="https://v2.qr.weibo.cn/inf/gen?api_key=…">`(140×140)。
    "weibo": "https://passport.weibo.com/sso/signin?entry=miniblog&source=miniblog",
    "tieba": "https://tieba.baidu.com/",
}
_QR_SEL = {
    "zhihu": "canvas.Qrcode-qrcode, .Qrcode-img canvas, .Qrcode-qrcode",
    # 微博的二维码是**普通 img**(不是 canvas),所以没有 taint 问题,可直接截图
    "weibo": 'img[src*="qr.weibo.cn"], img[src*="qrcode"]',
}
_SCREEN = Path("data/screens")


def _pick_proxy(db):
    """给新号挑一条**没被在用账号占着**的代理。

    复用已被弃用账号的代理没问题(那条线路本身是好的),但两条活跃号共用
    一个出口 = 平台侧看到同一 IP 上两个号,关联封号的第一步。
    """
    used = {a.proxy_id for a in db.scalars(
        select(Account).where(Account.enabled.is_(True),
                              Account.proxy_id.is_not(None))).all()}
    rows = db.scalars(select(Proxy).where(Proxy.healthy.is_(True))).all()
    free = [p for p in rows if p.id not in used]
    pool = free or sorted(rows, key=lambda p: p.fail_count or 0)
    return pool[0] if pool else None


def _qr_png(page, platform: str, tag: str = "") -> str:
    """截二维码元素 → 放大 → 补静区,返回路径。

    ★ 不能走 canvas.toDataURL:知乎把远程图绘进 canvas,画布被 taint,
      导出直接抛 SecurityError(2026-11-09 实测)。元素截图走 CDP 抓渲染结果,
      不受同源策略限制。
    ★ 必须放大 + 补白边:DOM 里二维码只有 138px,而扫码需要 ≥200px 且四周
      留 4 个模块宽的白边(quiet zone),否则手机端识别率极低。
    """
    _SCREEN.mkdir(parents=True, exist_ok=True)
    out = _SCREEN / f"qr_{platform}{tag}.png"
    try:
        loc = page.locator(_QR_SEL[platform]).first
        if not loc.count():
            return ""
        loc.screenshot(path=str(out))
    except Exception:  # noqa: BLE001
        return ""
    try:
        from PIL import Image

        im = Image.open(out).convert("RGB")
        scale = max(3, 360 // max(1, im.width))
        im = im.resize((im.width * scale, im.height * scale), Image.NEAREST)
        pad = 24
        canvas = Image.new("RGB", (im.width + pad * 2, im.height + pad * 2), "white")
        canvas.paste(im, (pad, pad))
        canvas.save(out)
    except Exception:  # noqa: BLE001  PIL 不在就交原图,138px 也常能扫
        pass
    return str(out)


def _cookie_str(cookies, domain_hint: str) -> str:
    return "; ".join(f"{c['name']}={c['value']}" for c in cookies
                     if domain_hint in (c.get("domain") or "").lower())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--platform", default="zhihu", choices=list(_LOGIN_URL))
    ap.add_argument("--label", required=True)
    ap.add_argument("--domain", default="考研资料")
    ap.add_argument("--minutes", type=int, default=10)
    ap.add_argument("--no-proxy", action="store_true", help="直连登录(仅调试用)")
    a = ap.parse_args()

    from app.services.matrix import register

    # ---------- 1. 建号 + 绑代理(登录前就必须定,登录现场要同源) ----------
    with get_session_factory()() as db:
        acc = db.scalars(select(Account).where(
            Account.platform == a.platform,
            Account.label == a.label)).first()
        if acc:
            aid = acc.id
            print(f"[1/4] 复用账号 #{aid}({a.platform}/{a.label})")
        else:
            acc = register(db, a.platform, a.label, domain=a.domain)
            aid = acc.id
            print(f"[1/4] 已建号 #{aid}({a.platform}/{a.label}, 赛道 {a.domain})")
        if not acc.proxy_id and not a.no_proxy:
            p = _pick_proxy(db)
            if p:
                acc.proxy_id = p.id
                db.add(acc)
                db.commit()
                print(f"      绑代理 #{p.id}")
            else:
                print("      ⚠ 没有可用代理,本次直连")

    # ---------- 2. 打开登录页并导出二维码 ----------
    from app.infra.browser import open_session

    with get_session_factory()() as db:
        acc = db.get(Account, aid)
        with open_session(acc, platform=a.platform, headless=False) as s:
            s.goto(_LOGIN_URL[a.platform])
            s.human_pause(3, 4)
            print("[2/4] 登录页:", s.page.url)

            qr = ""
            for _ in range(6):
                qr = _qr_png(s.page, a.platform)
                if qr:
                    break
                s.human_pause(1.5, 2.5)
            if not qr:
                print("✗ 没抓到二维码,页面结构可能变了")
                print(json.dumps(s.page.evaluate(
                    """() => [...document.querySelectorAll('canvas,img,[class*=Qrcode]')]
                            .map(e => ({tag: e.tagName, cls: (e.className||'').toString()}))
                            .slice(0, 10)"""), ensure_ascii=False))
                return 1
            size = Path(qr).stat().st_size
            print(f"[3/4] QR 已导出: {qr} ({size} 字节,有效约 90 秒)")
            print("QR_PATH=" + qr, flush=True)

            # ---------- 3. 轮询:先看登录,再看二维码是否过期 ----------
            deadline = time.time() + a.minutes * 60
            got, refreshes = None, 0
            while time.time() < deadline:
                time.sleep(random.uniform(2.0, 3.5))
                # ① 登录检测走 **context.request**(浏览器上下文发请求,共享 cookie):
                #    知乎登录页自己会跳转,页内 evaluate 一遇导航就抛
                #    "Execution context was destroyed"(2026-11-09 实测),
                #    用它当判据等于判据本身会崩。
                try:
                    if a.platform == "zhihu":
                        resp = s.page.context.request.get(
                            "https://www.zhihu.com/api/v4/me", timeout=15000)
                        if resp.status == 200:
                            d = resp.json()
                            if d.get("url_token") or d.get("id"):
                                got = {"t": d.get("url_token") or "",
                                       "n": d.get("name") or "",
                                       "id": d.get("id") or ""}
                                break
                    else:
                        # ★ 不能用"cookie 里有没有 SUB"当判据(2026-11-10):
                        #   失效的 cookie 里 SUB 照样存在,一进页面就会**立刻
                        #   误判登录成功**,把废凭据又写回库一次。#3 微博就是
                        #   这样"登录"过、然后一条都发不出去。
                        #   必须问平台本身:GET m.weibo.cn/api/config → login。
                        resp = s.page.context.request.get(
                            "https://m.weibo.cn/api/config", timeout=15000)
                        d = resp.json() if resp.status == 200 else {}
                        data = d.get("data") or {}
                        if data.get("login"):
                            got = {"cookie": True, "n": "", "t": "",
                                   "id": str(data.get("uid") or "")}
                            break
                except Exception:  # noqa: BLE001
                    pass
                # ② 二维码还在不在/过没过期(异常一律忽略 —— 跳转途中很正常)
                try:
                    gone = s.page.locator(_QR_SEL[a.platform]).count() == 0
                    expired = bool(s.page.evaluate(
                        "() => /二维码已失效|二维码已过期|二维码失效/"
                        ".test(document.body.innerText || '')"))
                except Exception:  # noqa: BLE001
                    gone = expired = False
                if expired or gone:
                    refreshes += 1
                    print(f"      二维码已刷新({refreshes})", flush=True)
                    s.goto(_LOGIN_URL[a.platform])
                    s.human_pause(2.5, 3.5)
                    new = _qr_png(s.page, a.platform)   # 覆盖同一路径,人只看一个文件
                    if new:
                        print("QR_PATH=" + new, flush=True)
            if not got:
                print("✗ 等待超时,没检测到登录态")
                return 1

            try:
                ua = s.page.evaluate("navigator.userAgent")
            except Exception:  # noqa: BLE001  登录后页面还在跳,从档案兜底
                from app.infra.identity import load_identity

                try:
                    ua = load_identity(db, aid).ua or ""
                except Exception:  # noqa: BLE001
                    ua = ""
            cookie = _cookie_str(s.page.context.cookies(),
                                 {"zhihu": "zhihu.com", "weibo": "weibo",
                                  "tieba": "baidu.com"}[a.platform])
            print(f"[4/4] 登录成功:{got.get('n')} (token={got.get('t')}) "
                  f"cookie {len(cookie)} 字")

            from app.infra.egress import seal_login

            try:
                seal_login(db, aid, ua=ua)
            except Exception as exc:  # noqa: BLE001
                print(f"      封印 UA 失败(不阻塞):{exc}")

    # ---------- 4. 写库 ----------
    kind = {"zhihu": "cookie", "weibo": "sub", "tieba": "bduss"}[a.platform]
    value = cookie
    if a.platform == "tieba":
        value = cookie.split("BDUSS=")[-1].split(";")[0] if "BDUSS=" in cookie else cookie

    from app.infra.credentials import set_credential

    with get_session_factory()() as db:
        set_credential(db, aid, kind, value)
        acc = db.get(Account, aid)
        acc.nickname = (got.get("n") or acc.nickname or "")[:64]
        if got.get("id"):
            acc.platform_uid = str(got.get("id"))[:64]
        if got.get("t"):
            acc.platform_uid = str(got["t"])[:64]
        if not acc.profile:
            db.add(AccountProfile(account_id=aid, domain=a.domain, tags="[]",
                                  target_pool="[]", consistency_score=1.0,
                                  chronotype="day", personas="正常路人"))
        db.add(AccountEvent(account_id=aid, kind="credential_set",
                            note=f"扫码登录接入,{kind} 已写入({len(value)} 字),"
                                 f"昵称 {acc.nickname}"))
        db.commit()
        print(f"✓ 账号 #{aid} 接好:{a.platform}/{a.label}"
              f"「{acc.nickname}」 赛道={a.domain} state={acc.state} "
              f"warm={acc.warm_level}")
    print("下一步:跑养号确认(成功即 healthy),warm 到 40 才允许发帖。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
