# -*- coding: utf-8 -*-
"""★ 浏览器发布底座 —— 给"协议发不出去"的平台用的真浏览器通道。

## 为什么需要它

贴吧/知乎的发布接口有**浏览器侧的反 spam 参数**(贴吧的 `_BSK` 由页面 JS
采集 34 项行为特征后生成;知乎编辑器要真实 DOM 事件)。这类参数**不是签名
算法**——纯 Python 复算就算字节不差,照样被判机器人(已有人实测 100% 被拦)。
所以发布只能**让真浏览器去发**:参数由页面自己生成,我们只负责"像人一样操作"。

## 与协议路线的分工

| | 协议路(http.py) | 浏览器路(本模块) |
|---|---|---|
| 采集/养号 | ✅ 全部走协议(快、静默) | ❌ 不用 |
| 发布 | 微博 ✅ 纯协议 | 贴吧 / 知乎 ✅ 走浏览器 |
| 指纹 | curl_cffi 伪装 | 真 Chrome(最强) |

★ 同一个号**两种通道必须同源**:UA 从存档取、代理从存档取、cookie 从凭据取。
浏览器路自己硬编码 UA 就等于在登录现场之外另造一个人 —— 必死。

## 用法

```python
with open_session(account, platform="tieba") as s:
    s.goto("https://tieba.baidu.com/f?kw=考研")
    s.human_type(".tb-editor-editarea", "正文")
```

⚠️ 需要 `pip install playwright && python -m playwright install chromium`。
未安装时 `open_session` 抛 `BrowserUnavailable`,调用方要转成"需人工"而不是 500。
"""
from __future__ import annotations

import hashlib
import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from vendor._compat import get_logger

logger = get_logger(__name__)

#: ★ 只读模式(养号浏览)屏蔽的资源类型(2026-10-20,为高延迟线路)。
#:   browse 的目的只有两个:①在平台侧留下**真实的页面访问** ②停留/滚动像人。
#:   图片/字体/视频/CSS 对这两件事毫无贡献,却要开几十条连接 —— 而这条线路上
#:   **每条连接都要赌一次 CONNECT**(成功率 40%、6~14s)。屏蔽后一页通常只剩
#:   1~3 条(document + 少量 xhr/beacon),这才是能跑通的关键。
#:   ⚠️ 不屏蔽 "other":知乎的阅读埋点(beacon/ping)在这个类型里,
#:   屏蔽它等于把"我真的看了"这个信号也掐掉。
_LITE_BLOCK = ("image", "media", "font", "stylesheet")


class BrowserUnavailable(RuntimeError):
    """Playwright 没装 / 浏览器二进制缺失。**不是账号的错**,别记到账号头上。"""


class WallBlocked(RuntimeError):
    """浏览被平台**跳转到验证墙**（`/account/unhuman`）。

    ★ 为什么要单独一个异常（2026-11-24）：`goto` 只回 HTTP 层结果 ——
      "被 302 到验证墙"同样是 200/True，于是 `read_page` 判成功、`_browse`
      返回 True、`warm_level` 加分。11-23 实测账号被 unhuman 挡住时，日志
      连着记"知乎浏览 成功"，**平台侧一次真实活跃都没有** —— 与 10-18 那次
      "空转冒充成功"是同一个病，只是换了个成因。
    ★ 但它**不是账号的病**：验证墙是出口/频次级的东西（换个会话就可能是好的），
      记到 `report(False)` 上会判成 unknown → 直接挡掉发布。所以调用方要把它
      当"环境级"处理：不喂错误串给状态机，只记日志。
    """


#: 各平台登录 cookie 的归属域。★ 微博必须是 **.weibo.cn**(m 站),
#: 不是 .weibo.com —— 协议发布用的 XSRF-TOKEN 只在 m 域下发。
COOKIE_DOMAIN = {"tieba": ".baidu.com", "zhihu": ".zhihu.com",
                 "weibo": ".weibo.cn"}

#: 贴吧的登录凭据存的是 **BDUSS 的值**(aiotieba 吃值不吃串),
#: 注入浏览器时要还原成一条 cookie。
VALUE_KEY = {"tieba": "BDUSS"}


# ============================ 纯逻辑(可测) ============================

def parse_cookie_str(value: str) -> dict[str, str]:
    """`"a=1; b=2"` → `{"a": "1", "b": "2"}`。同名后者覆盖前者。"""
    out: dict[str, str] = {}
    for part in (value or "").split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        if k:
            out[k] = v.strip()
    return out


