# -*- coding: utf-8 -*-
"""★ 浏览器登录抓取工具 —— 抓 cookie + 真实 UA + 出口 IP,一次做对「登录现场」。

## 为什么必须有这个工具

Runbook 第 1 步要人手工做四件事:开浏览器登录 → 复制 cookie → 复制 UA → curl 写库。
手工做必踩两个坑:

1. **顺序坑(最致命)**:先在本机浏览器登录抓 cookie,再给号绑代理 ——
   登录现场记的是**本机 IP**,运行时走的是**代理 IP**,门禁 `origin_ok`
   会一直判"出口已变"把号拦死,只能重登 + 重 seal。
   本工具:**先从库里读该号已绑的代理,挂到浏览器上再开登录页** ——
   顺序由工具保证,人不记得也没关系。
2. **同源坑**:UA 手抄会漂(少个版本号、抄成 Edge 而采集用 Chrome)。
   本工具从 `navigator.userAgent` 直接读,与 cookie 同一次登录同源。

## 用法

```bash
# 已有账号(自动用它绑定的代理开浏览器),抓完直接写库
python tools/login_capture.py --platform tieba --account 1 --apply

# 新号:登记 + 绑代理 + 登录 + 封印,一条龙
python tools/login_capture.py --platform weibo --label wb1 \
    --domain 考研资料 --proxy http://user:pass@ip:port \
    --targets "考研超话" --apply

# 只看抓到了什么,不写库(默认)
python tools/login_capture.py --platform zhihu --account 3
```

★ 明文**默认不落盘**:不带 `--apply` 时只打印脱敏预览;要打印完整值加
`--print-full`(你自己决定往哪贴)。
"""
from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vendor._compat import _default_logging, get_logger  # noqa: E402

_default_logging()
log = get_logger("login_capture")


@dataclass(frozen=True)
class PlatformSpec:
    """一个平台的登录现场该怎么抓。"""
    #: 凭据种类(与适配器 `_bduss/_cookie` 读的 kind 必须一致)
    kind: str
    #: 登录页。★ 微博必须是 **m.weibo.cn 域** 的登录页 ——
    #   协议发布走 m.weibo.cn/api,XSRF-TOKEN 只在那个域下发
    login_url: str
    #: cookie 归属域关键字。**只收本域的 cookie** ——
    #   页面里的第三方 cookie 混进协议请求是自曝
    host_keys: tuple[str, ...]
    #: 判定"登录完成"必须出现的 cookie
    required: tuple[str, ...]
    #: True = 这次登录现场是移动端的(存 ua_mobile,养号走 m 站)
    mobile: bool
    #: "value" = 只存某个 cookie 的值(贴吧 BDUSS 就是值,不是 cookie 串);
    #: "header" = 存整串 cookie
    mode: str
    #: mode="value" 时取哪个 cookie
    value_key: str = ""
    #: 抓到之后的提示(给人看的下一步)
    hint: str = ""


