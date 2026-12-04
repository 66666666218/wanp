"""知乎纯协议发布链路（草稿 → 正文 → 发布 → 删除），每步可单独验证。

链路（2026-11-12 全程抓包实证）：
  1. `POST https://zhuanlan.zhihu.com/api/articles/drafts`
     body `{"title":..,"delta_time":N,"can_reward":false}` → 拿 draft id
  2. `PATCH https://zhuanlan.zhihu.com/api/articles/{id}/draft`
     body `{"content":"<p>..</p>","table_of_contents":false,"delta_time":N,"can_reward":false}`
  3. `PUT https://zhuanlan.zhihu.com/api/articles/{id}/publish` body `{}`
     → 200 + 文章对象（`state: published` / `url`）。**不要任何签名头。**
  4. `DELETE https://zhuanlan.zhihu.com/api/articles/{id}`（失败收尾/删稿用）

★ 为什么不用前端那条 `POST www.zhihu.com/api/v4/content/publish`：
  - 它要 `x-zse-93/96` + `x-zst-81`。签名我们能算（`tools/zhihu_sign.js`，
    `/api/v4/me` 200 已验证），但**这个端点的 2015「网络环境或行为异常」
    落在签名校验之前** —— 实测：不带签名 403/10001，带错签名和带对签名
    返回一模一样的 2015。也就是说签名对不对根本无从判断，验不了的东西不能
    当路走。
  - zhuanlan 域的 `PUT /publish` 走 cookie + `x-xsrftoken`，与草稿接口同源
    鉴权，2026-11-12 在「小满上岸笔记」上实测：`state=published`、
    `articles_count` 0→1、www 侧 `/api/v4/articles/{id}` 可读回。
  - `POST` 到同一路径是 405（方法不对）—— 别往 POST 方向试错。

★ 埋点（都是"真人才会有的痕迹"）：
  - `delta_time`：输入耗时（秒级整数）。UI 自己发 0 是它懒，我们给按字数估的
    合理值 —— 0 是明牌机器人。
  - `traceId`：`<毫秒时间戳>,<uuid4>`（抓包 `1794461332790,4b0e3d8f-...`
    正好是抓包时刻的 ms + 一个 uuid）。写死会撞车，必须每次新生成。
    仅 www 那条路用得上，留着以备前端改回。
  - `x-zst-81`：浏览器整场不变（497 字符），但**不是** 2015 的成因 ——
    加上它、以及把它并进签名原文，都试过，2015 不变。

用法：
    # 真发一篇（草稿 + 正文 + 发布，与适配器同一条路）
    python tools/zhihu_draft.py --account 5 --title "标题" --content "正文" --confirm
    # 收尾删文章/删草稿
    python tools/zhihu_draft.py --account 5 --delete 2104xxxx --confirm
    # 诊断 www 那条路的签名门禁（零副作用，用不存在的 draft id）
    python tools/zhihu_draft.py --account 5 --probe
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import argparse  # noqa: E402
import html as _html  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import random  # noqa: E402
import re  # noqa: E402
import subprocess  # noqa: E402
import time  # noqa: E402
import uuid  # noqa: E402

from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Account  # noqa: E402
from app.infra.credentials import credential_of  # noqa: E402
from app.infra.egress import request_context  # noqa: E402

ZHUANLAN = "https://zhuanlan.zhihu.com"
WWW = "https://www.zhihu.com"
DRAFT_URL = ZHUANLAN + "/api/articles/drafts"
PUBLISH_URL = WWW + "/api/v4/content/publish"
ZSE93 = "101_3_3.0"
SIGN_JS = Path(__file__).resolve().parent / "zhihu_sign.js"


class ZhihuProtocolError(RuntimeError):
    """协议层失败（签名被拒 / 接口改版 / 风控拦截）。"""


# ── cookie 取值 ────────────────────────────────────────────────
def cookie_val(cookie: str, name: str) -> str:
    for part in cookie.split(";"):
        k, _, v = part.strip().partition("=")
        if k == name:
            return v
    return ""


def _dc0(cookie: str) -> str:
    return cookie_val(cookie, "d_c0")


def _xsrf(cookie: str) -> str:
    return cookie_val(cookie, "_xsrf")


# ── 签名 ──────────────────────────────────────────────────────
def sign(path: str, dc0: str, body: str | None = None, zst81: str = "") -> str:
    """调官方 bundle（`tools/zhihu_sign.js`）算 `x-zse-96`。

    ★ 结果是**不确定的**（线上 encrypt 带随机 IV）——这是正常的：服务端解密
    验证，同一个 path/body 每次算出来都不同，但都合法。
    ★ 原文顺序 `[zse93, path, dc0, body, xZst81]`：带了 `x-zst-81` 头就必须
    把它也算进去，否则服务端算出来的摘要对不上。
    """
    cmd = ["node", str(SIGN_JS), path, dc0]
    if body is not None or zst81:
        cmd.append(body or "")
    if zst81:
        cmd.append(zst81)
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    if out.returncode != 0:
        raise ZhihuProtocolError(f"签名失败: {out.stderr.strip()[:200]}")
    return out.stdout.strip()


# ── 埋点数值 ──────────────────────────────────────────────────
def typing_seconds_for_title(title: str) -> int:
    """标题输入耗时：真人手打 ~1.2-3 字/秒，外加改标题的停顿。"""
    return max(3, int(len(title) / random.uniform(1.2, 3.0)) + random.randint(1, 4))


def typing_seconds_for_body(text: str) -> int:
    """正文输入耗时（草稿 PATCH 的 `delta_time` 单位是**秒**，抓包值 4）。"""
    return max(3, int(len(text) / random.uniform(8, 20)))


def new_trace_id() -> str:
    """`<ms 时间戳>,<uuid4>` —— 抓包格式原样复刻。"""
    return f"{int(time.time() * 1000)},{uuid.uuid4()}"


def _text_length(html: str) -> int:
    """`hybrid.textLength`：去标签后的纯文本字数（抓包 26 对得上）。"""
    txt = re.sub(r"<[^>]+>", "", html)
    txt = _html.unescape(txt).replace("\u00a0", " ")
    return len(txt.strip())


# ── body 构造 ─────────────────────────────────────────────────
def build_publish_body(draft_id: str, title: str, html: str) -> dict:
    """按抓到的 928 字节请求逐字段复刻。字段少一个都可能被判定异常。"""
    inner = {
        "commentPermission": "anyone",
        "disclaimer_type": "none",
        "disclaimer_status": "close",
        "table_of_contents_enabled": False,
        "content": html,
        "title": title,
        "commercial_report_info": {"commercial_types": []},
        "commercial_zhitask_bind_info": None,
        "canReward": False,
    }
    return {
        "action": "article",
        "data": {
            "publish": {"traceId": new_trace_id()},
            "extra_info": {
                "publisher": "pc",
                "pc_business_params": json.dumps(
                    inner, ensure_ascii=False, separators=(",", ":")),
            },
            "draft": {"disabled": 1, "id": str(draft_id), "isPublished": False},
            "commentsPermission": {"comment_permission": "anyone"},
            "creationStatement": {"disclaimer_type": "none",
                                  "disclaimer_status": "close"},
            "contentsTables": {"table_of_contents_enabled": False},
            "commercialReportInfo": {"isReport": 0},
            "appreciate": {"can_reward": False, "tagline": ""},
            "hybridInfo": {},
            "hybrid": {"html": html, "textLength": _text_length(html)},
            "title": {"title": title},
        },
    }


def plain_to_html(text: str) -> str:
    """纯文本 → 知乎编辑器认的 `<p>` 段落。空行并段，零宽字符原样保留。

    ★ 必须转义 `& < >`：正文里出现半个尖括号，浏览器会把后面整段当标签吃掉，
    发出去的文章少一截还不报错。零宽字符（\\u200b 等）不算空白，不转义。
    """
    lines = [ln.strip() for ln in text.replace("\r\n", "\n").split("\n")]
    paras: list[str] = []
    buf: list[str] = []
    for ln in lines:
        if ln:
            buf.append(ln)
        elif buf:
            paras.append(" ".join(buf))
            buf = []
    if buf:
        paras.append(" ".join(buf))
    out = []
    for p in paras:
        esc = p.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        out.append(f"<p>{esc}</p>")
    return "\n".join(out)


# ── 单步调用 ──────────────────────────────────────────────────
def _send(ctx, cookie: str, method: str, url: str, body: str,
          *, sign_path: str | None = None,
          zst81: str = "",
          referer: str = "", origin: str = "") -> tuple[int, str]:
    """★ `referer`/`origin` 可覆盖：文章链在 zhuanlan 域，回答链在 www 域。
    拿 zhuanlan 的 Referer 去打 www 的写接口，属于"跨域伪造"形态 ——
    虽然多数时候不拦，但没有理由留下这个痕迹。

    ★ 2026-11-18 换成 `app.infra.http.request_via`（原来是裸 `requests`）。
      差别不在"能不能发出去"，而在**握手长什么样**：
        - `requests` 走 OpenSSL 默认套件，JA3/JA4 是 Python 客户端的指纹。
          头可以伪装成 Chrome，握手不能 —— 这是写路径上最硬的自曝。
        - `request_via` 走 `curl_cffi` 的会话（impersonate 由 UA 推出）
          ＋ keep-alive ＋ CookieJar。**Cookie 不再手拼成头**：浏览器由 jar
          按域带，并会响应 `Set-Cookie` 更新；手拼的头永远不更新，平台一
          轮换我们就一直拿旧串（表现为"越跑越容易掉登录"）。
      降级纪律仍在：curl_cffi 不可用 → `request_via` 内部退回 `requests`，
      丢指纹但链路不断，并打一条 warning（不会静悄悄过去）。
    """
    from app.infra.http import request_via

    hdrs = {
        "Content-Type": "application/json",
        "x-requested-with": "fetch",
        "x-xsrftoken": _xsrf(cookie),
        "Referer": referer or (ZHUANLAN + "/write"),
        "Origin": origin or ZHUANLAN,
        "Accept-Encoding": "gzip, deflate",
    }
    if sign_path:
        hdrs["x-zse-93"] = ZSE93
        hdrs["x-zse-96"] = sign(sign_path, _dc0(cookie), body, zst81)
    if zst81:
        hdrs["x-zst-81"] = zst81

    resp = request_via(ctx, method, url, cookie=cookie, headers=hdrs,
                       timeout=30, data=body.encode("utf-8"))
    return resp.status_code, resp.text


def create_draft(ctx, cookie: str, title: str) -> dict:
    payload = {
        "title": title,
        "delta_time": typing_seconds_for_title(title),
        "can_reward": False,
    }
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    code, text = _send(ctx, cookie, "POST", DRAFT_URL, body)
    return _as_json(code, text, "建草稿")


def write_draft(ctx, cookie: str, draft_id: str, html: str) -> dict:
    payload = {
        "content": html,
        "table_of_contents": False,
        "delta_time": typing_seconds_for_body(html),
        "can_reward": False,
    }
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    url = f"{ZHUANLAN}/api/articles/{draft_id}/draft"
    code, text = _send(ctx, cookie, "PATCH", url, body)
    return _as_json(code, text, "写正文", allow_empty=True)


def _as_json(code: int, text: str, what: str, *, allow_empty: bool = False) -> dict:
    """★ 不能直接 `json.loads(resp.text)`：走隧道时偶发空 body / 挑战页，
    裸 JSONDecodeError 会把"代理抖了一下"误报成"接口改版"。

    ★ `allow_empty`：草稿 PATCH 成功时**返回 200 + 0 字节**（接口不回内容），
    不能当失败。
    """
    if code not in (200, 201):
        raise ZhihuProtocolError(f"{what}失败 HTTP {code}: {text[:300]}")
    if allow_empty and not text.strip():
        return {}
    try:
        return json.loads(text)
    except Exception:                                     # noqa: BLE001
        raise ZhihuProtocolError(
            f"{what}返回非 JSON（HTTP {code}，{len(text)} 字节）: {text[:300]!r}") from None


def publish_draft(ctx, cookie: str, draft_id: str) -> tuple[int, str]:
    """★ 发布走 **zhuanlan 域的 `PUT /api/articles/{id}/publish`**（2026-11-12）。

    为什么不走前端那个 `POST www.zhihu.com/api/v4/content/publish`：
      - www 那个要 `x-zse-96`（+ `x-zst-81`），而 2015「网络环境或行为异常」
        落在**签名校验之前** —— 带错签名和带对签名返回一模一样，等于签名
        对不对根本无从判断，只能靠代理/IP 的运气。
      - zhuanlan 这个旧路由**不要任何签名头**，只要 cookie + `x-xsrftoken`，
        和草稿接口同一套鉴权 —— 而草稿接口我们已经跑通了。
      - 返回体就是文章对象（`state: published` / `url`），判据明确。
    `POST` 到同一路径是 405（方法不对），别试错方向。
    """
    return _send(ctx, cookie, "PUT", f"{ZHUANLAN}/api/articles/{draft_id}/publish",
                 "{}")


def delete_draft(ctx, cookie: str, article_id: str) -> tuple[int, str]:
    """删草稿/删文章同一条：`DELETE /api/articles/{id}`（200 + 空 body）。"""
    return _send(ctx, cookie, "DELETE", f"{ZHUANLAN}/api/articles/{article_id}", "")


def delete_article(ctx, cookie: str, article_id: str,
                   *, zst81: str = "") -> tuple[int, str]:
    return _send(ctx, cookie, "DELETE", f"{WWW}/api/v4/articles/{article_id}", "",
                 sign_path=f"/api/v4/articles/{article_id}", zst81=zst81)


# ── 回答（2026-11-12 打通） ────────────────────────────────────
#: ★ 回答接口的评论设置**只认 `all`**，传 `anyone` 会 400
#:   「不支持的评论设置」。而文章那条链路的 `commentPermission` 恰恰是
#:   `anyone` —— **两个域两套取值**，别互相抄。
ANSWER_COMMENT_PERM = "all"

#: 问题 URL 里抠 qid：`/question/57627301`、`/question/57627301/answer/xx`
_QID_RE = re.compile(r"/question/(\d{6,})")

#: 已经答过这个题 —— 不是故障，是这个目标位对这条号用完了。
_ALREADY_MARKS = ("已回答过该问题", "已经回答过", "重复回答")


def parse_qid(question: str) -> str:
    """问题 id：接受纯数字、问题 URL、回答 URL 三种形态。

    ★ 回答 URL（`/question/{qid}/answer/{aid}`）里**含 qid**，所以同一套
      正则能覆盖；而裸的 `/answer/{aid}` 只能是回答页短链，需要先落问题
      —— 那种形态这里返回空，让调用方走浏览器（`_answer_in` 本来就跟随
      302）。
    """
    s = (question or "").strip()
    if s.isdigit():
        return s
    m = _QID_RE.search(s)
    return m.group(1) if m else ""


def answer_question(ctx, cookie: str, qid: str, html: str) -> tuple[int, str]:
    """`POST www.zhihu.com/api/v4/questions/{qid}/answers`

    ★ 必须带 `x-zse-96`（与文章那条 zhuanlan 路由不同）。
    ★ 实测通过的字段集就是下面四个；`reward_setting` 可省。
    """
    payload = {
        "content": html,
        "reshipment_settings": "allowed",
        "comment_permission": ANSWER_COMMENT_PERM,
        "table_of_contents_enabled": False,
    }
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    path = f"/api/v4/questions/{qid}/answers"
    return _send(ctx, cookie, "POST", WWW + path, body, sign_path=path,
                 referer=f"{WWW}/question/{qid}", origin=WWW)


def edit_answer(ctx, cookie: str, answer_id: str, html: str,
                *, qid: str = "") -> tuple[int, str]:
    """改自己的回答：`PUT /api/v4/answers/{aid}` → **200 + 空 body**。

    存在的意义不只是"纠错"：写完立刻改一次（补一句、改个措辞）是真人行为，
    而"发完再也不碰"才是脚本。失败重发时也可用它把占位内容换掉，
    比"删了再发"干净（同一问题下发过又删，本身是个异常痕迹）。
    """
    payload = {
        "content": html,
        "reshipment_settings": "allowed",
        "comment_permission": ANSWER_COMMENT_PERM,
        "table_of_contents_enabled": False,
    }
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    ref = f"{WWW}/question/{qid}" if qid else f"{WWW}/"
    return _send(ctx, cookie, "PUT", f"{WWW}/api/v4/answers/{answer_id}", body,
                 sign_path=f"/api/v4/answers/{answer_id}", referer=ref, origin=WWW)


def answer_sync(account_id: int, question: str, body: str,
                *, html: bool = False) -> dict:
    """回答一条问题。返回结构同 `publish_sync`。

    成功：`{"ok": True, "id": <aid>, "url": "https://www.zhihu.com/question/<qid>/answer/<aid>"}`
    失败：`{"ok": False, "error": .., "needs_human": .., "reason": ..}`
      reason ∈ locked / risk / duplicate / target / empty / sig / route-gone / net
    ★ `duplicate` **不是故障**：这条号已经答过这个题，换目标位即可，
      不该记罚、也不该重试。
    """
    out: dict = {"ok": False, "id": "", "url": "", "error": "",
                 "needs_human": False, "reason": ""}
    qid = parse_qid(question)
    if not qid:
        out.update(error=f"认不出问题 id（需 question URL 或数字）: "
                         f"{(question or '')[:80]}",
                   needs_human=True, reason="target")
        return out

    try:
        _nickname, cookie, ctx = _load(account_id)
    except SystemExit as exc:
        out.update(error=str(exc), needs_human=True, reason="account")
        return out
    if not cookie:
        out.update(error="缺知乎 cookie 凭据", needs_human=True, reason="account")
        return out

    content = body if html else plain_to_html(body)
    if not _text_length(content):
        out.update(error="回答正文为空（清洗后没有可发内容）",
                   needs_human=True, reason="empty")
        return out

    try:
        code, text = answer_question(ctx, cookie, qid, content)
    except Exception as exc:                              # noqa: BLE001
        out.update(error=f"{type(exc).__name__}: {exc}"[:300],
                   needs_human=False, reason="net")
        return out

    if code in (200, 201):
        try:
            data = json.loads(text)
        except Exception:                                 # noqa: BLE001
            data = {}
        aid = str(data.get("id") or "")
        if aid:
            url = str(data.get("url") or f"{WWW}/question/{qid}/answer/{aid}")
            out.update(ok=True, id=aid, url=url)
            return out
        out.update(error=f"回答返回 HTTP {code} 但没有 id: {text[:200]}",
                   needs_human=True, reason="unknown")
        return out

    reason, human = classify(code, text)
    if any(m in _readable(text) for m in _ALREADY_MARKS):
        out.update(error=f"已答过该问题: {_readable(text)[:160]}",
                   needs_human=False, reason="duplicate")
        return out
    out.update(error=f"回答 HTTP {code}: {_readable(text)[:240]}",
               needs_human=human, reason=reason)
    return out


# ── 失败归因 ──────────────────────────────────────────────────
#: 平台判罚：账号被限制使用。**不是内容问题，换标题换正文都没用。**
_LOCKED_MARKS = ("暂时被限制使用", "存在异常行为")
#: 风控墙：出口/设备被判异常，需要人去做安全验证。
_RISK_MARKS = ("网络环境或行为异常", "请进行安全验证")
#: 频率限制（4031 /「近期发布频率过高，请 24 小时后重试」）。**不是账号被封、
#: 也不是内容有问题** —— 草稿已经建好，滚动 24h 窗口到了重发原稿即可。
#: ★ 与 `locked`/`risk` 分开：那两类换标题换正文都没用；rate_limited 用同一份
#:   原稿就能恢复（docs §25.3）。浏览器路早有 toast 抓这段文案，协议路原先
#:   落到 unknown → 被调度无谓重试，这里补齐同一口径。
_RATE_LIMIT_MARKS = ("频率过高", "24小时后重试", "24 小时后重试", "操作频繁",
                     "发布太频繁", "4031")


def _readable(text: str) -> str:
    """把响应变成能读、也能做关键词匹配的形态。

    ★ 知乎的错误响应是 **ASCII 转义的 JSON**（`"\\u60a8\\u7684\\u8d26\\u53f7..."`），
      直接拿中文关键词去 `in` 一个字都匹配不上 —— 归因会静默退化成 unknown，
      然后账号被带着"临时限制"的身份一遍遍重试。所以先解码再匹配。
    """
    try:
        return json.dumps(json.loads(text), ensure_ascii=False)
    except Exception:                                     # noqa: BLE001
        return text


def classify(code: int, text: str) -> tuple[str, bool]:
    """把响应翻成 `(原因, 是否要人)`。**不要让两种失败混成一种**：
    `locked` 要人申诉，`risk` 要人过验证，`unknown` 交给调度重试。"""
    body = _readable(text)
    if any(m in body for m in _LOCKED_MARKS):
        return "locked", True
    if any(m in body for m in _RISK_MARKS) or '"code":2015' in body.replace(" ", ""):
        return "risk", True
    # ★ 限流排在 locked/risk 之后、sig 之前：它不用人介入，也不该被当成
    #   签名门禁去立即重试（24h 窗口没到，重试一百次也是一样的话）。
    if any(m in body for m in _RATE_LIMIT_MARKS) or code == 4031:
        return "rate_limited", True
    if code == 405:
        return "route-gone", True          # 方法/路由被改，代码要跟
    if code == 403 and "10001" in body:
        return "sig", False                # 签名门禁，环境无关，可重试
    return "unknown", False


def publish_sync(account_id: int, title: str, body: str,
                 *, html: bool = False, hesitate: bool = True) -> dict:
    """完整链路：建草稿 → 写正文 → 发布。返回 dict（供适配器直接翻译）。

    成功：`{"ok": True, "id": .., "url": ..}`
    失败：`{"ok": False, "error": .., "needs_human": .., "reason": ..}`
      reason ∈ locked / risk / route-gone / sig / empty / review / net / account
    ★ 失败时**把草稿删掉**：草稿箱里堆几十个没发的稿子，本身就是"这号
      在批量生产内容"的形态证据。
    """
    out: dict = {"ok": False, "id": "", "url": "", "error": "",
                 "needs_human": False, "reason": ""}
    try:
        _nickname, cookie, ctx = _load(account_id)
    except SystemExit as exc:
        out.update(error=str(exc), needs_human=True, reason="account")
        return out
    if not cookie:
        out.update(error="缺知乎 cookie 凭据", needs_human=True, reason="account")
        return out

    content = body if html else plain_to_html(body)
    if not _text_length(content):
        out.update(error="正文为空（清洗后没有可发内容）",
                   needs_human=True, reason="empty")
        return out

    draft_id = ""
    stage = "draft"
    try:
        d = create_draft(ctx, cookie, title)
        draft_id = str(d.get("id") or "")
        if not draft_id:
            raise ZhihuProtocolError(f"建草稿没返回 id: {str(d)[:200]}")
        stage = "write"
        write_draft(ctx, cookie, draft_id, content)
        # ★ 写正文声明的 delta_time 得和真实间隔对得上，否则埋点自相矛盾：
        #   声称"打了 20 秒字"，服务端却看到建稿 0.5 秒就点了发布。
        if hesitate:
            _hesitate(content)
        stage = "publish"
        code, text = publish_draft(ctx, cookie, draft_id)
    except ZhihuProtocolError as exc:
        reason, human = classify(0, str(exc))
        _cleanup(ctx, cookie, draft_id)
        out.update(error=f"{stage}: {exc}"[:300], needs_human=human, reason=reason)
        return out
    except Exception as exc:                              # noqa: BLE001
        _cleanup(ctx, cookie, draft_id)
        out.update(error=f"{stage}: {type(exc).__name__}: {exc}"[:300],
                   needs_human=False, reason="net")
        return out

    if code == 200:
        try:
            data = json.loads(text)
        except Exception:                                 # noqa: BLE001
            data = {}
        art_id = str(data.get("id") or draft_id)
        state = str(data.get("state") or "")
        url = str(data.get("url") or f"{ZHUANLAN}/p/{art_id}")
        if state == "published":
            out.update(ok=True, id=art_id, url=url)
            return out
        # 200 但没 published：草稿还在，删掉再报
        _cleanup(ctx, cookie, draft_id)
        out.update(error=f"publish 返回 200 但 state={state or '空'}"
                         f"（多半进了审核）: {_readable(text)[:200]}",
                   needs_human=True, reason="review")
        return out

    reason, human = classify(code, text)
    if reason == "rate_limited":
        # ★ 限流时**保留草稿**（docs §25.3）：正文已经写好，滚动 24h 窗口到了
        #   直接 `publish_draft` 提升原稿即可，换标题重发 = 又建一份草稿、
        #   又多一堆"这号在批量生产"的形态证据。返回 draft_id 给上层存账本。
        #   注意 needs_human=True 是"这事自动化解决不了、要等窗口"，不是
        #   "账号坏了" —— 上层按 rate_limited 记状态，不判 expired/LOST。
        out.update(error=f"publish HTTP {code}: {_readable(text)[:240]}",
                   needs_human=True, reason="rate_limited",
                   draft_id=draft_id, retry_after_h=24)
        return out
    _cleanup(ctx, cookie, draft_id)
    out.update(error=f"publish HTTP {code}: {_readable(text)[:240]}",
               needs_human=human, reason=reason)
    return out


def resume_draft(account_id: int, draft_id: str) -> dict:
    """提升一份**已存在**的草稿（限流窗口过后重发原稿，不换标题）。

    与 `publish_sync` 的区别：不建稿、不写正文、不停顿 —— 那些动作在
    限流那次已经做过了，重做只会再留一次形态证据。这里只发一个
    `PUT /api/articles/{id}/publish`。

    成功：`{"ok": True, "id": .., "url": ..}`
    失败：`{"ok": False, "error": .., "needs_human": .., "reason": ..}`
    ★ 成功后**不删草稿**：知乎发布后 draft 会转成 article，此时草稿已经
      不在草稿箱；再调 delete_draft 是多余请求（还可能 404 误报成失败）。
    """
    out: dict = {"ok": False, "id": "", "url": "", "error": "",
                 "needs_human": False, "reason": ""}
    draft_id = str(draft_id or "").strip()
    if not draft_id or not draft_id.isdigit():
        out.update(error=f"草稿 id 不合法（{draft_id!r}）", needs_human=True,
                   reason="draft-id")
        return out
    try:
        _nickname, cookie, ctx = _load(account_id)
    except SystemExit as exc:
        out.update(error=str(exc), needs_human=True, reason="account")
        return out
    if not cookie:
        out.update(error="缺知乎 cookie 凭据", needs_human=True, reason="account")
        return out
    try:
        code, text = publish_draft(ctx, cookie, draft_id)
    except Exception as exc:                              # noqa: BLE001
        out.update(error=f"resume: {type(exc).__name__}: {exc}"[:300],
                   needs_human=False, reason="net")
        return out
    if code == 200:
        try:
            data = json.loads(text)
        except Exception:                                 # noqa: BLE001
            data = {}
        art_id = str(data.get("id") or draft_id)
        state = str(data.get("state") or "")
        if state == "published":
            out.update(ok=True, id=art_id,
                       url=str(data.get("url") or f"{ZHUANLAN}/p/{art_id}"))
            return out
        out.update(error=f"resume 返回 200 但 state={state or '空'}",
                   needs_human=True, reason="review")
        return out
    reason, human = classify(code, text)
    out.update(error=f"resume HTTP {code}: {_readable(text)[:240]}",
               needs_human=human, reason=reason)
    return out


def _hesitate(html: str, *, cap: float = 180.0) -> float:
    """发布前"看一遍"的停顿。

    真人在编辑器里的动作顺序是：建稿 → 打字 → 从头到尾过一遍 → 点发布。
    我们纯协议走完只花 <1 秒，而 `delta_time` 声称打了几十秒的字 —— 服务端
    把这两个时间对一下就知道这份稿子不是人写的。

    停顿 = 0.6~1.4 × 声明的打字耗时 + 10~60 秒通读，封顶 180 秒
    （再长就只是占着工作线程，收益递减）。`ZHIHU_PROTO_NO_DELAY=1` 可关。
    """
    if os.environ.get("ZHIHU_PROTO_NO_DELAY") == "1":
        return 0.0
    wait = typing_seconds_for_body(html) * random.uniform(0.6, 1.4) \
        + random.uniform(10, 60)
    wait = min(wait, cap)
    time.sleep(wait)
    return wait


def _cleanup(ctx, cookie: str, draft_id: str) -> None:
    if not draft_id:
        return
    try:
        delete_draft(ctx, cookie, draft_id)
    except Exception:                                     # noqa: BLE001
        pass


# ── CLI ───────────────────────────────────────────────────────
def _load(account_id: int):
    with get_session_factory()() as db:
        acc = db.get(Account, account_id)
        if acc is None:
            raise SystemExit(f"✗ 账号 {account_id} 不存在")
        return acc.nickname, credential_of(acc, "cookie"), request_context(acc, xhr=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", type=int, default=6)
    ap.add_argument("--title", default="")
    ap.add_argument("--content", default="")
    ap.add_argument("--draft-id", default="", help="只写正文（PATCH）到已有草稿")
    ap.add_argument("--publish", default="", metavar="DRAFT_ID",
                    help="发布指定草稿（真实动作）")
    ap.add_argument("--probe", action="store_true",
                    help="零副作用探签名：用不存在的 draft id 打 publish")
    ap.add_argument("--delete", default="", metavar="ARTICLE_ID")
    ap.add_argument("--zst81", default="",
                    help="x-zst-81 指纹；给 'capture' 则从 data/tmp/zhihu_publish_caught.json 取")
    ap.add_argument("--confirm", action="store_true")
    args = ap.parse_args()

    zst81 = args.zst81
    if zst81 == "capture":
        raw = json.loads(Path("data/tmp/zhihu_publish_caught.json").read_text(encoding="utf-8"))
        zst81 = next(h["headers"].get("x-zst-81", "") for h in raw
                     if h["url"].endswith("/content/publish"))

    nickname, cookie, ctx = _load(args.account)
    if not cookie:
        print("✗ 账号没有 cookie 凭据")
        return 3
    print(f"账号 {nickname} | _xsrf={_xsrf(cookie)!r} | d_c0={_dc0(cookie)[:12]}…")
    print(f"出口 {ctx.proxy_url or '（本机）'}")

    # ── 删除（草稿/文章同一条）──
    if args.delete:
        if not args.confirm:
            print(f"（未 --confirm）将删除 {args.delete}")
            return 0
        code, text = delete_draft(ctx, cookie, args.delete)
        print(f"DELETE → HTTP {code}\n{text[:300]}")
        return 0 if code == 200 else 6

    # ── 探签名（零副作用）──
    if args.probe:
        fake = "2104200000000000000"
        title = args.title or "探针"
        html = "<p>探针</p>"
        body = json.dumps(build_publish_body(fake, title, html),
                          ensure_ascii=False, separators=(",", ":"))
        print(f"body({len(body)} 字节) 前 200: {body[:200]}")
        print(f"x-zst-81 {'有' if zst81 else '无'}"
              f"{'（%d 字符）' % len(zst81) if zst81 else ''}")
        code, text = _send(ctx, cookie, "POST", PUBLISH_URL, body,
                           sign_path="/api/v4/content/publish", zst81=zst81)
        print(f"\nHTTP {code}\n{text[:400]}")
        if code == 403:
            print("\n✗ 403 → 签名或指纹没过（试补 x-zst-81）")
        elif code == 200:
            print("\n? 200 带假 draft id 居然成功 —— 需要人工确认")
        else:
            print("\n✓ 不是 403：签名被接受，剩下的是业务错误（draft 不存在）")
        return 0

    # ── 只写正文 ──
    if args.draft_id and not args.publish:
        html = args.content if args.content.lstrip().startswith("<") else plain_to_html(args.content)
        if not args.confirm:
            print(f"（未 --confirm）将 PATCH 草稿 {args.draft_id}，{len(html)} 字节")
            return 0
        data = write_draft(ctx, cookie, args.draft_id, html)
        print(f"✓ HTTP 200，草稿 {data.get('id')} 正文已写")
        return 0

    # ── 发布指定草稿（zhuanlan 域 PUT，无签名）──
    if args.publish:
        if not args.confirm:
            print(f"（未 --confirm）将发布草稿 {args.publish}")
            return 0
        code, text = publish_draft(ctx, cookie, args.publish)
        print(f"PUT publish → HTTP {code}\n{text[:400]}")
        if code == 200:
            try:
                d = json.loads(text)
                print(f"\n✓ state={d.get('state')} url={d.get('url')}")
            except Exception:                             # noqa: BLE001
                print("\n? 200 但不是 JSON —— 要人工核对是否真的发出去了")
        else:
            print(f"\n✗ 归因: {classify(code, text)}")
        return 0 if code == 200 else 6

    # ── 全链：建草稿 → 写正文 → 发布（与适配器同一条路）──
    if not args.title:
        print("✗ 需要 --title")
        return 2
    html = args.content if args.content.lstrip().startswith("<") else plain_to_html(args.content)
    if not args.confirm:
        print(f"将把「{args.title}」发出去（{_text_length(html)} 字）")
        print(f"  标题 delta_time = {typing_seconds_for_title(args.title)}s")
        print(f"  正文 delta_time = {typing_seconds_for_body(html)}s")
        print("（未 --confirm：只打印）")
        return 0

    res = publish_sync(args.account, args.title, args.content)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0 if res["ok"] else 6


# ---------------------------------------------------------------- 评论 / 顶帖
#
#: 2026-11-14 真号实测:#5「小满上岸笔记」
#:   - `POST /api/v4/comment_v5/answers/{aid}/comment`  → 200 + 评论对象
#:   - `POST /api/v4/comment_v5/articles/{aid}/comment` → 200(文章同一套)
#:   - `DELETE /api/v4/comments/{cid}`                  → 204
#:   三个都要 `x-zse-96`(与回答发布同一堵签名墙,签名函数现成)。
#:   旧的 `/api/v4/answers/{aid}/comments` 也通,但 v5 是知乎自己在用的那套,
#:   优先 v5;旧路留作对照,不要在正式代码里两套都打(会留下重复评论)。
#
#: ★ 为什么必须走协议:知乎对**浏览器通道**有独立的一道墙 —— 出口 IP 一旦
#:   被判「网络环境存在异常」,整页只剩「开始验证」按钮,评论框根本不存在。
#:   而同一条出口上,带签名+cookie 的协议请求依然 200(2026-11-14 实测:
#:   tx01 浏览器全墙、协议全通)。顶帖走浏览器 = 把自己的命挂在最脆的一环上。


def comment_target(ctx, cookie: str, aid: str, text: str, *,
                   kind: str = "answer",
                   referer: str = "") -> tuple[int, str]:
    """给回答/文章发一条评论。`kind` ∈ `answer` | `article`。

    `reply_comment_id="0"` 是「评论正文」而不是回复某条评论 —— 少了它
    知乎会按缺字段 400。
    """
    seg = "answers" if kind == "answer" else "articles"
    path = f"/api/v4/comment_v5/{seg}/{aid}/comment"
    payload = {"content": text, "reply_comment_id": "0"}
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return _send(ctx, cookie, "POST", WWW + path, body, sign_path=path,
                 referer=referer or WWW, origin=WWW)


def delete_comment(ctx, cookie: str, comment_id: str, *,
                   referer: str = "") -> tuple[int, str]:
    """删自己刚发的评论(成功 = 204 空体)。

    存在的意义是**自撤回**:顶帖一旦发现自己其实是重复发言(上一轮超时但
    服务端已写入),得能把自己那条抹掉,否则同一帖下留着两条一模一样的话。
    """
    path = f"/api/v4/comments/{comment_id}"
    return _send(ctx, cookie, "DELETE", WWW + path, "", sign_path=path,
                 referer=referer or WWW, origin=WWW)


def comment_sync(account_id: int, tid: str, text: str, *,
                 kind: str = "answer", referer: str = "") -> dict:
    """评论的完整协议路。返回结构同 `publish_sync`。

    reason ∈ ok / locked / risk / sig / route-gone / target / empty /
             net / account / unknown
    ★ 归因复用 `classify`:不得在这里另写一份关键词表 —— 两处各写一份,
      迟早一处漏「限制使用」把号判成 expired,冷完又去撞同一堵墙。
    """
    out: dict = {"ok": False, "id": "", "error": "", "needs_human": False,
                 "reason": ""}
    aid = (tid or "").strip()
    if not aid.isdigit():
        out.update(error=f"评论需要数字 id,拿到 {tid!r}",
                   needs_human=True, reason="target")
        return out
    try:
        _nickname, cookie, ctx = _load(account_id)
    except SystemExit as exc:
        out.update(error=str(exc), needs_human=True, reason="account")
        return out
    if not cookie:
        out.update(error="缺知乎 cookie 凭据", needs_human=True, reason="account")
        return out
    txt = (text or "").strip()
    if not txt:
        out.update(error="评论内容为空", needs_human=True, reason="empty")
        return out

    try:
        code, body = comment_target(ctx, cookie, aid, txt, kind=kind,
                                    referer=referer)
    except Exception as exc:                              # noqa: BLE001
        out.update(error=f"{type(exc).__name__}: {exc}"[:300],
                   needs_human=False, reason="net")
        return out

    if 200 <= code < 300:
        m = re.search(r'"id"\s*:\s*"?(\d+)', body or "")
        out.update(ok=True, id=(m.group(1) if m else ""), reason="ok")
        return out

    reason, human = classify(code, body or "")
    if code == 404:
        # 目标 id 不存在(帖子被删/形状拼错)。要改的是数据,不是账号。
        reason, human = "target", True
    out.update(error=f"HTTP {code} {_readable(body or '')[:200]}",
               needs_human=human, reason=reason)
    return out


if __name__ == "__main__":
    raise SystemExit(main())