def cookies_for(platform: str, value: str,
                domain: str | None = None) -> list[dict]:
    """★ 把库里存的凭据还原成浏览器 cookie 列表。

    - 整串 cookie(知乎/微博)→ 逐条解析;
    - 贴吧存的是 BDUSS **值** → 包成一条 `BDUSS` cookie(传整串给
      aiotieba 会静默失效,反过来把值当 cookie 串也会解析不出东西);
    - 解析不出东西 → 返回空列表(**不抛、不造假**),调用方据此报"凭据不可用"。
    """
    s = (value or "").strip()
    if not s:
        return []
    if ";" in s:
        pairs = parse_cookie_str(s)
    elif "=" in s:
        k, v = s.split("=", 1)
        pairs = {k.strip(): v.strip()} if k.strip() else {}
    else:
        key = VALUE_KEY.get(platform)
        pairs = {key: s} if key else {}
    dom = domain or COOKIE_DOMAIN.get(platform, "")
    return [{"name": k, "value": v, "domain": dom, "path": "/"}
            for k, v in pairs.items() if k and dom]


# ============================ 通用操作助手 ============================
# ★ 这两个助手**只此一份**:贴吧与知乎的发布都靠它们找元素。复制成两份的
#   下场是改一处漏一处(纪律⑫:内联副本会饿死专用方法)。


def playwright_proxy(url: str) -> dict:
    """`http://user:pass@host:port` → Playwright 的 proxy 字典。

    ★ 这个函数存在的原因(2026-10-19 真号 + 真代理实测):
    curl_cffi / requests **吃** "认证写在 URL 里" 的形式,Playwright 的
    `browser.launch(proxy=...)` **不吃** —— 它只认 `server` / `username` /
    `password` 三个独立字段。把带认证的整串塞进 `server`,chromium 会去连
    一个主机名里含 `user:pass@` 的地址,**连不上或连上不带认证**。

    症状极具误导性:**同一个代理,协议请求 200(`whoami` 正常),
    浏览器里所有页面全打不开** —— #1 绑代理后 6 个 browse 全失败,
    而 `#2` 走本机全成功,看起来像"代理坏了"。实际是表达方式不对。

    ★ 密码里的特殊字符要 unquote(`@`/`:` 会被 urlsplit 切错),
    所以 username/password 都过一遍反解。
    """
    # ★ `unquote` 仍是函数内 import(只有这儿用);`urlsplit` 2026-10-24 夜审
    #   第 2 轮删掉了局部副本 —— 顶层已导入,函数内再 import 一份同名的,
    #   就是 smoke main() 炸过两次的 UnboundLocalError 构型(同名一旦在函数
    #   里被绑定,整个函数都用局部那份,前面裸用直接炸)。冒烟有静态护栏锁。
    from urllib.parse import unquote

    u = (url or "").strip()
    if not u:
        return {}
    p = urlsplit(u)
    scheme = p.scheme or "http"
    host = p.hostname or ""
    port = f":{p.port}" if p.port else ""
    out: dict = {"server": f"{scheme}://{host}{port}"}
    if p.username:
        out["username"] = unquote(p.username)
    if p.password:
        out["password"] = unquote(p.password)
    return out


def first_hit(s, selectors: tuple[str, ...], timeout: int = 6000) -> str:
    """返回第一个在页面上存在的候选选择器;全不命中返回空串(**不抛**)。

    ★ 返回空串时**别拿它去 wait** —— 空选择器只会白等一个超时(10s 起步),
      调用方拿到空串就该立刻失败并截图。
    """
    for sel in selectors:
        try:
            if s.wait_for(sel, timeout=timeout):
                return sel
        except Exception:  # noqa: BLE001 - 候选逐个试
            continue
    return ""


def await_url(s, pattern: str, timeout: int = 25) -> tuple[str, str]:
    """等页面 URL 命中 `pattern`(第一个捕获组即目标 id)。

    返回 `(url, 捕获组)`;等不到返回 `("", "")`。
    ★ "没等到"≠"失败了",但调用方**绝不能当成成功** —— 假成功会让人继续
      烧这个号的额度。
    """
    import re as _re
    import time as _t

    rx = _re.compile(pattern)
    end = _t.time() + timeout
    while _t.time() < end:
        try:
            url = s.page.url or ""
        except Exception:  # noqa: BLE001
            return "", ""
        m = rx.search(url)
        if m:
            return url, (m.group(1) if m.groups() else "")
        s.human_pause(0.5, 1.0)
    return "", ""