PLATFORMS: dict[str, PlatformSpec] = {
    "tieba": PlatformSpec(
        kind="bduss",
        login_url="https://passport.baidu.com/v2/?login"
                  "&u=https%3A%2F%2Ftieba.baidu.com%2F",
        host_keys=("baidu.com",),
        required=("BDUSS",),
        mobile=False,
        mode="value",
        value_key="BDUSS",
        hint="BDUSS 是**值**不是 cookie 串 —— aiotieba.Client(BDUSS) 直接吃这个值,"
             "传整串会静默失效(症状:有凭据却还是匿名)",
    ),
    "zhihu": PlatformSpec(
        kind="cookie",
        login_url="https://www.zhihu.com/signin",
        host_keys=("zhihu.com",),
        required=("z_c0",),
        mobile=False,
        mode="header",
        hint="存的是**整串 cookie**;z_c0 是登录令牌,缺了就是没登录成功",
    ),
    "weibo": PlatformSpec(
        kind="sub",
        login_url="https://passport.weibo.cn/signin/login?entry=mweibo"
                  "&r=https%3A%2F%2Fm.weibo.cn%2F",
        host_keys=("weibo.cn", "weibo.com"),
        required=("SUB", "XSRF-TOKEN"),
        mobile=True,
        mode="header",
        hint="cookie 里**必须带 XSRF-TOKEN** —— 协议发布拿它当请求头和表单 st,"
             "缺了发帖直接失败,而且这个错只在发帖那一刻才暴露",
    ),
    # ★ 网盘两条(2026-10-19):转存换链是变现环节,而它卡的就是这份 cookie。
    #   为什么在这里做而不是让用户手工复制:**整串 cookie 又长又容易截断**,
    #   截断后 `get_bdstoken()` 仍可能成功(百度有"半登录"态),
    #   要等到真正转存那天才失败 —— 那时已经是夜里,链路尽头才发现。
    #   所以走真浏览器抓,并在同一次运行里**立刻验活**(见 ENV_KEYS 分支)。
    "baidu_pan": PlatformSpec(
        kind="cookie",
        login_url="https://pan.baidu.com/",
        host_keys=("baidu.com",),
        # vendor/baidupan_transfer 的实测结论:只有 BDUSS 的"半登录"
        # `/api/loginStatus` 照样回 errno:0,但转存必挂 ⇒ STOKEN 是硬要求
        required=("BDUSS", "STOKEN"),
        mobile=False,
        mode="header",
        hint="百度网盘**网页登录态**:BDUSS + STOKEN 缺一不可"
             "(只有 BDUSS 会过 loginStatus 但转存失败)",
    ),
    "quark_pan": PlatformSpec(
        kind="cookie",
        login_url="https://pan.quark.cn/",
        host_keys=("quark.cn",),
        # `__puus` 是夸克的刷新令牌,`QuarkTransfer` 全靠它滚动续期
        required=("__puus",),
        mobile=False,
        mode="header",
        hint="夸克网盘网页登录态:必须含 `__puus`(服务端靠它续期,缺了列目录就 401)",
    ),
    # ★ 迅雷(2026-10-25):抓的**不是 cookie**,是 localStorage 里的凭据 JSON
    #   (access_token/refresh_token/captcha_token/device_id/client_id)。
    #   采集走下面的 capture_xunlei(专用流程),不用通用 cookie 轮询。
    "xunlei_pan": PlatformSpec(
        kind="cred",
        login_url="https://pan.xunlei.com/",
        host_keys=("xunlei.com",),
        required=("refresh_token",),
        mobile=False,
        mode="localstorage",
        hint="迅雷凭据是一段 JSON(不是 cookie)—— 扫码后本工具自动抽,"
             "进「网盘账号池」;refresh_token 会轮换,池子会自动接住写回",
    ),
}

#: 网盘 cookie 不进账号表,而是进 `.env`(它不是"某个号的登录态",
#: 而是**整条转存链路共用的一个盘号**)。key → 环境变量名。
ENV_KEYS: dict[str, str] = {
    "baidu_pan": "PAN_BAIDU_COOKIE",
    "quark_pan": "PAN_QUARK_COOKIE",
    "xunlei_pan": "PAN_XUNLEI_CRED",
}

#: `--platform xxx_pan` → 账号池的盘型(三处分支共用,别各写一份三元表达式)
PAN_KINDS: dict[str, str] = {
    "baidu_pan": "baidu",
    "quark_pan": "quark",
    "xunlei_pan": "xunlei",
}


