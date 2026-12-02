# -*- coding: utf-8 -*-
r"""知乎 unhuman / imfrozen（读侧 403 降权）**接口级申诉**通道。

## 为什么需要它

2026-11-18 实测：#5 小满上岸笔记 在 `www.zhihu.com` 的 v4 **内容读**接口全 403
（`/me` 200、写全 200），也就是"没封号，只是被降权"。当时结论是**只能人工打开
浏览器过验证**，于是这个状态一直挂着 —— 而 `survival` 每 20 分钟探一次、
每次都替它续期。

GitHub `baifengbai/ZhihuCrawler` 的 README 给了接口级做法，2026-11-18 复核
仍然存在（三个字段都对得上）：`GET` 取图、`POST` 交答案。

    GET  /api/v4/anticrawl/captcha_appeal
      → {"block_level": 1, "redirect_url": "/account/unhuman?type=imfrozen&...",
         "img_base64": "data:image/png;base64,..."}
    POST /api/v4/anticrawl/captcha_appeal   {"captcha": "<图上 4~6 位>"}

## 三个坑（都是实测撞出来的，不是猜的）

1. **POST 不签名 → `code 287「小程序暂不支持解封」`**。
   这个报错极误导：它不是说"你的账号只能在小程序里解"，而是服务端按调用方
   能力把请求归到了小程序通道。补 `x-zse-93: 101_3_3.0` 后变成
   `10001 请求参数异常`（= 要签名），再补 `x-zse-96` 才进入真正的申诉通道。
2. **GET 会种 `anc_cap_id` cookie**，图与这次挑战绑定。取图和提交必须在
   **同一个会话**里，否则答案对不上（换进程要复用同一份 cookie 串——本工具
   把 referer/cookie 落盘，就是为了分成两条命令时不丢上下文）。
3. **`img_base64` 中间带换行**，直接 b64decode 会炸，先 `re.sub(r"\s", "", ...)`。

## ⚠️ 它治不了 `imfrozen`（2026-11-18 在 #5 上实测）

`GET` 的 `redirect_url` 里带着**真实**封锁类型。若它是 `type=imfrozen`
（「帐号被系统检测到存在异常流量，已暂时被限制使用」），那这条路走不通：

```
POST（已带 x-zse-93 + 有效 x-zse-96）→ 200
{"error": {"code": 287,
           "message": "小程序暂不支持解封，请到客户端/web端解封，
                       您可以通过手机摇一摇或登录后私信知乎小管家反馈。"}}
```

`captcha_appeal` 对应的是**爬虫 unhuman 挑战**（`type=Q8J2L3` 那类），
`imfrozen` 是账号级「异常流量」限制，官方通道只有两条：**绑定手机发短信** /
**App 摇一摇或私信知乎小管家**。两者都不能自动化，只能人工 —— 所以工具会打印
真实 `block_level` 与 `type`，让人一眼看出"该不该继续试"。

## 怎么用（三步）

```bash
python tools/zhihu_unhuman.py --get            # 取图 → data/captcha/zhihu_5_<ts>.png
python tools/zhihu_unhuman.py --answer abcd    # 提交（自动签名）
python tools/zhihu_unhuman.py --probe          # 只看读侧通没通（不发申诉）
```

`--answer` 成功后会自动跑一次读侧探针。**判据是内容读 200，不是申诉接口 200**：
申诉接口出错也回 200（body 里 `error.code`），`/me` 更是永远 200（降权压的只是
内容读）—— 拿这两个当判据就是假绿。
"""
from __future__ import annotations

import argparse
import base64
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

APPEAL_PATH = "/api/v4/anticrawl/captcha_appeal"
APPEAL = "https://www.zhihu.com" + APPEAL_PATH
UNHUMAN = "https://www.zhihu.com/account/unhuman?type=unhuman&need_login=false"
OUT_DIR = ROOT / "data" / "captcha"


def _state_path(account_id: int) -> Path:
    return OUT_DIR / f"zhihu_{account_id}_state.json"


def _load_account(account_id: int):
    from app.db.database import get_session_factory
    from app.db.models import Account

    with get_session_factory()() as db:
        acc = db.get(Account, account_id)
        if acc is None:
            raise SystemExit(f"账号 #{account_id} 不存在")
        return acc


