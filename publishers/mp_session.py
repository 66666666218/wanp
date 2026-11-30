"""mp.weixin.qq.com 后台登录态管理 —— 自研投放层的"管道"。

★ 为什么要有这个文件:
   官方 API 路线要求每个号都启用 AppSecret(管理员实名 + 扫码), 有些号加不了管理员。
   mp 后台走的是**登录态**(cookie), 只要能登录后台就行 —— 运营者身份同样够用。
   所以这里实现: 扫码登录 → 加密存 cookie → 提取 token → 失效检测。

★ 与商业工具(号续)的区别:
   号续把上面这套做成了产品并持续维护; 本项目自研, 后台接口没有文档、随时会变,
   所以**每一步都保留原始响应片段**, 出问题能立刻定位到是哪一步、返回了什么。

★ 不做什么:
   不自动群发、不自动发布。这里只产出"登录态", 真正的建草稿在 mp_draft.py。
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import time
from dataclasses import dataclass, field
from typing import Any

import requests
from requests.cookies import cookiejar_from_dict

try:  # 加密可选: 没装也能跑(退化为 base64 混淆), 但强烈建议装
    from cryptography.fernet import Fernet
    _HAS_CRYPTO = True
except Exception:  # pragma: no cover
    _HAS_CRYPTO = False

from config.settings import settings

MP = "https://mp.weixin.qq.com"
UA = (settings.mp_ua or
      "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")

#: 每号独立浏览器身份库（多号不被关联）。seed = bizuin / 账号名。
_PROFILE_UAS = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36",
)
#: 号续样本用 4096×2304；这里保留大屏档位，但不超过常见 4K。
_PROFILE_VIEWPORTS = (
    (1920, 1080), (2560, 1440), (4096, 2304), (1366, 768), (1536, 864),
)
_PROFILE_GPU_INFO = (
    ("Google Inc. (NVIDIA)",
     "ANGLE (NVIDIA GeForce RTX 3060 Direct3D11 vs_5_0 ps_5_0)"),
    ("Google Inc. (NVIDIA)",
     "ANGLE (NVIDIA GeForce GTX 1660 SUPER Direct3D11 vs_5_0 ps_5_0)"),
    ("Google Inc. (AMD)",
     "ANGLE (AMD Radeon RX 5500 XT Direct3D11 vs_5_0 ps_5_0)"),
    ("Google Inc. (Intel)",
     "ANGLE (Intel(R) UHD Graphics 630 Direct3D11 vs_5_0 ps_5_0)"),
    ("Google Inc. (Intel)",
     "ANGLE (Intel(R) Iris(R) Xe Graphics Direct3D11 vs_5_0 ps_5_0)"),
)
#: 时区固定 Asia/Shanghai；地理坐标按账号散列到常见城市（号续是 baseIp）。
_PROFILE_CITIES = (
    (39.9042, 116.4074), (31.2304, 121.4737), (23.1291, 113.2644),
    (22.5431, 114.0579), (30.2741, 120.1551),
)


def _seed_int(seed: str) -> int:
    return int(hashlib.md5(("gzhzdfw-profile:" + (seed or "default"))
                           .encode("utf-8")).hexdigest()[:12], 16)


def _pick_pool_proxy(seed: str, n: int, group_name: str = "") -> str:
    """优先用代理池表（带健康状态/分组），其次 MP_PROXY_POOL，最后空。

    ★ 池里已有代理时**不跨组回退**：指定了 group 但该组没有可用代理，
      宁可返回空（本机 IP），也不要把别的组的 IP 混进来。
    """
    try:
        from core import db as _db
        rows = _db.list_proxies(enabled_only=True)
        if rows:
            return _db.pick_proxy(seed, group_name or "")
    except Exception:  # noqa: BLE001 - 池表不存在/未迁移时回退环境变量
        pass
    pool = [x.strip() for x in (settings.mp_proxy_pool or "").split(",") if x.strip()]
    return pool[(n >> 24) % len(pool)] if pool else ""


def browser_profile(seed: str, group_name: str = "") -> dict:
    """按账号生成稳定的完整浏览器身份（对齐号续 fingerprint_profile 维度）。"""
    n = _seed_int(seed)
    ua = _PROFILE_UAS[n % len(_PROFILE_UAS)]
    w, h = _PROFILE_VIEWPORTS[(n >> 8) % len(_PROFILE_VIEWPORTS)]
    dpr = (1.0, 1.25, 1.5)[(n >> 16) % 3]
    vendor, renderer = _PROFILE_GPU_INFO[(n >> 20) % len(_PROFILE_GPU_INFO)]
    lat, lon = _PROFILE_CITIES[(n >> 28) % len(_PROFILE_CITIES)]
    hw = (4, 8, 10, 12)[(n >> 4) % 4]
    mem = (4, 8, 16)[(n >> 6) % 3]
    battery = round(0.85 + 0.1 * ((n >> 3) % 10) / 10, 3)
    return {
        "ua": ua,
        "viewport": {"width": w, "height": h},
        "device_scale_factor": dpr,
        "locale": "zh-CN",
        "timezone_id": "Asia/Shanghai",
        "proxy": _pick_pool_proxy(seed, n, group_name),
        "proxy_group": group_name or "",
        "hardware_concurrency": hw,
        "device_memory": mem,
        "languages": ["zh-CN", "zh", "en-US", "en"],
        "do_not_track": None,
        "battery_level": battery,
        "geolocation": {"latitude": lat, "longitude": lon, "accuracy": 50000},
        "webgl_vendor": vendor,
        "webgl_renderer": renderer,
        "canvas_noise": (n % 13) + 1,
        "audio_noise": round(1e-4 * ((n % 97) + 1), 8),
        "font_noise": (n >> 8) % 160,
        "speech_noise": (n >> 9) % 100,
        "vendor": f"Google Inc.|{n}",
    }


def profile_init_script(seed: str, group_name: str = "") -> str:
    """把 profile 的硬件/噪声/地理/WebRTC 覆盖注入页面，让指纹真正不同。"""
    p = browser_profile(seed, group_name)
    noise = int(p["canvas_noise"])
    vendor = json.dumps(p["webgl_vendor"])
    renderer = json.dumps(p["webgl_renderer"])
    hw = int(p["hardware_concurrency"])
    mem = int(p["device_memory"])
    langs = json.dumps(p["languages"])
    battery = float(p["battery_level"])
    geo = p["geolocation"]
    audio = float(p["audio_noise"])
    return f"""(() => {{
      const NOISE = {noise};
      const AUDIO = {audio};
      try {{
        Object.defineProperty(navigator, 'hardwareConcurrency', {{get: () => {hw}}});
      }} catch (e) {{}}
      try {{
        Object.defineProperty(navigator, 'deviceMemory', {{get: () => {mem}}});
      }} catch (e) {{}}
      try {{
        Object.defineProperty(navigator, 'languages', {{get: () => {langs}}});
      }} catch (e) {{}}
      try {{
        Object.defineProperty(navigator, 'doNotTrack', {{get: () => null}});
      }} catch (e) {{}}
      try {{
        navigator.getBattery = () => Promise.resolve({{
          charging: true, chargingTime: 0, dischargingTime: null,
          level: {battery},
          addEventListener: () => {{}}, removeEventListener: () => {{}}
        }});
      }} catch (e) {{}}
      try {{
        const geo = {{latitude: {geo['latitude']}, longitude: {geo['longitude']},
                    accuracy: {geo['accuracy']}}};
        navigator.geolocation.getCurrentPosition = (ok) => ok({{
          coords: geo, timestamp: Date.now()
        }});
        navigator.geolocation.watchPosition = (ok) => {{ ok({{coords: geo, timestamp: Date.now()}}); return 1; }};
      }} catch (e) {{}}
      try {{
        window.RTCPeerConnection = undefined;
        window.webkitRTCPeerConnection = undefined;
      }} catch (e) {{}}
      try {{
        const orig = HTMLCanvasElement.prototype.toDataURL;
        HTMLCanvasElement.prototype.toDataURL = function(...a) {{
          try {{
            const ctx = this.getContext('2d');
            if (ctx && this.width && this.height) {{
              const d = ctx.getImageData(0, 0, this.width, this.height);
              for (let i = 0; i < d.data.length; i += 997) {{
                d.data[i] = (d.data[i] + NOISE) % 256;
              }}
              ctx.putImageData(d, 0, 0);
            }}
          }} catch (e) {{}}
          return orig.apply(this, a);
        }};
      }} catch (e) {{}}
      try {{
        const og = AudioBuffer.prototype.getChannelData;
        AudioBuffer.prototype.getChannelData = function(ch) {{
          const d = og.call(this, ch);
          for (let i = 0; i < Math.min(32, d.length); i++) d[i] += AUDIO;
          return d;
        }};
      }} catch (e) {{}}
      try {{
        const g = WebGLRenderingContext.prototype.getParameter;
        WebGLRenderingContext.prototype.getParameter = function(p) {{
          if (p === 37445) return {vendor};
          if (p === 37446) return {renderer};
          return g.apply(this, arguments);
        }};
      }} catch (e) {{}}
    }})();"""

# 扫码登录各阶段返回的 wx_errcode 含义(实测归纳, 官方无文档)
_ERRCODE_HINT = {
    408: "等待扫描(还没扫)",
    404: "已扫描, 等待手机确认",
    403: "已取消",
    405: "已确认, 登录成功",
    402: "二维码已过期",
    500: "二维码已过期",
    1000: "二维码参数错误",
}


def _is_image(b: bytes) -> bool:
    """判断是不是图片。

    ★ 踩过的坑: 微信这里返回的是 **JPEG**(`\\xff\\xd8` 只有 2 字节),
      用 `content[:4] in (..., b"\\xff\\xd8")` 比对**永远不相等**, 会误判成"没拿到图片"。
      必须用 startswith。
    """
    if not b or len(b) < 64:
        return False
    return (b.startswith(b"\x89PNG") or b.startswith(b"GIF8")
            or b.startswith(b"\xff\xd8") or b.startswith(b"BM"))


def _now() -> float:
    return time.time()


def _safe_json(text: str) -> Any:
    """尽量把响应解析成 json; 解析不了返回 None(微信有时返回 JSON.parse(...) 包装)。"""
    try:
        return json.loads(text)
    except Exception:
        m = re.search(r"\{.*\}", text or "", re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                return None
        return None


@dataclass
class MPAccount:
    """一个公众号的登录态。bizuin 是微信给每个号的固定数字 id。"""
    id: int = 0                  # 库里 mp_accounts.id(新登录时为 0, save 后回填)
    name: str = ""
    bizuin: str = ""
    nickname: str = ""
    cookies: dict[str, str] = field(default_factory=dict)
    token: str = ""
    #: 登录时使用的设备指纹（号续等工具会存；为空时按 bizuin 派生）
    fingerprint: str = ""
    updated_at: float = 0.0
    note: str = ""
    enabled: bool = True          # 封号/停用的号置 False，调度与续期都会跳过
    #: 谁负责续期：self=本项目 switch；haoxu=号续续期，本项目只同步凭证、不 switch
    #: ★ 两边同时 switch 会互相作废 session，必须二选一。
    renew_owner: str = "self"
    #: 账号级浏览器身份（每号独立，避免多号被关联）
    ua: str = ""
    proxy: str = ""
    #: 代理分组（按项目/账号组隔离，避免同组同 IP）
    proxy_group: str = ""
    #: 登录时使用的浏览器 profile（JSON：viewport/device_scale_factor/locale/timezone）
    browser_profile: str = ""
    #: 账号标签/分组（逗号分隔），用于筛选与批量操作
    tags: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.cookies and self.bizuin)

    @property
    def label(self) -> str:
        return self.nickname or self.name or (self.bizuin and f"号 {self.bizuin}") or "未命名号"

    def age_text(self) -> str:
        if not self.updated_at:
            return "从未登录"
        s = int(max(0, _now() - self.updated_at))
        if s < 3600:
            return f"{s // 60} 分钟前"
        if s < 86400:
            return f"{s // 3600} 小时前"
        return f"{s // 86400} 天前"


# ---------------- 加密存储 ----------------
# cookie 是完整登录态, 等同账号控制权, 落盘必须加密。
# key 来自 .env 的 MP_ENC_KEY(32 位 url-safe base64); 没配则自动生成一个并写回去。
# ★ 必须缓存: 否则每次调用都生成新 key, 存进去的 cookie 下次就读不回来了(踩过)。
_KEY: bytes | None = None


def _project_root():
    from pathlib import Path
    return Path(__file__).resolve().parent.parent


def _env_file():
    """mp 加密密钥所在的 .env。

    ★ 打包成 onefile 后 `_project_root()` 是 PyInstaller 的临时解包目录，
      往里生成的 key 重启就丢，已存 cookie 会全部解不开。frozen 时一律用
      GZH_HOME（桌面版是用户数据目录）。
    """
    from pathlib import Path

    try:
        from config.settings import HOME

        if getattr(sys, "frozen", False):
            return Path(HOME) / ".env"
        p = _project_root() / ".env"
        if p.exists():
            return p
        return Path(HOME) / ".env"
    except Exception:  # noqa: BLE001
        return _project_root() / ".env"


def reset_key_cache() -> None:
    global _KEY
    _KEY = None


def _key_from_env_file() -> str:
    """直接从 .env 里捞 MP_ENC_KEY(多条取最后一条)。

    settings 没读到时(比如 .env 被移到别处、或进程里已预设了空的 mp_enc_key)
    用来兜底, 避免走到"生成新 key"的分支 —— 那会把已存的 cookie 全废掉。
    """
    try:
        p = _env_file()
        if not p.exists():
            return ""
        last = ""
        for line in p.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if s.startswith("MP_ENC_KEY="):
                last = s.split("=", 1)[1].strip()
        return last
    except Exception:
        return ""


def _load_or_make_key() -> bytes:
    global _KEY
    if _KEY is not None:
        return _KEY
    from config.settings import settings
    k = (getattr(settings, "mp_enc_key", "") or "").strip()
    key = b""
    if k:
        try:
            key = k.encode()
        except Exception:
            key = b""
    # ★ settings 没拿到时先从 .env 文本里捞, 捞到了就直接用, 绝不生成新的。
    if not key:
        old = _key_from_env_file()
        if old:
            key = old.encode()
    # 只有在 .env 里确实一条都没有时, 才生成并写回 ——
    # ★ 这里曾经无脑追加, 结果同一个 .env 里堆了 3 条 MP_ENC_KEY,
    #   python-dotenv 取最后一条生效, 顺序一变 cookie 就全解不开。
    if not key and _HAS_CRYPTO:
        new = Fernet.generate_key().decode()
        env_path = _env_file()
        try:
            env_path.parent.mkdir(parents=True, exist_ok=True)
            with open(env_path, "a", encoding="utf-8") as f:
                f.write(f"\n# 自动生成: 加密 mp 登录态的密钥(勿提交 git)\nMP_ENC_KEY={new}\n")
        except OSError as exc:
            # 存不下就不要继续：否则 cookie 用临时 key 加密，重启后全解不开
            raise RuntimeError(
                f"无法保存 MP_ENC_KEY 到 {env_path}，请检查目录写权限"
            ) from exc
        key = new.encode()
    _KEY = key
    return key


def _encrypt(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False).encode()
    if _HAS_CRYPTO and _load_or_make_key():
        return Fernet(_load_or_make_key()).encrypt(raw).decode()
    import base64
    return "b64:" + base64.urlsafe_b64encode(raw).decode()


def _decrypt(blob: str) -> Any:
    if not blob:
        return None
    try:
        if blob.startswith("b64:"):
            import base64
            return json.loads(base64.urlsafe_b64decode(blob[4:]))
        if _HAS_CRYPTO and _load_or_make_key():
            return json.loads(Fernet(_load_or_make_key()).decrypt(blob.encode()))
        return json.loads(blob)
    except Exception:
        return None


# ---------------- 扫码登录(浏览器方案, 首选) ----------------
# ★ 为什么用浏览器而不是纯 HTTP:
#   纯 HTTP 需要逐个逆向 startlogin/二维码/轮询三个接口, 而实测发现**轮询根本不走 XHR**
#   (42 秒内零请求, 大概率是 WebSocket 推送), 逆向性价比极低。
#   改用真浏览器: 它自己会处理全部细节, 微信改接口也不影响, 只要网页还能登录就行。
#   纯 HTTP 版本保留为 `--fast` 备用(接口若是恢复成 XHR 就能用, 且更轻)。
QR_SELECTOR = "img.login__type__container__scan__qrcode"
_HOME_HINT = "cgi-bin/home"


def chromium_proxy(proxy_url: str, *, has_auth: bool = False) -> dict | None:
    """把账号代理转成 Chromium `launch(proxy=...)` 能接受的格式。

    ★ Chromium 不认 socks5h://（ERR_NO_SUPPORTED_PROXIES）；Chrome 的 socks5
      本身就是远端解析 DNS，所以这里统一转成 socks5。HTTP 请求层仍保留
      socks5h（requests/PySocks 需要显式 h）。

    ★ 2026-11-30 实测：Playwright 内置 Chromium **不支持带账号密码的 socks5**
      代理，`launch(proxy={'server':'socks5://..','username':..})` 直接抛
      `Browser does not support socks5 proxy authentication`，只报旧编辑器版本、
      看起来像平台改版，其实是浏览器根本没起来（重复发 9 条合并失败告警）。
      同一端口同时接受 HTTP CONNECT（tx01/tx02 实测均通过），且带认证的 HTTP
      代理 Playwright 支持，所以有认证时改用 `http://` 连同一个 host:port。
      指纹只与 UA/Cookie 相关，出口 IP 不变，账号身份不受影响。
    """
    if not proxy_url:
        return None
    from urllib.parse import urlparse

    u = urlparse(proxy_url)
    if not (u.scheme and u.hostname):
        return {"server": proxy_url}
    auth = bool(u.username and u.password) or has_auth
    scheme = "socks5" if u.scheme.lower().startswith("socks") else u.scheme
    if scheme == "socks5" and auth:
        scheme = "http"
    pd = {"server": f"{scheme}://{u.hostname}:{u.port or 1080}"}
    if u.username:
        pd["username"] = u.username
    if u.password:
        pd["password"] = u.password
    return pd


def scan_login_browser(name: str, timeout: float = 300,
                       qr_png: str = "", log=print,
                       headless: bool = False, on_qr=None,
                       select_account: str = "",
                       ua: str = "", proxy: str = "",
                       viewport: dict | None = None,
                       device_scale_factor: float = 1.0,
                       timezone_id: str = "Asia/Shanghai",
                       locale: str = "zh-CN",
                       init_script: str = "") -> MPAccount:
    """用 Playwright 打开真实登录页, 等扫码成功后导出 cookie。

    ★ headless=False(默认): 直接弹浏览器窗口, 用户扫窗口里的二维码最顺手。
    ★ headless=True: 不弹窗, 只把二维码截图存成 qr_png —— 适合远程/无人值守场景。
    ★ on_qr: 二维码截图保存后的回调（续期时用它把图片弹到桌面并发提醒）。
    ★ select_account: 扫码后若出现多账号列表，自动按昵称点选目标号。
      实测坑：微信同时有小程序/多个公众号时，默认会落在列表第一项，
      2026-10-27 两次扫成了 bizuin=3713663548 / 3322059370（后者是小程序）。
    ★ ua/proxy/viewport/device_scale_factor/init_script: 账号级浏览器身份。
      多号不被关联时，每个号用自己的一套（见 `browser_profile()`）。

    返回的 MPAccount 与 scan_login() 完全同构, 后续建草稿走同一套代码。
    """
    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        raise MPLoginError("加载playwright", f"{e}",
                           "pip install playwright && playwright install chromium")

    ua_or = ua or UA
    proxy_or = proxy or settings.mp_proxy
    with sync_playwright() as p:
        launch_kw: dict = {"headless": headless}
        if proxy_or:
            # 登录浏览器必须和后续 HTTP 请求走同一个出口，否则服务端会看到
            # “登录 IP / 续期 IP”不一致。
            launch_kw["proxy"] = chromium_proxy(proxy_or)
        b = p.chromium.launch(**launch_kw)
        vp = viewport or {"width": 1280, "height": 1024}
        ctx = b.new_context(user_agent=ua_or, device_scale_factor=device_scale_factor,
                            locale=locale, timezone_id=timezone_id, viewport=vp)
        if init_script:
            try:
                ctx.add_init_script(init_script)
            except Exception:  # noqa: BLE001 - 噪声注入失败不影响登录
                pass
        pg = ctx.new_page()
        try:
            pg.bring_to_front()   # 计划任务/多窗口时把登录页提到最前，避免用户看不到
        except Exception:
            pass
        # ★ 捕获登录页 JS 生成的真实设备指纹（prelogin/startlogin/ask 都带它）。
        #   switchacct 必须原样带同一个值；用 md5(bizuin) 派生会被服务端判成
        #   异常设备（实测 switch 返回 ret=0，但 get_acct_list/编辑器立刻 200003）。
        captured = {"fingerprint": ""}

        def _on_req(req) -> None:
            if captured["fingerprint"]:
                return
            blob = (req.url or "") + "\n" + (req.post_data or "")
            m = re.search(r"fingerprint=([0-9a-fA-F]{32})", blob)
            if m:
                captured["fingerprint"] = m.group(1).lower()

        pg.on("request", _on_req)
        try:
            pg.goto(MP + "/", wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            b.close()
            raise MPLoginError("打开登录页", f"{type(e).__name__}: {e}", "检查网络")

        # 等二维码出现; 找不到就尝试点一下"扫码登录"入口
        try:
            el = pg.wait_for_selector(QR_SELECTOR, timeout=20000)
        except Exception:
            for sel in ("text=扫码登录", ".login__type__container__scan__qrcode",
                        "text=使用帐号登录"):
                try:
                    pg.click(sel, timeout=3000)
                    break
                except Exception:
                    continue
            try:
                el = pg.wait_for_selector(QR_SELECTOR, timeout=15000)
            except Exception:
                try:
                    pg.screenshot(path=qr_png or "logs/mplogin_page.png")
                    log(f"  登录页截图已存: {qr_png or 'logs/mplogin_page.png'}")
                except Exception:
                    pass
                b.close()
                raise MPLoginError("找二维码", "登录页里没找到二维码元素",
                                   "微信登录页改版了, 需更新 QR_SELECTOR")
        pg.wait_for_timeout(1200)   # 等图渲染完
        if qr_png:
            try:
                el.screenshot(path=qr_png)
                # 登录 profile 的 DPR 可能是 1.0（真实设备），二维码截图会偏小；
                # 只为“弹到桌面给人扫”放大，不影响浏览器真实 DPR。
                try:
                    from PIL import Image
                    im = Image.open(qr_png)
                    if im.width < 400:
                        im = im.resize((im.width * 3, im.height * 3), Image.LANCZOS)
                        im.save(qr_png)
                except Exception:  # noqa: BLE001
                    pass
                log(f"  二维码已存: {qr_png}")
                if on_qr:
                    try:
                        on_qr(qr_png)
                    except Exception as e:  # noqa: BLE001 - 回调失败不影响扫码
                        log(f"  (二维码回调失败: {e})")
            except Exception as e:
                log(f"  (二维码截图失败: {e})")

        if headless:
            log("  → 请用微信扫二维码图片, 并在手机上点确认")
        else:
            log("  → 浏览器窗口已弹出, 请用微信扫窗口里的二维码并点确认")
        log("  ★ 手机上若出现「登录后，免扫码切换我的公众号、服务号、小程序」，请务必勾上")
        log("    （勾上 permit=1 → 以后自动 switch 续期；不勾则每 4 天需要扫一次码）")
        log("  ★ 若浏览器里出现账号列表，请在窗口里点选要登录的那个公众号")
        # ★ 勾选框可能在桌面端确认页(也可能只在手机端)，这里做**尽力而为**的自动勾选：
        #   找到带“免扫码切换”文字且包含 checkbox 的容器就点一下，找不到不影响登录。
        checked = False
        selected = False
        selected_at = 0.0
        deadline = time.time() + int(timeout)
        while time.time() < deadline:
            # ★ 只认真正进了首页。以前还认 "token=" in url —— 但**账号选择页**
            #   也带 token，结果扫码后立刻 break，根本没点目标号，登录落到了
            #   列表第一项（实测 10-27 两次扫成 3713663548 / 3322059370 小程序）。
            if _HOME_HINT in pg.url:
                break
            # 多账号列表：按昵称点选目标公众号；点完 4s 没跳转就重试
            # （列表可能还没渲染完，一次没点中不能直接放弃）。
            if select_account and (not selected or time.time() - selected_at > 4):
                try:
                    picked = bool(pg.evaluate("""(name) => {
                        const all = [...document.querySelectorAll('a,button,li,div,span,p')];
                        const exact = all.filter(n => n.textContent
                            && n.textContent.trim() === name);
                        const inList = exact.find(n => n.closest(
                            '[class*="account"],[class*="list"],[role="list"],li'));
                        const hit = inList || exact[0];
                        if (!hit) return false;
                        const clickable = hit.closest(
                            'a,button,li,[role="button"],[class*="account"]') || hit;
                        try { clickable.click(); } catch (e) { hit.click(); }
                        // 有些版本选完还要点「进入/确定」才跳转
                        const btn = [...document.querySelectorAll('a,button')].find(
                            n => /^(进入|确定|下一步|确认)$/.test(
                                (n.textContent || '').trim()));
                        if (btn) { try { btn.click(); } catch (e) {} }
                        return true;
                    }""", select_account))
                    if picked:
                        selected = True
                        selected_at = time.time()
                        log(f"  → 已点选目标账号: {select_account}（等待页面跳转）")
                except Exception:  # noqa: BLE001 - 点选失败不影响手动操作
                    pass
            if not checked:
                try:
                    checked = bool(pg.evaluate("""() => {
                        const nodes = [...document.querySelectorAll('label,div,span,p')];
                        const hit = nodes.find(n => n.textContent
                            && n.textContent.includes('免扫码切换')
                            && n.querySelector('input[type=checkbox]'));
                        if (!hit) return false;
                        const cb = hit.querySelector('input[type=checkbox]');
                        if (!cb.checked) cb.click();
                        return cb.checked;
                    }"""))
                    if checked:
                        log("  ✓ 已勾选「登录后，免扫码切换我的公众号、服务号、小程序」")
                except Exception:  # noqa: BLE001 - 勾选失败不影响登录
                    pass
            pg.wait_for_timeout(600)
        else:
            try:
                pg.screenshot(path="logs/mplogin_timeout.png")
                log("  超时截图: logs/mplogin_timeout.png")
            except Exception:
                pass
            b.close()
            raise MPLoginError("等待扫码", f"{int(timeout)} 秒内没等到登录成功",
                               "重试; 二维码约 5 分钟过期, 扫完记得在手机上点确认")

        # 登录成功: 收 cookie + token
        raw_cookies = {c["name"]: c["value"] for c in ctx.cookies()
                       if "weixin.qq.com" in (c.get("domain") or "")}
        final_url = pg.url
        acct = MPAccount(name=name, cookies=raw_cookies,
                         updated_at=_now(), note="browser",
                         ua=ua_or, proxy=proxy_or)
        if captured["fingerprint"]:
            acct.fingerprint = captured["fingerprint"]
            log(f"  ✓ 已捕获登录指纹: {acct.fingerprint[:8]}…（switch 会原样复用）")
        acct.token = token_from_redirect(final_url) or ""
        if not acct.token:
            m = re.search(r"[?&]token=(\d+)", final_url)
            acct.token = m.group(1) if m else ""
        try:
            acct.bizuin = _find_bizuin(session_from(acct), raw_cookies)
            html = pg.content()
            acct.nickname = _find_nickname(html)
        except Exception:
            pass
        b.close()

    if not acct.token:
        raise MPLoginError("提取token",
                           f"登录成功但 URL 里没有 token: {final_url[:120]}",
                           "该微信号可能既不是管理员也不是运营者")
    log(f"  ✓ 登录成功: {acct.label or name}, bizuin={acct.bizuin or '(未知)'}")
    return acct


# ---------------- 扫码登录(纯 HTTP 方案, 备用) ----------------
class MPLoginError(RuntimeError):
    """带"下一步该干什么"的登录错误。"""

    def __init__(self, step: str, detail: str, hint: str = ""):
        self.step, self.detail, self.hint = step, detail, hint
        super().__init__(f"[{step}] {detail}" + (f" → {hint}" if hint else ""))


def _apply_identity(s: requests.Session, ua: str = "", proxy: str = "") -> None:
    """补齐 UA + 出口代理 + UA-CH 头；支持账号级覆盖。

    ★ 多号不被关联：每个号必须用自己稳定的 UA / 指纹 / 代理。
      传空则回退到全局 `MP_UA` / `MP_PROXY`。
    """
    ua = ua or UA
    s.headers["User-Agent"] = ua
    proxy = proxy or settings.mp_proxy
    if proxy:
        s.proxies.update({"http": proxy, "https": proxy})
    m = re.search(r"Chrome/(\d+)", ua)
    if m:
        v = m.group(1)
        s.headers["sec-ch-ua"] = (
            f'"Chromium";v="{v}", "Not=A?Brand";v="24", "Google Chrome";v="{v}"')
        s.headers["sec-ch-ua-mobile"] = "?0"
        s.headers["sec-ch-ua-platform"] = '"Windows"'


def _sess() -> requests.Session:
    s = requests.Session()
    # ★ 必须关掉 trust_env：`requests` 每次请求都会读 HTTP_PROXY/HTTPS_PROXY/
    #   ALL_PROXY 环境变量，**并且覆盖 session.proxies**（merge_setting 里
    #   环境那层是 update 到 session 之上的）。实测事故（2026-11-24）：
    #   某代理客户端在系统里留下了 `HTTPS_PROXY=http://127.0.0.1:22787`，
    #   客户端一关，端口无人监听 → 全部 13 个号续期同时报
    #   `ProxyError ... 127.0.0.1:22787 目标计算机积极拒绝`，
    #   而账号自己的 socks 代理（tx01/tx02.tianxingip.com）根本没被用上。
    #   本模块的出口必须只由账号级 proxy / MP_PROXY 决定（多号不同 IP 是硬需求），
    #   环境变量属于「运行这台机器的人」而非「这个公众号」，不能混进来。
    s.trust_env = False
    s.headers.update({
        "User-Agent": UA,
        "Referer": MP + "/",
        "Accept": "application/json, text/plain, */*",
        "X-Requested-With": "XMLHttpRequest",
    })
    _apply_identity(s)
    return s


def scan_login(name: str, timeout: float = 180,
               qr_png: str = "", log=print) -> MPAccount:
    """完整扫码登录流程。返回带 cookie/token/bizuin 的 MPAccount。

    ★ 流程来自多个开源实现的交叉验证, 与"直觉写法"差异很大, 别按直觉改:
      1) startlogin 必须 **POST 表单**(不是 GET), 且要带 login_type=3 + sessionid(毫秒)
      2) **uuid 在 cookie 里**(不是响应 JSON 里)
      3) 二维码是 scanloginqrcode?...&random=毫秒, **不需要 uuid 参数**
      4) 轮询 ask_verify 读 window.wx_errcode: 405=已确认, 404=已扫待确认, 408=未扫
    每一步失败都抛 MPLoginError, 里面带原始响应片段, 便于定位平台改了哪里。
    """
    s = _sess()
    acct = MPAccount(name=name)

    # 1) 首页: 拿初始 cookie(ua_id 等)
    try:
        r = s.get(MP + "/", timeout=20)
    except Exception as e:
        raise MPLoginError("打开mp首页", f"{type(e).__name__}: {e}", "检查网络/DNS")
    if r.status_code != 200:
        raise MPLoginError("打开mp首页", f"HTTP {r.status_code}", "可能被临时限流, 稍后重试")

    # 2) startlogin —— POST 表单, 扫码模式 login_type=3
    ms = int(_now() * 1000)
    form = {
        "userlang": "zh_CN", "redirect_url": "", "login_type": "3",
        "sessionid": str(ms), "token": "", "lang": "zh_CN",
        "f": "json", "ajax": "1",
    }
    try:
        r = s.post(MP + "/cgi-bin/bizlogin", params={"action": "startlogin"},
                   data=form, timeout=20,
                   headers={"Referer": MP + "/", "Origin": MP,
                            "Content-Type": "application/x-www-form-urlencoded"})
    except Exception as e:
        raise MPLoginError("startlogin", f"{type(e).__name__}: {e}",
                           "网络问题, 或接口已变更")
    js = _safe_json(r.text) or {}

    # 3) uuid: 响应 JSON 里直接有(实测), cookie 里也有一份, 两处都认
    uuid = (js.get("uuid") or (js.get("qrcode") or {}).get("uuid")
            or s.cookies.get("uuid") or "")
    if not uuid:
        raise MPLoginError(
            "取uuid",
            f"cookie={list(s.cookies.keys())}; 响应={r.text[:200]!r}",
            "微信改了 startlogin; 需要抓包对齐(注意它要 POST 表单, 不是 GET)")
    acct.note = f"uuid={uuid[:8]}…"

    # 4) 二维码: 多个已知形态都试一遍, 取第一个真是图片的
    qr_bytes = b""
    qr_tried = []
    for qurl in (
        f"{MP}/cgi-bin/scanloginqrcode?action=getqrcode&random={ms}",
        f"{MP}/cgi-bin/scanloginqrcode?action=getqrcode&uuid={uuid}",
        f"{MP}/cgi-bin/loginqrcode?action=getqrcode&param=4300&rd={ms}",
    ):
        try:
            q = s.get(qurl, timeout=20, headers={"Referer": MP + "/"})
            qr_tried.append(f"{qurl.split('?')[-1][:38]}→{q.status_code}/{len(q.content)}B")
            if _is_image(q.content):
                qr_bytes = q.content
                break
        except Exception as e:
            qr_tried.append(f"err:{type(e).__name__}")
    if not qr_bytes:
        raise MPLoginError("取二维码", "三种形态都没拿到图片: " + "; ".join(qr_tried),
                           "接口变更, 需抓包对齐")
    if qr_png:
        try:
            with open(qr_png, "wb") as f:
                f.write(qr_bytes)
            log(f"  二维码已存: {qr_png}")
        except Exception as e:
            log(f"  (二维码存盘失败, 忽略: {e})")
    _print_qr_ascii(qr_bytes, log)

    # 5) 轮询扫码结果
    log("  → 请用微信扫上面的二维码, 并在手机上点确认")
    deadline = _now() + timeout
    confirm_url = ""
    last_code = None
    while _now() < deadline:
        time.sleep(1.5)
        try:
            r = s.get(MP + "/cgi-bin/bizlogin",
                      params={"action": "ask_verify", "uuid": uuid, "lang": "zh_CN"},
                      timeout=20)
            m = re.search(r"wx_errcode\s*=\s*(\d+)", r.text)
            code = int(m.group(1)) if m else -1
        except Exception as e:
            log(f"  (轮询出错, 继续: {e})")
            continue
        if code != last_code and code in _ERRCODE_HINT:
            log(f"    状态: {_ERRCODE_HINT[code]}")
            last_code = code
        if code == 405:
            m2 = re.search(r'wx_redirect\s*=\s*"([^"]+)"', r.text)
            confirm_url = m2.group(1).replace("\\x26", "&") if m2 else ""
            break
        if code in (402, 500):
            raise MPLoginError("扫码", "二维码已过期", "重新执行登录命令")
        if code == 403:
            raise MPLoginError("扫码", "已取消", "重新执行登录命令")
        if code not in _ERRCODE_HINT:
            raise MPLoginError("扫码", f"未知 wx_errcode={code}; 响应={r.text[:200]!r}",
                               "微信可能改了 ask_verify, 需人工抓包对齐")
    else:
        raise MPLoginError("扫码", f"{int(timeout)} 秒内未完成扫码", "重试, 手机确认要快一点")

    # 6) 落定 cookie: 有 redirect 就跟随, 没有就补一次 action=login
    if confirm_url:
        if confirm_url.startswith("http://"):
            confirm_url = "https://" + confirm_url[len("http://"):]
        try:
            r = s.get(confirm_url, timeout=25, allow_redirects=True)
        except Exception as e:
            raise MPLoginError("登录回调", f"{type(e).__name__}: {e}")
    else:
        log("  (没拿到 wx_redirect, 改用 action=login 补一次)")
        try:
            r = s.post(MP + "/cgi-bin/bizlogin", params={"action": "login"},
                       data={"userlang": "zh_CN", "token": "", "lang": "zh_CN",
                             "f": "json", "ajax": "1"}, timeout=25)
        except Exception as e:
            raise MPLoginError("登录回调", f"{type(e).__name__}: {e}")

    # 7) 提 token / bizuin / 昵称
    #    token 优先从 redirect_url 里取(最可靠), 拿不到再回到页面里正则
    acct.cookies = _cookies_to_dict(s)
    acct.token = token_from_redirect(r.text) or extract_token(s)
    acct.bizuin = _find_bizuin(s, acct.cookies)
    acct.nickname = _find_nickname(r.text) or acct.nickname
    acct.updated_at = _now()
    if not acct.token:
        raise MPLoginError(
            "提取token",
            f"cookie 已拿到({len(acct.cookies)} 个)但没找到 token",
            "该微信号可能既不是管理员也不是运营者; 先让号主把你绑为运营者再试")
    return acct


def _cookies_to_dict(s: requests.Session) -> dict[str, str]:
    """导出 session cookie 为 dict。

    ★ 2026-10-28 实测：switch 之后 jar 里会同时存在
      - 登录时导入的**无域名**旧 `slave_sid`
      - 服务端 Set-Cookie 下发的 `mp.weixin.qq.com` **新** `slave_sid`
      直接按迭代顺序覆盖，可能把旧值写回库 → 新会话 200003（看起来像 switch 失败）。
      所以**域名匹配 mp.weixin.qq.com 的 cookie 优先**，无域名的只补缺。
    """
    out: dict[str, str] = {}
    for c in s.cookies:
        domain = getattr(c, "domain", "") or ""
        if domain and "weixin.qq.com" in domain:
            out[c.name] = c.value
    for c in s.cookies:
        if c.name not in out:
            out[c.name] = c.value
    return out


def _print_qr_ascii(png_bytes: bytes, log) -> None:
    """终端里画 ASCII 二维码, 免得为了扫码再开图片查看器。"""
    try:
        import io

        from PIL import Image
        im = Image.open(io.BytesIO(png_bytes)).convert("L").resize((40, 20))
        px = im.load()
        lines = []
        for y in range(20):
            lines.append("".join("  " if px[x, y] > 128 else "██" for x in range(40)))
        log("\n".join(lines))
    except Exception as e:
        log(f"  (ASCII 二维码失败, 用图片文件扫: {e})")


def token_from_redirect(text: str) -> str:
    """从 bizlogin 的 redirect_url 里取 token —— **比抓页面正则可靠得多**。

    登录成功后微信会返回形如
        {"redirect_url": ".../cgi-bin/home?t=home/index&lang=zh_CN&token=1234567890"}
    token 直接就在 URL 里, 不用再去页面里碰运气。
    """
    m = re.search(r'redirect_url["\']?\s*[:=]\s*["\']([^"\']+)', text)
    if m:
        u = m.group(1).replace("\\x26", "&").replace("\\/", "/")
        m2 = re.search(r"[?&]token=(\d+)", u)
        if m2:
            return m2.group(1)
    m3 = re.search(r"[?&]token=(\d{4,})", text)
    return m3.group(1) if m3 else ""


def fetch_root_token(s: requests.Session) -> str:
    """从 mp 根目录页抠 token —— **cookie 导入路线的 token 唯一可靠来源**。

    ★ 2026-10-22 实测结论(与号续实现交叉验证):
      微信给 /cgi-bin/* 页面加了 CSRF 校验: **不带 token 参数的请求一律返回
      "请重新登录" 页(内嵌 ret="200040" invalid csrf token)**。
      老代码的探测 URL 全都不带 token, 于是每个页面都拿到登录页,
      表现为"cookie 有效但拿不到 token" —— 根因不是权限, 是缺参数。
      token 本身在**根目录页** `https://mp.weixin.qq.com/` 的 commonData 里
      (`token=1468566317`), 会话内稳定不变(连拉 3 次相同)。
      号续的做法一致: 它的字节码里有 `[?&]token=([^&]+)` + `/cgi-bin/home`
      + `//mp.weixin.qq.com/` 三个 pattern, 就是先开根页再带 token 打后台。
    """
    try:
        r = s.get(MP + "/", timeout=20)
    except Exception:
        return ""
    if r.status_code != 200 or not r.text:
        return ""
    m = (re.search(r"[?&]token=(\d{4,})", r.text)
         or re.search(r"""token\s*[:=]\s*["']?(\d{4,})""", r.text))
    return m.group(1) if m else ""


def extract_token(s: requests.Session) -> str:
    """从后台页面里抠 token。微信没有单独接口, 只能从页面 URL/HTML 里正则。

    顺序: ① 根目录页(权威来源, 见 fetch_root_token 注释)
          ② 带上根页 token 再探各后台页(确认 token 真的能用)
          ③ 老式探测(扫码登录后 redirect_url 自带 token 的场景)
    """
    token = fetch_root_token(s)
    if token:
        return token
    probes = [
        MP + "/cgi-bin/home?t=home/index&lang=zh_CN",
        MP + "/cgi-bin/settingpage?t=setting/index&action=index&lang=zh_CN",
        MP + "/cgi-bin/appmsg?t=media/list&lang=zh_CN",
    ]
    for url in probes:
        try:
            r = s.get(url, timeout=20)
        except Exception:
            continue
        m = (re.search(r"[?&]token=(\d+)", r.url)
             or re.search(r'token\s*[:=]\s*["\']?(\d{4,})', r.text))
        if m:
            return m.group(1)
    return ""


def _find_bizuin(s: requests.Session, cookies: dict[str, str],
                 token: str = "") -> str:
    if "bizuin" in cookies:
        return cookies["bizuin"]
    try:
        params = {"t": "home/index", "lang": "zh_CN"}
        if token:
            params["token"] = token
        r = s.get(MP + "/cgi-bin/home", params=params, timeout=20)
        m = (re.search(r"bizuin\s*[:=]\s*['\"]?(\d+)", r.text)
             or re.search(r'"uin"\s*:\s*"?(\d+)', r.text))
        if m:
            return m.group(1)
    except Exception:
        pass
    return ""


def _find_nickname(html: str) -> str:
    for pat in (r'["\']nick_name["\']\s*:\s*["\']([^"\']{1,40})["\']',
                r'<span class="nickname">([^<]{1,40})</span>'):
        m = re.search(pat, html)
        if m:
            return m.group(1)
    return ""


def _looks_logged_out(body: str) -> bool:
    """识别"请重新登录"页。

    ★ 这个页面的形态: 正文含"请重新"+ 跳转 `/cgi-bin/loginpage?url=...`,
      内嵌 `var ret="200040"`。老代码只查 "action=login" 会**漏判**
      (该页没有 action=login 字样), 于是 probe 假阳性放过过期 cookie。
    """
    head = body[:4000]
    return ("请重新" in head
            or "loginpage?url=" in head
            or ("action=login" in head and "登录" in head))


# ---------------- 已有 cookie 直接导入 ----------------
def parse_cookie(raw: str) -> dict[str, str]:
    """解析粘贴来的 cookie。支持三种常见形态:

        1) 浏览器 DevTools 里复制的:  `k1=v1; k2=v2`
        2) 带换行的多行粘贴:          `k1=v1\nk2=v2`
        3) JSON:                      `{"k1":"v1","k2":"v2"}`
    """
    raw = (raw or "").strip()
    if not raw:
        return {}
    if raw.startswith("{"):
        try:
            d = json.loads(raw)
            if isinstance(d, dict):
                return {str(k): str(v) for k, v in d.items() if v is not None}
        except Exception:
            pass
    out: dict[str, str] = {}
    for part in re.split(r"[;\n]+", raw):
        part = part.strip().rstrip(";")
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and v:
            out[k] = v
    return out


def mask_cookie(cookies: dict[str, str]) -> str:
    """给日志用的脱敏摘要: 只显示有哪些 key 和前 4 位, 绝不回显完整值。"""
    if not cookies:
        return "(空)"
    parts = [f"{k}={v[:4]}…" if len(v) > 4 else f"{k}=…"
             for k, v in list(cookies.items())[:6]]
    more = "" if len(cookies) <= 6 else f" 等 {len(cookies)} 项"
    return ", ".join(parts) + more


def import_cookie(raw: str, name: str = "", log=print) -> MPAccount:
    """导入一份已有 cookie(从浏览器复制), 校验通过后返回可用的 MPAccount。

    ★ 走这条路的场景: 已经在浏览器里登录好了, 不想再扫一次码。
    ★ 一定要校验: 光解析出键值对不代表登录态有效, 必须真发一次请求确认。
    """
    cookies = parse_cookie(raw)
    if not cookies:
        raise MPLoginError("解析cookie", "没解析出任何键值对",
                           "格式应为 k1=v1; k2=v2, 或 {\"k1\":\"v1\"}")
    log(f"  解析到 {len(cookies)} 项: {mask_cookie(cookies)}")

    acct = MPAccount(name=name or "", cookies=cookies)
    s = session_from(acct)

    # 先确认登录态真的有效, 再花力气去提 token
    # ★ 实测 2026-10-28: 号续存的是最小会话(9~10 字段)+单独的 token/fingerprint。
    #   原始快照失效是 200003(会话过期), 不是缺 wxuin; 带 token 时去掉 wxuin 仍可用。
    #   这里只在"没有 wxuin 且调用方也没给 token"时提醒, 避免误导。
    if "wxuin" not in cookies:
        log("  ! cookie 里没有 wxuin：若没有另行提供 token，根页可能取不到 token；"
            "号续式最小 cookie 请同时带 token/fingerprint")
    ok, msg = probe(acct)
    if not ok:
        raise MPLoginError("校验cookie", f"cookie 无效: {msg}",
                           "先确认会话是否已过期(200003)；如未带 token，再检查是否缺 "
                           "wxuin。号续式最小 cookie 需同时提供 token/fingerprint")

    acct.token = extract_token(s)
    acct.bizuin = _find_bizuin(s, cookies, acct.token)
    try:
        params = {"t": "home/index", "lang": "zh_CN"}
        if acct.token:
            params["token"] = acct.token
        r = s.get(MP + "/cgi-bin/home", params=params, timeout=20)
        acct.nickname = _find_nickname(r.text)
    except Exception:
        pass
    acct.updated_at = _now()
    if not acct.token:
        raise MPLoginError("提取token", "cookie 有效但拿不到 token",
                           "根目录页没给出 token: 登录态可能已过期, 或这个微信号没绑任何公众号; "
                           "在浏览器里重新登录 mp 后台并复制完整 cookie")

    # ★ 关键: 导入时只验"能读列表"会漏掉"不能写草稿"的 cookie。
    #   实测号C 的导入 cookie: probe 有效, 建草稿 200003, 编辑器页是"请重新登录"。
    try:
        can, why = can_edit(acct)
    except Exception as e:  # noqa: BLE001
        can, why = False, f"编辑器探测异常: {e}"
    if can:
        acct.note = "cookie"
        log(f"  ✓ {why}")
    else:
        acct.note = "cookie(只读)"
        log(f"  ! {why}")
        log("  → 这个 cookie 建草稿会失败; 请用 mplogin 扫码登录该号，"
            "或从**该号自己的**浏览器登录态重新导出完整 cookie")

    log(f"  ✓ 校验通过: {acct.label}, bizuin={acct.bizuin or '(未知)'}, "
        f"token 长度 {len(acct.token)}")
    return acct


# ---------------- 登录态有效性 ----------------
def session_from(acct: MPAccount) -> requests.Session:
    """用存档 cookie 重建 session；账号级 UA/代理优先。"""
    s = _sess()
    if acct.ua or acct.proxy:
        _apply_identity(s, acct.ua, acct.proxy)
    if acct.cookies:
        s.cookies.update(cookiejar_from_dict(acct.cookies))
    return s


_INVALID_RET = re.compile(r'"ret"\s*:\s*200003')


def _looks_invalid_session(body: str) -> bool:
    """读接口返回里是否有"会话失效"。

    ★ 这里踩过一个假阳性: 原代码写的是 `"ret.*=.*200003" in body` ——
      那是**字面量**不是正则, 永远匹配不到 JSON 里的 `"ret":200003`,
      于是 200003 的会话被 probe 判成"有效", 到建草稿才炸。
    """
    b = body or ""
    return "invalid session" in b or bool(_INVALID_RET.search(b))


def _looks_error_page(body: str) -> bool:
    """识别会话失效时的**通用错误页**(第三种失效形态)。

    ★ 2026-11-27 实测: cookie 全部过期后, /cgi-bin/appmsg?t=media/list 返回
      HTTP 200 + ~15KB 错误页(head 引 `layout/error.*.css`, 正文
      "登录超时， 请重新登录"), 既不是登录页(文案位置在 head 4000 字符之外,
      `_looks_logged_out` 只查 head, 漏)也不是 200003 JSON
      (`_looks_invalid_session` 漏) —— probe 于是假阳性放行,
      到建草稿(operate_appmsg 返回 200003)才炸。
      判据刻意双关键词, 避免误杀后台页里可能内嵌的"登录超时"JS 常量。
    """
    b = body or ""
    return "layout/error" in b or ("登录超时" in b and "重新登录" in b)


EDITOR_URL = "/cgi-bin/appmsg?t=media/appmsg_edit_v2&action=edit&isNew=1&type=10&lang=zh_CN"


def _looks_editor(html: str) -> bool:
    """页面是不是图文编辑器（而不是"请重新登录"）。

    实测: 扫码登录的号能拿到 218KB 的编辑器页（含 js_editor/appmsg_edit）；
    一个"只能读列表"的导入 cookie 会拿到 15KB 的登录页。只看状态码会误判，
    必须看页面特征。
    """
    t = html or ""
    if "请重新登录" in t or "action=login" in t:
        return False
    return any(k in t for k in ("js_editor", "appmsg_edit", "ProseMirror", "title-editor"))


def can_edit(acct: MPAccount, timeout: int = 20) -> tuple[bool, str]:
    """探测这个登录态**能不能打开图文编辑器**（建草稿的前置条件）。

    ★ 与 `probe()` 的区别: probe 只读 `appmsg?t=media/list`，能读列表不代表
      能写。实测导入的号C: probe 通过、编辑器页却是"请重新登录"，
      建草稿报 200003 invalid session。这个函数就是补这个差距。
    """
    if not acct.cookies:
        return False, "没有 cookie"
    s = session_from(acct)
    token = fetch_root_token(s) or acct.token
    if token:
        acct.token = token
    url = MP + EDITOR_URL + f"&token={token}"
    try:
        r = s.get(url, timeout=timeout, allow_redirects=True)
    except Exception as e:  # noqa: BLE001
        return False, f"网络错误: {type(e).__name__}: {e}"
    if r.status_code != 200:
        return False, f"HTTP {r.status_code}"
    if not _looks_editor(r.text):
        return False, "只能读后台，不能打开图文编辑器(cookie 缺写会话/权限)"
    return True, "可打开编辑器(可建草稿)"


def probe(acct: MPAccount) -> tuple[bool, str]:
    """探测登录态是否还有效。只读, 不写任何东西。

    返回 (是否有效, 说明)。失效时说明会给出下一步。

    ★ 必须带 token 参数(/cgi-bin/* 的 CSRF 校验, 详见 fetch_root_token 注释),
      不带会被"请重新登录"页骗过 —— 老代码就在这里假阳性。
    """
    if not acct.cookies:
        return False, "没有 cookie, 需要重新扫码登录"
    s = session_from(acct)
    token = fetch_root_token(s) or acct.token
    if not token:
        return False, "根目录页拿不到 token, 登录态可能已失效, 需重新扫码/导入"
    try:
        r = s.get(MP + "/cgi-bin/appmsg",
                  params={"t": "media/list", "action": "list",
                          "token": token, "lang": "zh_CN"},
                  timeout=20)
    except Exception as e:
        return False, f"网络错误: {type(e).__name__}: {e}"
    body = r.text
    # 登录态失效时微信会返回登录页(而不是 json)
    if _looks_logged_out(body):
        return False, "登录态已失效(cookie 过期), 需重新扫码"
    if r.status_code != 200:
        return False, f"HTTP {r.status_code}"
    if _looks_invalid_session(body):
        return False, "session 失效(200003), 需重新扫码"
    if _looks_error_page(body):
        return False, "登录超时错误页(会话已失效), 需重新扫码"
    return True, f"有效({acct.age_text()}更新)"


def relogin_hint(acct: MPAccount) -> str:
    return (f"号「{acct.label}」登录态失效, 重新执行: "
            f"python main.py mplogin --name \"{acct.name or acct.bizuin}\"")


def refresh_token(acct: MPAccount, s: requests.Session | None = None) -> tuple[str, bool]:
    """从根目录页刷 token 并写回 acct.token。返回 (token, 是否有变化)。

    ★ 为什么需要: 草稿创建(mp_draft)用的是**存库的 acct.token**。token 一般稳定,
      但一旦服务端轮换, 存库 token 过期会让建草稿报 412 "token 错误或已过期"。
      续期时顺手刷掉, 把这条隐患降到零。一次 GET / 的成本约 200KB。
    """
    s = s or session_from(acct)
    fresh = fetch_root_token(s)
    if not fresh:
        return acct.token, False
    changed = fresh != acct.token
    if changed:
        acct.token = fresh
        acct.updated_at = _now()
    return fresh, changed


def _days_left(s: requests.Session) -> float | None:
    """从会话 jar 里读 slave 会话的剩余天数(取最早过期的关键 cookie)。"""
    exps = [c.expires for c in s.cookies
            if c.name in ("data_ticket", "slave_sid") and c.expires]
    if not exps:
        return None
    return (min(exps) - _now()) / 86400.0


def keepalive(acct: MPAccount, s: requests.Session | None = None,
              token: str = "") -> tuple[bool, str, bool]:
    """滚动保活: 刷 token + 访问后台 + 收服务端新 cookie, 并顺带探测写权限。

    返回 (是否有效, 说明, cookie/token 是否有更新)。

    ★ 2026-10-27 实盘修正：keepalive **不是续期**。
      - 服务端每次响应都会把客户端 cookie 的 `Expires` 重签到 now+4d，
        但**服务端会话**并没有跟着延长；
      - 实测号 4/5 在 `last_login_time + 4 天` 失效，期间 keepalive 每 4h 都成功；
      - 因此本函数只用于“探测还能不能用 + 收下服务端可能轮换的 cookie”，
        真正的续期见 `mp_renew.renew()`（permit=1 时 switch）和
        `mp_renew.qr_renew()`（permit=0 时扫码）。
      - `last_login_time` 只有 switch/真登录才会变，用它算真实剩余天数。
    """
    if not acct.cookies:
        return False, "没有 cookie, 需先扫码或导入", False
    s = s or session_from(acct)
    # 传了 token 就复用（mp_renew 已经刷过根目录页），避免每个号重复拉 200KB。
    if token:
        tok_changed = False
    else:
        token, tok_changed = refresh_token(acct, s)
    if not token:
        return False, "根目录页拿不到 token, 登录态可能已失效, 需重新扫码/导入", False
    try:
        r = s.get(MP + "/cgi-bin/home",
                  params={"t": "home/index", "lang": "zh_CN", "token": token},
                  timeout=20)
    except Exception as e:
        return False, f"网络错误: {type(e).__name__}: {e}", False
    body = r.text[:4000]
    if _looks_logged_out(body):
        return False, "登录态已失效, 需重新扫码/导入", False

    # ★ 读列表有效 ≠ 写会话有效。保活时顺手打开一次编辑器,
    #   既检查写权限, 也把编辑器下发的 Set-Cookie 一并收下(以前只看 home 页,
    #   写会话过期了 probe 仍报"有效", 到建草稿才炸)。
    write_ok = False
    try:
        re_ = s.get(MP + EDITOR_URL + f"&token={token}", timeout=25)
        write_ok = _looks_editor(re_.text)
    except Exception:  # noqa: BLE001 - 写探测失败不否定读续期
        write_ok = False

    new = _cookies_to_dict(s)
    ck_changed = bool(new) and new != acct.cookies
    if ck_changed:
        acct.cookies = new
    days = _days_left(s)
    changed = ck_changed or tok_changed
    if changed:
        acct.updated_at = _now()
    parts = ["有效", "写可用" if write_ok else "写不可用"]
    if tok_changed:
        parts.append("token 已轮换(已刷)")
    if ck_changed:
        parts.append("服务端下发了新 cookie(已收下)")
    if days is not None:
        parts.append(f"会话剩余 {days:.1f} 天")
    return True, ", ".join(parts), changed