def write_env_cookie(key: str, value: str, path: Path | None = None) -> str:
    """把 `KEY=value` 写进 `.env`:已有同名行就替换,没有就追加。

    ★ 三条硬要求:① **先备份**(`.env` 里有 SECRET_KEY,丢了库里凭据全废);
      ② 只动目标那一行,注释和其它键**一个字节都不许变**;
      ③ 值里有 `#` 时**不能**当成注释截断 —— python-dotenv 对裸值不剥注释,
         但 `#` 在值里出现必须整体保留(百度 cookie 里确实出现 `#`)。
    """
    path = path or (ROOT / ".env")
    if not path.exists():
        raise RuntimeError(f"{path} 不存在 —— 先跑 python tools/setup.py")
    backup = path.with_suffix(path.suffix + f".bak_{datetime.now():%Y%m%d_%H%M%S}")
    backup.write_bytes(path.read_bytes())

    value = (value or "").strip()
    if "\n" in value or "\r" in value:
        raise RuntimeError("cookie 里有换行 —— 复制时串行了,重抓一次")
    lines = path.read_text(encoding="utf-8").splitlines()
    hit = False
    for i, ln in enumerate(lines):
        if ln.strip().startswith(f"{key}="):
            lines[i] = f"{key}={value}"
            hit = True
            break
    if not hit:
        lines.append(f"{key}={value}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(backup)


# ============================ 纯逻辑(可测,不依赖浏览器) ============================

def filter_cookies(platform: str, cookies: list[dict]) -> list[dict]:
    """只留本平台的 cookie。空平台名/未知平台 → 原样返回(不静默丢东西)。"""
    spec = PLATFORMS.get(platform)
    if spec is None:
        return list(cookies)
    out = []
    for c in cookies:
        dom = str(c.get("domain") or "")
        if any(k in dom for k in spec.host_keys):
            out.append(c)
    return out


def cookie_header(cookies: list[dict]) -> str:
    """拼成 Cookie 头。★ 按 name 去重,后者覆盖前者(同名的过期值不能留)。"""
    seen: dict[str, str] = {}
    for c in cookies:
        name = str(c.get("name") or "").strip()
        if name:
            seen[name] = str(c.get("value") or "")
    return "; ".join(f"{k}={v}" for k, v in seen.items())


def missing_keys(platform: str, cookies: list[dict]) -> list[str]:
    """判定登录是否完成:缺哪些关键 cookie。"""
    spec = PLATFORMS.get(platform)
    if spec is None:
        return []
    have = {str(c.get("name") or "") for c in cookies}
    return [k for k in spec.required if k not in have]


def extract_value(platform: str, cookies: list[dict]) -> str:
    """★ 取出**要入库的那个值**。

    贴吧 = BDUSS 的值(aiotieba 吃的是值,不是 cookie 串 —— 传串会静默失效);
    知乎 / 微博 = 整串 cookie。
    """
    spec = PLATFORMS.get(platform)
    if spec is None:
        return ""
    if spec.mode == "value":
        for c in cookies:
            if str(c.get("name") or "") == spec.value_key:
                return str(c.get("value") or "")
        return ""
    return cookie_header(cookies)


def validate(platform: str, value: str) -> tuple[bool, str]:
    """入库前的最后一道闸。★ 微博缺 XSRF-TOKEN 必须硬失败 ——
    放过它,失败要等到两天后第一次发帖才暴露。"""
    spec = PLATFORMS.get(platform)
    if spec is None:
        return False, f"未知平台 {platform}(可选:{', '.join(PLATFORMS)})"
    if not (value or "").strip():
        return False, f"没抓到 {spec.kind}(登录没完成?)"
    if platform == "weibo" and "XSRF-TOKEN=" not in value:
        return False, ("cookie 缺 XSRF-TOKEN —— 必须在 **m.weibo.cn** 域登录"
                       "(新浪通行证 www.weibo.com 登录不发这个),请重抓")
    return True, ""


def mask(value: str, head: int = 6, tail: int = 4) -> str:
    """脱敏预览。★ 明文不落盘,终端里也不该完整回显。"""
    v = value or ""
    if len(v) <= head + tail:
        return "*" * len(v)
    return f"{v[:head]}…{v[-tail:]}(共{len(v)}字符)"


# ★ `summarize()` 2026-10-22 删了:零引用,而且 `main()` 里已经把同样的
#   一屏摘要**内联打印**了一遍(平台/kind/cookie 条数/UA/IP/缺哪些/脱敏值)。
#   留着它就是"同一份人话输出两处写"的种子 —— 改一处漏一处,CLI 上会出现
#   两种互相打脸的说法。打印只认 `main()` 那一处。


# ============================ 抓(需要 Playwright) ============================

def capture(platform: str, proxy_url: str = "", timeout: int = 300,
            headless: bool = False, poll: float = 2.0) -> dict:
    """开浏览器 → 等人登录 → 抓 cookie / UA / 出口 IP。

    ★ `proxy_url` 传了就**挂到浏览器上** —— 登录现场与运行时同出口,
      这是"先绑代理再登录"这条纪律的机械保证。
    ★ 迅雷走专用流程(`capture_xunlei`),不进通用 cookie 轮询。
    """
    if platform == "xunlei_pan":
        return capture_xunlei(proxy_url=proxy_url, timeout=timeout,
                              headless=headless)
    spec = PLATFORMS[platform]
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover - 环境相关
        raise RuntimeError("缺少 Playwright(登录抓取要用真浏览器)。安装:\n"
                           "  pip install playwright\n"
                           "  python -m playwright install chromium") from exc

    print(f"\n[1/3] 打开 {spec.login_url}")
    print(f"      出口: {proxy_url or '本机(未绑代理)'}")
    print("      ★ 请在浏览器里完成登录,登录成功后本工具会自动继续"
          "(不用回来按回车)")

    deadline = time.time() + max(10, timeout)
    with sync_playwright() as p:
        from app.infra.browser import playwright_proxy

        # ★ 带认证的代理必须拆成 server/username/password:整串塞进 `server`
        #   会让 chromium 去连一个主机名里含 `user:pass@` 的地址 —— 同步请求
        #   200、浏览器里所有页面打不开,症状像"代理坏了"(2026-10-30 实测)。
        browser = p.chromium.launch(
            headless=headless,
            **({"proxy": playwright_proxy(proxy_url)} if proxy_url else {}))
        try:
            ctx = browser.new_context(viewport={"width": 1280, "height": 860})
            page = ctx.new_page()
            try:
                page.goto(spec.login_url, wait_until="domcontentloaded",
                          timeout=60000)
            except Exception as exc:  # noqa: BLE001
                print(f"      打开登录页失败({exc}),继续等 —— 可能只是慢")

            cookies: list[dict] = []
            settle_done = False
            while time.time() < deadline:
                cookies = filter_cookies(platform, ctx.cookies())
                if not missing_keys(platform, cookies):
                    # ★ 登录**刚成功**的那一瞬间不等于 cookie 齐了:网盘在
                    #   跳转到首页后才下发 PANWEB / ndut_fmt 这类会话 cookie。
                    #   2026-10-19 实测:BDUSS+STOKEN 一到就收工 → 拿到的串
                    #   取 bdstoken 回 errno=-6(半登录),而浏览器里是好的。
                    #   所以再等一轮让它落定,然后重读一次。
                    if not settle_done:
                        settle_done = True
                        time.sleep(3.0)
                        continue
                    break
                time.sleep(poll)
            if missing_keys(platform, cookies):
                leave = int(deadline - time.time())
                print(f"      [超时] 还没拿到 "
                      f"{', '.join(missing_keys(platform, cookies))}"
                      f"(剩 {max(leave, 0)}s 时可 Ctrl+C 中止)")
            print(f"      本域 cookie {len(cookies)} 条:"
                  f"{', '.join(sorted(c['name'] for c in cookies))[:120]}")
            ua = ""
            try:
                ua = str(page.evaluate("() => navigator.userAgent") or "")
            except Exception:  # noqa: BLE001 - 页面关了就拿不到了
                ua = ""
            # ★ 网盘:**在浏览器里问一次** bdstoken。用途是分离两种失败:
            #   浏览器里通、我们重组的 cookie 不通 ⇒ 是"cookie 收得不全"(我们的
            #   问题);浏览器里也不通 ⇒ 是"这个登录态本身不完整"(要人再走一遍)。
            #   不区分的话只能看到一句 errno=-6,不知道该改哪边。
            probe = ""
            if platform == "baidu_pan":
                try:
                    probe = str(page.evaluate(
                        "async () => { const u='https://pan.baidu.com/api/"
                        "gettemplatevariable?clienttype=0&app_id=250528&web=1"
                        "&fields=%5B%22bdstoken%22%5D';"
                        "const r = await fetch(u, {credentials:'include'});"
                        "return await r.text(); }") or "")[:200]
                except Exception as exc:  # noqa: BLE001
                    probe = f"(浏览器内探测失败:{type(exc).__name__})"
        finally:
            browser.close()

    print("[2/3] 量出口 IP")
    ip = ""
    try:
        from app.infra.egress import egress_ip, proxy_dict

        ip = egress_ip(proxies=proxy_dict(proxy_url))
    except Exception as exc:  # noqa: BLE001
        print(f"      出口 IP 量不到({exc}),登录现场仍可封印(IP 留空)")
    print("[3/3] 完成")
    return {"cookies": cookies, "ua": ua, "ip": ip, "probe": probe}


def capture_xunlei(proxy_url: str = "", timeout: int = 300,
                   headless: bool = False) -> dict:
    """迅雷扫码:抓的不是 cookie,是 **localStorage 里的凭据 JSON**。

    ★ 两个上游(redian scripts/xunlei_login.py)踩过的坑,原样照抄:
      ① 登录成功后必须**再开一个分享页**等 ~12 秒 —— 网页只在需要时铸
        captcha,而且它自己刷 token 时会**轮换 refresh_token**(旧的用一次即废),
        所以要**等页面折腾完再读最终态**,否则存下来的 refresh_token 下一秒就废;
      ② `device_id`/`client_id` 优先取**请求头**里那组 —— captcha 与它绑定,
        localStorage 的 `deviceid` 形态可能对不上 ⇒ 一律 `captcha_invalid`。

    返回形状与 `capture()` 对齐,凭据 JSON 放在 `value` 键。
    """
    from vendor.xunlei_transfer import _WEB_CLIENT_ID as XL_CID

    home = "https://pan.xunlei.com/"
    # 开这个分享页是为了**触发网页铸 captcha**(它自己会去 captcha/init)
    share = "https://pan.xunlei.com/s/VOtw0rXU99xNQ-XD-0vtBexoA1?pwd=gcsk"
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover - 环境相关
        raise RuntimeError("缺少 Playwright(登录抓取要用真浏览器)。安装:\n"
                           "  pip install playwright\n"
                           "  python -m playwright install chromium") from exc

    print(f"\n[1/3] 打开 {home}")
    print(f"      出口: {proxy_url or '本机(未绑代理)'}")
    print("      ★ 请点「扫码登录」用迅雷 App 扫码;登录成功后本工具自动继续")

    captured: dict = {}
    value = ""
    ua = ""
    deadline = time.time() + max(30, timeout)
    with sync_playwright() as p:
        from app.infra.browser import playwright_proxy

        # ★ 同 capture():带认证的代理必须拆字段,整串塞 server 浏览器连不上。
        browser = p.chromium.launch(
            headless=headless,
            **({"proxy": playwright_proxy(proxy_url)} if proxy_url else {}))
        try:
            ctx = browser.new_context(viewport={"width": 1280, "height": 860})
            page = ctx.new_page()

            def _sniff(req) -> None:
                """兜底:captcha 没落 localStorage 时,从请求头里捞。"""
                if "/drive/v1/" in req.url and req.headers.get("x-captcha-token"):
                    captured.setdefault("captcha_token",
                                        req.headers["x-captcha-token"])
                    captured.setdefault("device_id",
                                        req.headers.get("x-device-id") or "")
                    captured.setdefault("client_id",
                                        req.headers.get("x-client-id") or "")

            page.on("request", _sniff)
            page.goto(home, wait_until="domcontentloaded", timeout=60000)

            def _ls() -> dict:
                try:
                    return page.evaluate(
                        "() => Object.fromEntries(Object.entries(localStorage))") or {}
                except Exception:  # noqa: BLE001 - 页面跳转中读不到就算了
                    return {}

            logged = False
            while time.time() < deadline:
                time.sleep(3)
                ls = _ls()
                if ls.get("refresh_token") or ls.get(f"credentials_{XL_CID}"):
                    logged = True
                    break
            if not logged:
                print("      [超时] 没检测到登录态(迅雷凭据什么都没写)")
                return {"cookies": [], "ua": ua, "ip": "", "probe": "", "value": ""}

            print("      登录成功,开一个分享页让网页把 captcha 铸出来(约 12 秒)")
            try:
                page.goto(share, wait_until="domcontentloaded", timeout=60000)
            except Exception as exc:  # noqa: BLE001 - 导航异常不挡采集
                print(f"      (分享页导航异常,继续):{exc}")
            time.sleep(12)   # 别缩短:网页刷 token 会轮换 refresh_token,要等它折腾完

            ls = _ls()
            blob: dict = {}
            try:
                import json as _json

                sdk = _json.loads(ls.get(f"credentials_{XL_CID}") or "{}")
                blob.update({k: v for k, v in sdk.items() if v})
            except ValueError:
                pass
            for key in ("access_token", "refresh_token", "expires_at", "sub"):
                if ls.get(key):
                    blob[key] = ls[key]
            if ls.get("deviceid"):
                blob["device_id"] = str(ls["deviceid"])
            raw_cap = ls.get(f"captcha_{XL_CID}") or ""
            if raw_cap:
                try:
                    import json as _json

                    blob["captcha_token"] = _json.loads(raw_cap).get("token") or ""
                except ValueError:
                    blob["captcha_token"] = raw_cap
            blob["client_id"] = XL_CID
            # 请求头里那组是 captcha 实际绑定的,**优先用它**
            for k in ("device_id", "client_id"):
                if captured.get(k):
                    blob[k] = captured[k]
            if captured.get("captcha_token"):
                blob["captcha_token"] = captured["captcha_token"]
            try:
                ua = str(page.evaluate("() => navigator.userAgent") or "")
            except Exception:  # noqa: BLE001
                ua = ""
            # ★ 2026-11-05:**localStorage 一起存** —— 迅雷的登录态根本不在
            #   cookie(那里只有 sessionid 等身份 cookie),而在 localStorage 的
            #   credentials_{cid} 里。只存 cookie 的话,续期时无头页恢复的是
            #   **匿名态**(实测:页面铸了 captcha 但永远拿不到新 refresh_token)。
            #   连同凭据 JSON 一起存,续期时才能完整恢复登录现场。
            try:
                blob["web_ls"] = {k: v for k, v in ls.items() if v}
            except Exception:  # noqa: BLE001 - ls 存不上不挡凭据本身
                pass
            # ★ 2026-11-04:连**网页 cookie**一起存 —— 宿主 captcha 续期
            #   (pan_accounts._xl_renew_captcha)要靠它在无头页里恢复会话重铸
            #   captcha;没有它,页面铸的 captcha(寿命约 1.5h)过期后只能重扫。
            try:
                blob["web_cookies"] = [
                    {"name": c["name"], "value": c["value"]}
                    for c in ctx.cookies(["https://pan.xunlei.com"])
                    if c.get("value")]
            except Exception:  # noqa: BLE001 - cookie 存不上不挡凭据本身
                pass
            import json as _json

            value = _json.dumps(blob, ensure_ascii=False, sort_keys=True)
        finally:
            browser.close()

    missing = [k for k in ("access_token", "refresh_token", "captcha_token",
                           "device_id") if not blob.get(k)]
    if missing:
        print(f"      ⚠ 凭据缺 {missing} —— 盘写操作可能失败,建议重跑一次")
    print("[2/3] 量出口 IP")
    ip = ""
    try:
        from app.infra.egress import egress_ip, proxy_dict

        ip = egress_ip(proxies=proxy_dict(proxy_url))
    except Exception as exc:  # noqa: BLE001
        print(f"      出口 IP 量不到({exc})")
    print("[3/3] 完成")
    return {"cookies": [], "ua": ua, "ip": ip,
            "probe": f"抽到键:{sorted(blob.keys())}", "value": value}


# ============================ 写库 ============================

def apply_to_db(db, platform: str, value: str, ua: str = "", ip: str = "",
                account_id: int | None = None, label: str = "",
                domain: str = "", proxy_url: str = "",
                targets: list[str] | None = None) -> dict:
    """把登录现场写进存档:登记/取号 → 绑代理 → 存凭据 → 封印。

    ★ 顺序即纪律:绑代理**必须在存凭据之前**(凭据那一步会记登录 IP 当同源基准)。
    """
    from sqlalchemy import select

    from app.db.models import Account
    from app.infra.credentials import set_credential
    from app.infra.egress import bind_proxy, proxy_of, seal_login
    from app.services.matrix import register, set_targets

    created = False
    if account_id:
        acc = db.get(Account, int(account_id))
        if acc is None:
            return {"ok": False, "error": f"账号 #{account_id} 不存在"}
    else:
        if not label:
            return {"ok": False, "error": "新建账号必须给 --label"}
        acc = register(db, platform, label, domain, "正常路人", proxy_url)
        created = True

    if acc.platform != platform:
        return {"ok": False, "error": f"账号 #{acc.id} 是 {acc.platform} 平台的,"
                                      f"与 --platform {platform} 不符"}

    # ★ 只有"号还没绑代理"时才绑 —— 重复 bind 会把 48h 预热**重新计时**
    bound = proxy_of(db, acc.id)
    if proxy_url and bound is None:
        bind_proxy(db, acc.id, proxy_url)
        bound = proxy_of(db, acc.id)

    spec = PLATFORMS[platform]
    set_credential(db, acc.id, spec.kind, value)
    sealed = seal_login(db, acc.id, ua=ua, ip=ip, mobile=spec.mobile)
    if targets:
        set_targets(db, acc.id, targets)

    # ★ 写完凭据立刻问平台"我是谁"。只验"cookie 里有登录字段"不够:
    #   扫两次同一个 App 会拿到两套不同 cookie(都算登录成功),但 uid 是
    #   同一个 —— 不核验就会把一个号当两个号跑矩阵(2026-10-18 实测)。
    who = {"ok": False, "uid": "", "name": "", "why": ""}
    try:
        from app.adapters.base import get_adapter

        who = get_adapter(platform).whoami(acc)
    except Exception as exc:  # noqa: BLE001 - 核验失败不该回滚登录成果
        who = {"ok": False, "uid": "", "name": "",
               "why": f"身份核验异常:{type(exc).__name__}"}
    dup: list[int] = []
    if who.get("uid"):
        acc.platform_uid = who["uid"]
        db.add(acc)
        db.commit()
        dup = [a.id for a in db.scalars(
            select(Account).where(Account.platform == platform,
                                  Account.platform_uid == who["uid"])).all()
            if a.id != acc.id]
    return {"ok": True, "account_id": acc.id, "created": created,
            "kind": spec.kind, "ua": sealed.get("ua", ""),
            "ip": sealed.get("ip", ""),
            "proxy": (bound.url if bound else ""),
            # ★ 预热在号侧(`Account.warmup_until`),不在 Proxy 行上
            "warmup_until": str(getattr(acc, "warmup_until", "") or ""),
            "targets": len(targets or []),
            "whoami": who, "duplicate_of": dup}


def _verify(db, platform: str, account_id: int) -> int:
    """只核验身份:不弹浏览器,拿库里凭据问平台"我是谁"。"""
    from sqlalchemy import select

    from app.adapters.base import get_adapter
    from app.db.models import Account

    acc = db.get(Account, int(account_id))
    if acc is None:
        print(f"✗ 账号 #{account_id} 不存在")
        return 1
    if acc.platform != platform:
        print(f"✗ 账号 #{account_id} 是 {acc.platform} 平台的,与 --platform "
              f"{platform} 不符")
        return 1
    print(f"\n核验账号 #{acc.id} {acc.platform}/{acc.label} state={acc.state}")
    who = get_adapter(platform).whoami(acc)
    if not who.get("ok"):
        print(f"  ✗ {who.get('why') or '核验失败'}")
        print("    (凭据可能已过期 —— 重新登录: "
              f"python tools/login_capture.py --platform {platform} "
              f"--account {acc.id} --apply)")
        return 1
    print(f"  ✓ 登录身份:{who.get('name') or '(无名)'} uid={who.get('uid')}")
    old_uid = (acc.platform_uid or "").strip()
    acc.platform_uid = who["uid"]
    db.add(acc)
    db.commit()
    dup = [a.id for a in db.scalars(
        select(Account).where(Account.platform == platform,
                              Account.platform_uid == who["uid"])).all()
        if a.id != acc.id]
    if dup:
        print(f"  ✗ **重复登记**:账号 {dup} 的平台 uid 与它相同 —— "
              f"两个档案其实是同一个人,同 IP 同指纹跑矩阵会连坐")
        return 1
    tail = f"(原值 {old_uid} 已更新)" if old_uid and old_uid != who["uid"] else ""
    print("  ✓ uid 已写入" + tail)
    return 0


# ============================ CLI ============================

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="浏览器登录抓取:cookie + 真实 UA + 出口 IP")
    ap.add_argument("--platform", required=True,
                    choices=sorted(PLATFORMS), help="平台")
    ap.add_argument("--account", type=int, default=0,
                    help="已有账号 id(自动用它绑定的代理开浏览器)")
    ap.add_argument("--label", default="", help="新号标签(--account 为空时必填)")
    ap.add_argument("--domain", default="", help="领域(新号)")
    ap.add_argument("--proxy", default="", help="代理 URL(覆盖库里已绑的)")
    ap.add_argument("--targets", default="", help="目标池,逗号分隔(可选)")
    ap.add_argument("--apply", action="store_true",
                    help="写库(登记/绑代理/存凭据/封印)。不加则只预览")
    ap.add_argument("--timeout", type=int, default=300,
                    help="等人登录的秒数(默认 300)")
    ap.add_argument("--headless", action="store_true",
                    help="无头模式(不推荐:UA 会带 HeadlessChrome)")
    ap.add_argument("--print-full", action="store_true",
                    help="打印完整 cookie 值(明文,只在你要手工搬运时开)")
    ap.add_argument("--verify", action="store_true",
                    help="只核验已有账号的登录身份(不重新登录)")
    args = ap.parse_args(argv)

    spec = PLATFORMS[args.platform]

    # ---- 1 决定出口:命令行 > 库里已绑 ----
    from app.db.database import get_session_factory

    db = get_session_factory()()
    try:
        # ★ --verify:不弹浏览器,直接拿库里的凭据问平台"我是谁"。
        #   用途:① 扫完码确认登进去的是哪个号 ② cookie 过期后快速排查
        if args.verify:
            if args.platform in ENV_KEYS:
                # 网盘不是平台账号,核验 = 拿池里(或 .env)的 cookie/凭据探一次
                from tools.pan_check import check_baidu, check_quark, check_xunlei

                from app.services.pan_accounts import primary_cookie
                from config.settings import get_settings

                _st = get_settings()
                _kind = PAN_KINDS[args.platform]
                # ★ 2026-10-25:先看账号池(它是转存的真实来源),再用 .env 兜
                _ck = (primary_cookie(_kind, _st, db) or "").strip()
                if not _ck:
                    print(f"✗ 网盘账号池和 .env 里都没有 {_kind} 凭据 —— 先抓一次")
                    return 1
                _checker = {"baidu_pan": check_baidu, "quark_pan": check_quark,
                            "xunlei_pan": check_xunlei}[args.platform]
                _ok, _why = _checker(_ck, list_root=True)
                print(("✓ " if _ok else "✗ ") + _why)
                return 0 if _ok else 1
            if not args.account:
                print("✗ --verify 需要 --account(核验哪个号)")
                return 1
            return _verify(db, args.platform, args.account)

        proxy_url = args.proxy
        if args.account and not proxy_url:
            from app.infra.egress import proxy_of

            row = proxy_of(db, int(args.account))
            if row:
                proxy_url = row.url
                print(f"[出口] 用账号 #{args.account} 已绑代理 {proxy_url}")
        if not proxy_url:
            print("[出口] ⚠ 未绑代理,登录现场将记**本机 IP**。"
                  "若之后才绑代理,门禁会判『出口已变』把号拦死 —— "
                  "建议先 --proxy 挂代理再登录")

        # ---- 2 抓 ----
        got = capture(args.platform, proxy_url, args.timeout, args.headless)
        if args.platform == "xunlei_pan":
            # 迅雷不走 cookie 通道:凭据 JSON 由 capture_xunlei 直接给
            keep: list[dict] = []
            value = got.get("value") or ""
            ok, why = ((True, "") if value
                       else (False, "没抓到凭据 JSON(登录超时或被取消)"))
        else:
            keep = filter_cookies(args.platform, got["cookies"])
            value = extract_value(args.platform, keep)
            ok, why = validate(args.platform, value)

        print("\n" + "=" * 60)
        print(f"平台 {args.platform} · kind={spec.kind} · 本域 cookie "
              f"{len(keep)} 条 · UA={got['ua'][:60]}… · IP={got['ip'] or '(未取到)'}")
        if not ok:
            print(f"✗ 抓到的凭据不可用:{why}")
            if args.platform != "xunlei_pan":
                print(f"  缺: {missing_keys(args.platform, keep) or '(无)'}")
            print(f"  提示: {spec.hint}")
            return 1
        print(f"✓ 登录现场齐全(已含 {', '.join(spec.required)})")
        if got.get("probe"):
            print(f"      浏览器内探测:{got['probe'][:140]}")
        print(f"  值(脱敏): {mask(value)}")
        if args.print_full:
            print(f"  值(完整): {value}")

        # ---- 3' 网盘:先进**账号池**,再更新 .env(兼容) ----
        if args.platform in ENV_KEYS:
            env_key = ENV_KEYS[args.platform]
            kind = PAN_KINDS[args.platform]
            what = "凭据" if kind == "xunlei" else "cookie"
            print(f"\n[网盘] 这份{what}会进**网盘账号池**({kind}),"
                  f"同时备份到 .env 的 {env_key}")
            if not args.apply:
                print("未加 --apply,只预览:没有写库/.env、也没有验活。")
                print(f"  写入 + 验活:python tools/login_capture.py "
                      f"--platform {args.platform} --apply")
                return 0
            # ★ 先验活再落盘:验不过就不写 —— 免得池里/.env 里躺着一份
            #   "看起来配好了"的死 cookie,让人以为转存能跑
            from tools.pan_check import (check_baidu, check_quark, check_xunlei)

            _checker = {"baidu_pan": check_baidu, "quark_pan": check_quark,
                        "xunlei_pan": check_xunlei}[args.platform]
            ok2, why2 = _checker(value, list_root=True)
            if not ok2:
                print(f"✗ 验活未通过,不写库:{why2}")
                if got.get("probe"):
                    print(f"  浏览器内探测:{got['probe'][:140]}")
                    print("  ↑ 浏览器里通、我们用 cookie 不通 ⇒ cookie 没收全;"
                          "浏览器里也不通 ⇒ 登录态不完整,再走一遍登录")
                print("  处理:确认浏览器里进的是网盘首页(不是登录中间页),重新扫一次")
                return 1
            # ★ 2026-10-25:池是转存的**真实来源**,而且立即生效(不用重启)。
            #   .env 继续写,兼容"只认 .env"的老流程与备份习惯。
            from app.services.pan_accounts import add as add_pan_account

            try:
                row, existed = add_pan_account(db, kind, value)
            except ValueError as exc:
                print(f"✗ 没能进账号池:{exc}")
                return 1
            print(f"✓ {why2}")
            print(f"✓ 已进网盘账号池:账号 #{row.id}"
                  + ("(**这份 cookie 早就在池里**,没有重复写入)" if existed
                     else "") + " —— 立即生效,不用重启")
            bak = write_env_cookie(env_key, value)
            print(f"✓ 已备份到 .env:{env_key}=…(旧文件备份 {Path(bak).name})")
            print("  ⚠️ .env 只在**重启**后才生效;账号池不用 —— 池优先于 .env")
            print("  下一步:控制台「网盘账号池」页面能看到这个号,点「测容量」看还剩多少")
            return 0

        # ---- 3 写库 ----
        if not args.apply:
            print("\n未加 --apply,只预览未写库。写入:")
            print(f"  python tools/login_capture.py --platform {args.platform} "
                  f"--account {args.account or 1} --apply")
            return 0

        res = apply_to_db(db, args.platform, value, ua=got["ua"], ip=got["ip"],
                          account_id=args.account or None, label=args.label,
                          domain=args.domain, proxy_url=proxy_url,
                          targets=[t.strip() for t in args.targets.split(",")
                                   if t.strip()])
        if not res.get("ok"):
            print(f"✗ 写库失败:{res.get('error')}")
            return 1

        print(f"\n✓ 已写入账号 #{res['account_id']}"
              f"({'新建' if res['created'] else '更新'})"
              f" · kind={res['kind']} · 封印 UA={res['ua'][:48]}…")
        _who = res.get("whoami") or {}
        if _who.get("ok"):
            print(f"  登录身份: {_who.get('name') or '(无名)'} "
                  f"uid={_who.get('uid')}")
        else:
            print(f"  ⚠ 身份未核验:{_who.get('why') or '未知'}"
                  f" —— 凭据已存,但无法确认它是哪个号")
        if res.get("duplicate_of"):
            print(f"  ✗ **这个号已经登记过**:账号 {res['duplicate_of']} 是同一个"
                  f"平台 uid({_who.get('uid')}) —— 两个档案其实是同一个人,"
                  f"同 IP 同指纹跑矩阵会连坐。请换另一个账号重新扫码登录")
        print(f"  出口 {res['proxy'] or '本机'} · 预热至 {res['warmup_until']}")
        print("\n下一步: python tools/doctor.py   # 逐项体检,只看它的『下一步』")
        return 0
    except KeyboardInterrupt:
        print("\n已中止(没写库)")
        return 130
    except RuntimeError as exc:
        print(f"✗ {exc}")
        return 2
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