def _session(account):
    """按该号的**存档指纹 + 出口**建会话（curl_cffi），cookie 灌进 jar。

    ★ 不能裸 `requests`：知乎的 WAF 会看 TLS 指纹，裸 requests 的 JA3 与存档里
      的 Chrome 不一致 —— 这种"申诉请求"本身就会先被 403 挡掉。
    ★ `session_for` 的 key 含 cookie 指纹，同号两次调用复用同一个 jar，
      `anc_cap_id` 才不会丢。
    """
    from app.adapters.zhihu import ZhihuAdapter
    from app.infra.credentials import credential_of
    from app.infra.http import session_for

    cookie = credential_of(account, "cookie")
    if not cookie:
        raise SystemExit(f"账号 #{account.id} 没有 cookie 凭据，先重新登录")
    ctx = ZhihuAdapter.ctx(account, xhr=True)
    return session_for(ctx, cookie), cookie


def b64_to_bytes(raw: str) -> bytes:
    """验证码 data-uri → 图片字节。两条清洗都是踩出来的（有单测钉住）。"""
    if not raw:
        raise ValueError("空的 img_base64")
    # ★ base64 中间带换行，直接解码会抛 binascii.Error
    raw = re.sub(r"\s", "", raw)
    # ★ 带 `data:image/png;base64,` 前缀，`b64decode` 遇到 `:` 会报错
    raw = re.sub(r"^data:image/[a-zA-Z+]+;base64,", "", raw)
    return base64.b64decode(raw)


def referer_of(redirect: str) -> str:
    """把响应里的 `redirect_url` 变成**合法可发的 referer**。

    `redirect_url` 整段是 encodeURIComponent 过的（`%3F`=`?`、`%26`=`&`），
    还原后里面还有中文和换行 —— 直接塞 header 是非法的（curl 抛
    "Invalid header value"），必须按浏览器方式重新编码。
    """
    from urllib.parse import quote, unquote

    if not redirect.startswith("/"):
        return UNHUMAN
    decoded = re.sub(r"\s+", " ", unquote(redirect)).strip()
    if "unhuman" not in decoded:
        return UNHUMAN
    return "https://www.zhihu.com" + quote(decoded, safe="/:?=&")


def _decode_captcha(data: dict, account_id: int) -> Path:
    path_blob = b64_to_bytes(str(data.get("img_base64") or ""))
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / f"zhihu_{account_id}_{int(time.time())}.png"
    path.write_bytes(path_blob)
    return path