# ============================ 会话 ============================

def _load_pw() -> tuple[object, str]:
    """★ 浏览器驱动解析:优先 **Patchright**,没装回退 Playwright。

    为什么(2026-11-05 风控复盘收尾):CDP 的 `Runtime.enable` 是
    2025-2026 反自动化检测的**第一向量** —— Playwright 每次执行 JS
    都会发它,页面侧脚本探得到,JS 层补丁无解。Patchright 是 Playwright
    的 drop-in 补丁版(Apache-2.0,4.4k★,实测过 Cloudflare/DataDome/
    Akamai/Kasada),在源码级改用隔离 ExecutionContext 执行 JS,
    根本不发 Runtime.enable;顺带补了命令行旗标泄漏。
    API 与 Playwright 完全兼容,代价只有两个:Console API 被禁
    (我们不用 console 事件)、只支持 Chromium(我们只用 Chromium)。
    """
    try:
        from patchright.sync_api import sync_playwright
        return sync_playwright, "patchright"
    except ImportError:
        from playwright.sync_api import sync_playwright
        return sync_playwright, "playwright"


@dataclass
class BrowserSession:
    """一次浏览器会话。**必须**当上下文管理器用(保证关干净)。"""
    platform: str = ""
    ua: str = ""
    proxy_url: str = ""
    headless: bool = False
    #: ★ 按账号持久化的浏览器档案(storage_state)路径。给了就"进时恢复、
    #:   出时保存" —— BAIDUID/STOKEN/历史 cookie 跨会话积累,浏览器从
    #:   "每次都是无痕陌生人"变成"回头客"(2026-11-04 首帖实测:全新无痕
    #:   上下文 + 隧道出口,百度风控间歇性弹滑块/按未登录渲染)。
    state_path: str = ""
    _pw: object = field(default=None, repr=False)
    _browser: object = field(default=None, repr=False)
    _ctx: object = field(default=None, repr=False)
    _page: object = field(default=None, repr=False)
    #: 本机代理转发桥(只在"上游是 http(s) 且带认证"时创建)
    _bridge: object = field(default=None, repr=False)

    # ---------------- 生命周期 ----------------
    def __enter__(self) -> BrowserSession:
        # ★ 幂等:`open_session()` 内部已经起过一次,`with` 再进一次不能重复启动
        if self._ctx is not None:
            return self
        try:
            pw_start, backend = _load_pw()
        except ImportError as exc:
            raise BrowserUnavailable(
                "未安装 Playwright:pip install playwright && "
                "python -m playwright install chromium") from exc
        self._pw = pw_start().start()
        logger.debug("浏览器驱动:%s", backend)
        try:
            launch_kwargs: dict = {
                "headless": self.headless,
                # ★ 抹掉自动化痕迹:`--enable-automation` 会加 webdriver 标记,
                #   AutomationControlled 会暴露 navigator.webdriver=true
                "ignore_default_args": ["--enable-automation"],
                "args": ["--disable-blink-features=AutomationControlled",
                         "--lang=zh-CN"],
            }
            if self.proxy_url:
                # ★ HTTP 上游一律走**本地转发桥**(2026-10-19 实测):chromium
                #   走带认证的 HTTP 代理时,**HTTP 通、HTTPS 全超时**(CONNECT
                #   的 Proxy-Authorization 不被接受,收到 407 不重试),而 curl
                #   走同一代理 HTTPS 正常。桥把认证挪到我们这一侧,浏览器只
                #   跟本机免认证代理说话 —— 对 chromium 完全透明。
                if self.proxy_url.lower().startswith(("http://", "https://")):
                    from app.infra.proxy_bridge import ProxyBridge

                    self._bridge = ProxyBridge(self.proxy_url)
                    launch_kwargs["proxy"] = {"server": self._bridge.start()}
                else:
                    # socks5:Playwright 直接拒绝带认证的 socks5
                    # (`Browser does not support socks5 proxy authentication`),
                    # 仍按拆分字段交给它 —— 免认证的 socks5 能用。
                    launch_kwargs["proxy"] = playwright_proxy(self.proxy_url)
            self._browser = self._pw.chromium.launch(**launch_kwargs)
        except Exception as exc:  # noqa: BLE001
            self._pw.stop()
            self._pw = None
            if "Executable doesn't exist" in str(exc) or "playwright" in str(exc):
                raise BrowserUnavailable(
                    "Chromium 未下载:python -m playwright install chromium") from exc
            raise
        # ★ 持久化档案:上次会话存过就带上(storage_state 恢复 cookie/
        #   localStorage)。文件坏了/没有就当全新档案,不抛。
        ctx_kwargs: dict = {
            # ★ UA 来自**登录现场存档**,不是这里挑的 —— 换个 UA 就是换个人
            "user_agent": self.ua or None,
            "locale": "zh-CN", "timezone_id": "Asia/Shanghai",
            # ★ viewport **按账号稳定随机**(2026-11-05 风控复盘):全矩阵
            #   同一分辨率 = 指纹聚类特征(anti-detection 指南:尺寸参与
            #   指纹)。但不能每次会话乱变 —— 同一 cookie 的"真人"屏幕
            #   尺寸是稳定的,跨会话漂移本身是信号。折中:按 state_path
            #   哈希派生,同号永远同一尺寸,异号彼此不同。
            "viewport": self._viewport(),
        }
        if self.state_path and Path(self.state_path).is_file():
            try:
                ctx_kwargs["storage_state"] = self.state_path
            except Exception:  # noqa: BLE001
                pass
        self._ctx = self._browser.new_context(**ctx_kwargs)
        try:
            self._ctx.add_init_script(
                "Object.defineProperty(navigator,'webdriver',{get:()=>undefined})")
        except Exception:  # noqa: BLE001 - 老版本没有这个 API,不影响主体
            pass
        self._page = self._ctx.new_page()
        return self

    def _viewport(self) -> dict:
        """按账号档案派生稳定 viewport(见 ctx_kwargs 注释)。"""
        seed = self.state_path or self.platform or "default"
        hsh = int(hashlib.sha1(seed.encode()).hexdigest(), 16)
        return {"width": 1280 + hsh % 161,     # 1280~1440
                "height": 800 + (hsh // 161) % 161}   # 800~960

    def __exit__(self, *exc) -> None:
        # ★ 出门前把档案存下来(在关 context 之前 —— 关了就取不到了)。
        #   失败不影响收尾:档案是加速积累,不是凭据本身(BDUSS 在库里)。
        ctx = self._ctx
        if ctx is not None and self.state_path:
            try:
                Path(self.state_path).parent.mkdir(parents=True, exist_ok=True)
                ctx.storage_state(path=self.state_path)
            except Exception as exc:  # noqa: BLE001
                logger.debug("浏览器档案保存失败(%s): %s", self.state_path, exc)
        for attr in ("_page", "_ctx", "_browser"):
            obj = getattr(self, attr, None)
            if obj is None:
                continue
            try:
                obj.close()
            except Exception:  # noqa: BLE001 - 关不掉别把业务带崩
                pass
            setattr(self, attr, None)
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:  # noqa: BLE001
                pass
            self._pw = None
        # ★ 代理桥必须跟会话同生共死:留着它 = 留一个监听端口 + 一条上游连接
        bridge = getattr(self, "_bridge", None)
        if bridge is not None:
            try:
                bridge.stop()
            except Exception:  # noqa: BLE001
                pass
            self._bridge = None

    # ---------------- 操作 ----------------
    @property
    def page(self):
        return self._page

    def add_cookies(self, cookies: list[dict]) -> int:
        if not cookies:
            return 0
        self._ctx.add_cookies(cookies)
        return len(cookies)

    def goto(self, url: str, timeout: int = 45_000) -> bool:
        try:
            self._page.goto(url, timeout=timeout,
                            wait_until="domcontentloaded")
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("浏览器打开 %s 失败: %s", url, exc)
            return False

    def wait_for(self, selector: str, timeout: int = 15_000) -> bool:
        try:
            self._page.wait_for_selector(selector, timeout=timeout)
            return True
        except Exception:  # noqa: BLE001
            return False

    def human_pause(self, lo: float = 0.4, hi: float = 1.8) -> None:
        """★ 固定 sleep 是机器特征,一律随机区间。"""
        self._page.wait_for_timeout(int(random.uniform(lo, hi) * 1000))

    def human_type(self, selector: str, text: str,
                   per_char: tuple[int, int] = (40, 160)) -> bool:
        """分块输入(块内随机间隔+块间随机停顿)。

        ★ 为什么不是一次 `page.type(text, delay=d)`(2026-11-05 风控复盘):
          `delay` 是**调用时取一次**的固定值 —— 全篇每字符间隔完全一致,
          "比原子钟还准"是行为分析的教科书级机器特征(GitHub anti-detection
          指南/多份实战同结论:均匀节奏 = 自曝)。
        ★ 为什么也不是逐字随机(华为开发者博客那派):知乎实战(掘金
          「无人值守AI内容矩阵」系列实测)证明知乎对**密集键盘事件流**
          本身敏感,长文逐字敲 700+ 次更容易触发输入行为检测。
          折中:**分块**打字 —— 每块 6~20 字、块内 delay 每块重新随机、
          块间停顿 0.1~0.9s,偶发 1~2s"想词"停顿 —— 节奏有分布,事件
          密度也不至于像机关枪。真人在编辑器里也是打打停停。
        ★ 光标纪律:只 click 一次定位,后续全部走 `keyboard.type` ——
          每块都重新 click 会让光标跳回点击点,长文会**互相覆盖**。
        """
        if not self.wait_for(selector, timeout=10_000):
            return False
        try:
            self._page.click(selector)
            self.human_pause(0.2, 0.6)
            lo, hi = per_char
            # ★ timeout 预算(2026-11-04 教训):wait_for 已完成可操作性等待,
            #   这里只管打字本身;预算给足,块间停顿另计。
            budget = time.monotonic() + 600.0
            pos = 0
            n = len(text)
            while pos < n and time.monotonic() < budget:
                chunk = text[pos:pos + random.randint(6, 20)]
                pos += len(chunk)
                self._page.keyboard.type(
                    chunk, delay=random.randint(max(20, lo - 20), hi))
                # ★ 句读停顿(2026-11-06,behavior.py 同款逻辑):块尾若是
                #   标点,真人多半要"断个句"再继续 —— 额外 0.2~0.6s
                if chunk and chunk[-1] in "。！？；，,.!?;:……——":
                    self.human_pause(0.2, 0.6)
                # 块间停顿:短停为主,8% 概率长停(想词/回看)
                if pos < n:
                    if random.random() < 0.08:
                        self.human_pause(1.0, 2.2)
                    else:
                        self.human_pause(0.1, 0.9)
            return pos >= n
        except Exception as exc:  # noqa: BLE001
            logger.warning("输入 %s 失败: %s", selector, exc)
            return False

    def screenshot(self, tag: str = "") -> str:
        """★ 失败时留证。浏览器路径上"找不到元素"是常态(前端一改版就漂),
        没有截图就只能靠猜。返回路径(失败返回空串,**不抛**)。"""
        from datetime import datetime
        from pathlib import Path

        try:
            d = Path(__file__).resolve().parent.parent.parent / "data" / "screens"
            d.mkdir(parents=True, exist_ok=True)
            name = f"{self.platform or 'web'}-{tag or 'shot'}-" \
                   f"{datetime.now():%m%d-%H%M%S}.png"
            p = d / name
            self._page.screenshot(path=str(p), full_page=True)
            return str(p)
        except Exception as exc:  # noqa: BLE001 - 留证失败不该带崩发布
            logger.debug("截图失败: %s", exc)
            return ""

    def move_mouse(self, steps: int = 6) -> None:
        """平滑多段随机移动鼠标(2026-11-05 风控复盘升级)。

        ★ 以前是 `mouse.move(x, y)` 直达 —— Playwright 不传 `steps` 时
          **瞬移**,轨迹上是"从 A 跳到 B"的直线瞬移,行为分析一眼识破
          (外部经验:真人轨迹有中间点、加减速和过冲)。
        ★ 现在走 2~4 个中间点,每段 `steps=12~28` 插值平滑移动 —— 点到
          点的线性插值串起来近似手写轨迹。坐标用**真实 viewport** 尺寸,
          不再写死 1366×900。
        """
        try:
            vp = self._page.viewport_size or {"width": 1366, "height": 900}
            w, h = vp["width"], vp["height"]
            pts = [(random.randint(int(w * 0.1), int(w * 0.9)),
                    random.randint(int(h * 0.1), int(h * 0.9)))
                   for _ in range(random.randint(2, 4))]
            for x, y in pts:
                self._page.mouse.move(x, y,
                                      steps=random.randint(12, 28))
                self._page.wait_for_timeout(random.randint(80, 400))
        except Exception:  # noqa: BLE001
            pass

    def human_paste(self, text: str) -> bool:
        """粘贴通道写入(知乎特化,2026-11-05 风控复盘)。

        ★ 掘金「无人值守AI内容矩阵」实战结论:知乎对长文**逐字键入**
          的密集键盘事件流最敏感(fill/type 都撞过墙),`insert_text`
          走粘贴通道、事件序列接近真人复制粘贴 —— 真人发长文本来
          就是"从别处拷来贴上",行为上更自洽。
        ★ 光标已在目标框内时调用(human_type 先点一次定位)。
        """
        try:
            self._page.keyboard.insert_text(text)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("粘贴写入失败: %s", exc)
            return False

    def read_page(self, url: str, scrolls: int = 2,
                  dwell: tuple[float, float] = (1.5, 4.0),
                  timeout_ms: int = 90_000, lite: bool = True,
                  retry: bool = True) -> bool:
        """★ **真人式浏览**一个页面:打开 → 滚几屏 → 停一会儿。

        为什么需要它(2026-10-18 真号养号才发现):知乎的 `browse` 养号动作
        以前是**空转** —— 只打一行日志就 `return True`,**一个请求都不发**。
        而动作池里 browse 占 4 份、所有概率门抽不中还都退化成 browse,
        结果一轮 6 个动作里 5 个是空转,`warm_level` 却照涨 ——
        **账号发育度在涨,平台侧却看不到任何活跃行为**,涨到 40 分解锁发帖时
        等于"零活跃度的新号直接发帖"(高危)。

        ★ 为什么不用协议 GET 代替:知乎 `api/v4/articles/{id}`(专栏正文)
        实测 **403**,只有 `answers/{id}` 能取(采集到的 14 条里 12 条是专栏)。
        浏览器打开是唯一对两类内容都成立、且**更像真人**的方式。

        ★ 2026-10-20 为**高延迟代理**加的三个参数(慢线路上否则必挂):
          `lite=True`   屏蔽图片/字体/媒体/CSS,把每页连接数从几十条压到 1~3;
          `timeout_ms`  默认放到 90s(以前 45s:CONNECT 一轮就要 6~14s);
          `lite` 只在**本会话第一次**装路由(重复装会叠 handler)。

        返回"页面打得开且滚得动";**打不开就 False** —— 让调用方如实记失败,
        不许再空转冒充成功。
        """
        if lite:
            self._install_lite_routing()
        # ★ 预拨隧道:拨号(6~14s)藏在"浏览器已启动、页面还没导航"的这段时间里。
        #   池子里先躺好一条,浏览器第一条 CONNECT 就是秒回。
        bridge = getattr(self, "_bridge", None)
        host = urlsplit(url).hostname or ""
        if bridge is not None and host:
            try:
                # 3 条并行:假隧道占一半,池里躺 3 条才有较大概率拿到一条活的
                bridge.prewarm([host], n=3)
            except Exception as exc:  # noqa: BLE001 - 预拨失败不影响主路
                logger.debug("隧道预拨失败(不影响浏览):%s", exc)
        ok = self.goto(url, timeout=timeout_ms)
        if not ok and bridge is not None and retry:
            # ★ 慢线路上**一次拨号失败不代表页面打不开** —— 换一条隧道重来一次
            #   (以前一次失败就记 False,zh1 因此 5 次里挂 4 次)
            # ⚠️ 但"同一个出口刚刚已经赌输过 App 路线"时只赌一次:那是同一条
            #   线路的同一个问题,再来一次就是再烧 25s(`retry=False`)。
            logger.info("重试打开(首次超时,换隧道再来一次):%s", url[:70])
            ok = self.goto(url, timeout=timeout_ms)
        if not ok:
            return False
        # ★ 跳转验证墙 = **没看到内容**（2026-11-24）：`goto` 只判 HTTP 层，
        #   "被 302 到 /account/unhuman" 同样是 True。不判这一条，养号就会在
        #   账号被挡住时一路记"浏览成功" —— warm_level 虚高，而平台侧一次真实
        #   活跃都没有（11-23 实测：读接口全 403 的同时，日志连着记浏览成功）。
        #   抛 `WallBlocked` 而不是返回 False：调用方必须把它当**环境级**处理
        #   （不进账号状态机）。裸 False 会被拼成"养号全部动作失败"→ 判
        #   unknown → Gate 只认 healthy → 直接挡掉发布，等于自己把号停摆。
        try:
            final = str(getattr(self._page, "url", "") or "")
        except Exception:  # noqa: BLE001 - 取不到 URL 就当没跳，别误伤正常浏览
            final = ""
        if "/account/unhuman" in final:
            logger.warning("浏览被跳转到验证墙(不记成功): %s", url[:70])
            raise WallBlocked(f"跳转验证墙:{final[:120]}")
        try:
            for i in range(max(0, int(scrolls))):
                self._page.mouse.wheel(0, random.randint(400, 1200))
                self.human_pause(0.6, 1.8)
                if i % 2 == 0:
                    self.move_mouse(3)
            self.human_pause(*dwell)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("浏览 %s 失败: %s", url[:60], exc)
            return False

    def _install_lite_routing(self) -> None:
        """养号浏览装"省流"路由:只让 document/xhr/script 过。

        幂等(每会话只装一次):`page.route` 叠两次会让同一个请求被两个 handler
        处理,行为不确定。
        """
        if getattr(self, "_lite_on", False) or self._page is None:
            return

        def _route(route) -> None:
            try:
                rt = route.request.resource_type
            except Exception:  # noqa: BLE001 - 拿不到类型就放行,别误伤
                return route.continue_()
            if rt in _LITE_BLOCK:
                try:
                    return route.abort()
                except Exception:  # noqa: BLE001
                    return None
            return route.continue_()

        try:
            self._page.route("**/*", _route)
            self._lite_on = True
        except Exception as exc:  # noqa: BLE001 - 老版本/已被关的页面
            logger.debug("省流路由装不上(按原样加载):%s", exc)


def browser_state_path(platform: str, account=None) -> str:
    """★ 按账号的浏览器档案路径;匿名会话(无账号)返回空串(不持久化)。

    存在 `data/browser_state/{platform}-{account_id}.json`。账号为 None
    (游客会话)不持久化 —— 临时指纹用完即弃,不给风控积累"同一匿名指纹
    到处跑"的素材。
    """
    if account is None or not platform:
        return ""
    aid = getattr(account, "id", None)
    if aid is None:
        return ""
    d = Path(__file__).resolve().parent.parent.parent / "data" / "browser_state"
    return str(d / f"{platform}-{int(aid)}.json")


def open_session(account=None, platform: str = "", mobile: bool = False,
                 headless: bool | None = None, proxy_url: str = "",
                 direct: bool = False):
    """★ 打开一个**与存档同源**的浏览器会话。

    `account` 给了就全部从存档取(UA / 代理 / cookie 一并注入);
    不给则是匿名会话(只能看公开页)。

    `direct=True` 忽略账号绑定的出口、走本机网络 —— **只给诊断/对照实验用**。
    发布链路绝不能带它:一号一 IP 是硬约束,浏览器与协议从两个出口出去
    对平台就是"同一账号两地上线"。
    """
    from app.infra.egress import request_context
    from app.infra.identity import load_identity

    plat = platform or (getattr(account, "platform", "") or "")
    ua, purl = "", ("" if direct else proxy_url)
    cookies: list[dict] = []

    if account is not None:
        ctx = request_context(account, mobile=mobile)
        ua = ctx.ua
        purl = purl or ("" if direct else ctx.proxy_url)
        from app.db.database import get_session_factory

        with get_session_factory()() as db:
            ident = load_identity(db, int(account.id), mobile=mobile)
            raw = (ident.ua_mobile if mobile else ident.ua) or ""
            ua = raw or ua
        from app.infra.credentials import credential_of

        kind = {"tieba": "bduss", "zhihu": "cookie", "weibo": "sub"}.get(plat, "cookie")
        cookies = cookies_for(plat, credential_of(account, kind))

    if headless is None:
        from config.settings import get_settings

        headless = bool(get_settings().browser_headless)

    s = BrowserSession(platform=plat, ua=ua, proxy_url=purl, headless=headless,
                       state_path=browser_state_path(plat, account))
    s.__enter__()
    if cookies:
        try:
            s.add_cookies(cookies)
        except Exception as exc:  # noqa: BLE001
            logger.warning("注入 cookie 失败(可能已退登): %s", exc)
    return s