def fetch_captcha(account) -> Path:
    s, _ = _session(account)
    r = s.get(APPEAL, timeout=20)
    print(f"GET  {APPEAL_PATH}  →  HTTP {r.status_code}")
    try:
        data = r.json()
    except Exception:  # noqa: BLE001
        print("返回不是 JSON，前 300 字：", (r.text or "")[:300])
        raise SystemExit(2)

    block_level = data.get("block_level")
    redirect = str(data.get("redirect_url") or "")
    referer = referer_of(redirect)

    path = _decode_captcha(data, account.id)
    # ★ GET 会种 `anc_cap_id`，图与这次挑战绑定。工具的 `--get` 与 `--answer`
    #   是两条命令（两个进程、两个 jar），不把这两个 cookie 存下来就会
    #   "答案对但挑战对不上"，表现为 `10001 参数异常`，非常难查。
    jar = s.cookies.get_dict()
    state = {"image": str(path), "referer": referer, "block_level": block_level,
             "redirect_url": redirect, "ts": int(time.time()),
             "cookies": {k: jar[k] for k in ("anc_cap_id",) if jar.get(k)}}
    _state_path(account.id).write_text(json.dumps(state, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
    print(f"block_level={block_level}  type={block_type_of(redirect)}")
    # ★ 2026-11-25：把类型记进账号事件。理由 —— 限制类型决定处置方式，
    #   而类型只有这个接口肯说。巡检不该为了这句话每次多打一个请求，所以
    #   由这里写一次，`AccountHub.mark_unhuman` 之后继承它，告警文案才能
    #   区分"imfrozen 只能人工"和"普通 unhuman 可自己过验证"。
    try:
        _kind = block_type_of(redirect)
        if _kind:
            from app.db.database import get_session_factory
            from app.services.account_hub import AccountHub

            with get_session_factory()() as _db:
                AccountHub(_db).note_read_block_kind(account, _kind)
            print(f"已记录读侧限制类型：{_kind}")
    except Exception as exc:  # noqa: BLE001 - 记账失败不影响取图
        print(f"(类型记录失败，忽略：{exc})")
    print(f"验证码已存：{path}  ({path.stat().st_size} 字节)")
    print(f"referer 已记：{referer[:90]}")
    return path


def block_type_of(redirect: str) -> str:
    """从 `redirect_url` 里取出真实封锁类型（`imfrozen` / `Q8J2L3` / …）。

    这是**决定要不要继续试**的关键字段：只有验证码类（unhuman）能靠本工具过，
    `imfrozen`（异常流量）必须人工走短信/摇一摇。
    """
    from urllib.parse import unquote

    m = re.search(r"type=([A-Za-z0-9_]+)", unquote(redirect or ""))
    return m.group(1) if m else "?"


def _state_of(account_id: int) -> dict:
    p = _state_path(account_id)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def submit(account, code: str, referer: str = "") -> bool:
    """提交验证码。**必须签名**，否则服务端按小程序通道处理（code 287）。"""
    from tools.zhihu_draft import ZSE93, _dc0, sign

    s, cookie = _session(account)
    state = _state_of(account.id)
    referer = referer or state.get("referer") or UNHUMAN
    # ★ 把 `--get` 那次挑战的 `anc_cap_id` 灌回 jar（跨进程唯一丢失的状态）
    for k, v in (state.get("cookies") or {}).items():
        try:
            s.cookies.set(k, v)
        except Exception:  # noqa: BLE001
            pass
    dc0 = _dc0(cookie)
    if not dc0:
        print("⚠ cookie 里没有 d_c0，签不出来（POST 会退化成 287）")

    body = json.dumps({"captcha": code}, separators=(",", ":"))
    xsrf = s.cookies.get_dict().get("_xsrf", "")
    headers = {
        "referer": referer,
        "origin": "https://www.zhihu.com",
        "content-type": "application/json",
        "x-requested-with": "fetch",
        "x-xsrftoken": xsrf,
        "x-zse-93": ZSE93,
    }
    if dc0:
        headers["x-zse-96"] = sign(APPEAL_PATH, dc0, body)

    r = s.post(APPEAL, data=body, headers=headers, timeout=25)
    print(f"POST {APPEAL_PATH}  captcha={code}  →  HTTP {r.status_code}")
    text = re.sub(r"\s+", " ", (r.text or ""))[:400]
    print("响应：", text)
    return r.status_code == 200 and '"error"' not in text


def probe_read(account, need: int = 2, gap: float = 20.0) -> bool:
    """探**内容读**侧 —— 这才是 unhuman 的判据。

    为什么不用 `/api/v4/me`：降权只压内容读，`/me` 一直 200（11-18 实测）。
    为什么可以用 `voters`：它虽然"赞数是公开数据"，但**带这个号的 cookie** 去
    读会命中账号维度的降权（实测 403 + `redirect: /account/unhuman`），匿名才 200。

    ★★ 2026-11-25 血的教训：**单发 200 不算恢复**，必须连续 `need` 次成功。
      当天 15:40 单发拿到 200，据此判"已恢复"并清了 6h 退避窗口；紧接着
      3 个请求全 403 —— 那次 200 是**偶发放行**（同日 12:11 也有一次同样的
      假绿，当时我也差点误判）。imfrozen 的放行是概率性的：
      清窗口 = 让巡检重新开始打 = 自己把号按回墙上。
      所以判据改成"连续成功、且一次被拒立刻停手"。
    """
    from sqlalchemy import select

    from app.db.database import get_session_factory
    from app.db.models import PublishedPost

    with get_session_factory()() as db:
        rows = db.scalars(select(PublishedPost).where(
            PublishedPost.platform == "zhihu",
            PublishedPost.account_id == account.id).order_by(
            PublishedPost.id.desc()).limit(20)).all()
        aids = [m.group(1) for row in rows
                if (m := re.search(r"/answer/(\d+)", row.url or ""))]

    if not aids:
        print("库里没有该号已发回答的 id，读侧探针跳过（不能拿 /me 冒充）")
        return False

    s, _ = _session(account)
    hit = 0
    for idx, aid in enumerate(aids[:need + 1]):
        if idx:
            time.sleep(gap)
        r = s.get(f"https://www.zhihu.com/api/v4/answers/{aid}/voters?limit=1",
                  timeout=15)
        print(f"读侧探针 answers/{aid}/voters  →  HTTP {r.status_code}"
              f"（第 {idx + 1} 发）")
        if r.status_code != 200:
            if hit:
                print(f"⚠ 前 {hit} 发成功但这发失败 —— **不算恢复**，"
                      f"偶发放行而已")
            print("❌ 内容读仍被拒 —— 申诉没通过（或该号属于 imfrozen，"
                  "需人工摇一摇/私信小管家）")
            return False
        hit += 1
        if hit >= need:
            print(f"✅ 内容读已恢复（连续 {hit} 发成功，间隔 {gap:.0f}s）")
            return True
    print(f"⚠ 只成功 {hit} 发、不够 {need} 发 —— 样本不足，按未恢复处理"
          f"（要多打几发才能确认，但那本身就在喂限制）")
    return False


def show_page(account, kind: str = "imfrozen") -> bool:
    """用真浏览器打开限制页，把**知乎自己给的**提示原文打出来。

    为什么值得单独一个入口（2026-11-25 实测发现）：限制页的文案随封锁类型
    变，而这是唯一"官方告诉你该怎么办"的地方 ——

    - `type=imfrozen` → 「发送邮件至 antispam@zhihu.com」，页面上除了这句
      只有「意见反馈」（一个 textarea + 提交，无必填无验证码）。**没有任何
      自助验证控件** ⇒ 自助解除这条路对 imfrozen 根本不存在；
    - `type=unhuman` → 出验证码/滑块，自己过一遍就完事。

    两种类型的处置完全不同，而 `captcha_appeal` 只能问到类型字符串、问不到
    "官方要求你做什么"。这条比打接口更轻（不消耗内容读配额），也不改任何状态。

    纪律：只打开 + 取文本 + 截图，**不点提交、不填表**。
    """
    from app.infra.browser import open_session

    url = f"https://www.zhihu.com/account/unhuman?type={kind}"
    print(f"打开限制页：{url}")
    with open_session(account=account, platform="zhihu") as s:
        if not s.goto(url):
            print("✗ 页面打不开（出口/代理问题，不代表账号状态）")
            return False
        s.human_pause(1.2, 2.5)
        try:
            text = s.page.inner_text("body")
        except Exception as exc:  # noqa: BLE001
            print(f"✗ 取文本失败：{exc}")
            return False
        text = "\n".join(x.strip() for x in (text or "").splitlines() if x.strip())
        print("--- 知乎给的原文 ---")
        print(text[:800] or "<空>")
        print("--- 可操作控件 ---")
        try:
            for el in s.page.query_selector_all("textarea, input, button"):
                if not el.is_visible():
                    continue
                label = (el.get_attribute("placeholder")
                         or el.inner_text() or "").strip()
                if label:
                    print(f"  <{el.evaluate('e=>e.tagName')}> {label[:40]}")
        except Exception:  # noqa: BLE001
            pass
        print("截图:", s.screenshot(f"unhuman-{kind}"))
        low = text.lower()
        if "antispam@zhihu.com" in low:
            print("\n判定：imfrozen 类 —— 无自助验证入口，官方只留「邮件 / 意见反馈」。"
                  "\n      自动化程度到此为止，要么提交反馈要么人工摇一摇。")
        elif "摇一摇" in text or "滑动" in text:
            print("\n判定：unhuman 类 —— 页面上应能自助过验证，浏览器兜底可行。")
        elif "异常流量" not in text and "限制使用" not in text:
            # ★ 2026-11-25 踩过：限制页在"放行"时会被跳到首页，我当时
            #   据此判"限制已解除"，紧接着 3 个请求全 403。页面不显示限制
            #   文案只说明**这一次没被拦**，不说明账号恢复。
            print("\n⚠ 页面没有限制文案（可能被跳到首页）—— 这不代表已解除。"
                  "\n  判恢复只能用 --probe，且必须连续 2 发成功。")
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description="知乎 unhuman 接口级申诉")
    ap.add_argument("--account", type=int, default=5, help="账号 id（默认 5）")
    ap.add_argument("--get", action="store_true", help="取一张验证码图并落盘")
    ap.add_argument("--answer", default="", help="提交图上看到的验证码")
    ap.add_argument("--probe", action="store_true", help="只探读侧是否恢复")
    ap.add_argument("--page", nargs="?", const="imfrozen", default="",
                    help="用浏览器看限制页官方原文（可带 type，默认 imfrozen）")
    ap.add_argument("--referer", default="", help="覆盖 referer（默认用 --get 记下的）")
    args = ap.parse_args()

    if not (args.get or args.answer or args.probe or args.page):
        ap.print_help()
        return 1

    if args.page:
        account = _load_account(args.account)
        print(f"账号 #{account.id} {account.nickname or account.label} "
              f"state={account.state}")
        return 0 if show_page(account, args.page) else 2

    account = _load_account(args.account)
    print(f"账号 #{account.id} {account.nickname or account.label} state={account.state}")

    if args.get:
        fetch_captcha(account)
    if args.answer:
        ok = submit(account, args.answer.strip(), referer=args.referer)
        if ok:
            time.sleep(2)
            probe_read(account)
        else:
            print("申诉被拒（见上面的 error.code）—— 读侧状态未变")
    if args.probe and not args.answer:
        return 0 if probe_read(account) else 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
