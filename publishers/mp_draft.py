"""mp 后台内部接口: 建草稿 / 查草稿箱 / 删草稿 / 传正文图。

★ 与官方 API(publishers/wechat_draft.py)的关系:
   官方 API 走 api.weixin.qq.com + access_token, 需要每个号启用 AppSecret;
   本模块走 mp.weixin.qq.com + **登录态 cookie**, 只需要能扫码登录后台
   (运营者身份也够用)。两条路线并存, 按号的情况分别走。

★ 这些接口没有公开文档, 是业界逆向出来的, 微信随时可能改字段或加校验。
   所以本模块的做法是: **抓真实请求照抄 + 多方案重试 + 原始响应留档**,
   失效时能立刻看出是哪一步、返回了什么, 而不是只给一句"创建草稿失败"。

★★ 2026-10-21 实测打通(决定性发现, 别再走回头路):
   建草稿的真实请求是 **multipart/form-data**, 端点为
       POST /cgi-bin/operate_appmsg?t=ajax-response&sub=create&type=77&token=..&lang=zh_CN
   之前按网上文章用 application/x-www-form-urlencoded 发, 三套字段组合
   全部返回 ret=200040 / 200002 —— 原因是 urlencoded 发过去服务端**一个字段都收不到**,
   只能返回参数错误。换成 multipart + 完整 127 字段后一次通过(ret=0)。
   字段模板见 publishers/mp_create_fields.py(自动生成)。
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import time
from dataclasses import dataclass
from typing import Any

from core.log import log as _log
from publishers import mp_create_fields
from publishers.mp_session import MP, UA, MPAccount, probe, relogin_hint, session_from

CREATE_URL = "/cgi-bin/operate_appmsg"
LIST_URL = "/cgi-bin/appmsg"

# 浏览器的编辑器选择器 —— 两个 ProseMirror 都没有 id、class 完全相同,
# 只能靠祖先类名区分。用错就会把整篇正文灌进标题框(实测踩过, 见 capture_save.py)。
SEL_TITLE_EDITOR = ".title-editor__input .ProseMirror"
SEL_BODY_EDITOR = ".rich_media_content .ProseMirror"
SEL_SAVE_BTN = "#js_submit button"
EDITOR_PATH = "/cgi-bin/appmsg?t=media/appmsg_edit_v2&action=edit&isNew=1&type=10"

# 正文靠合成 paste 事件交给编辑器自己的粘贴解析(保留内联样式与图片)。
# 直接改 innerHTML 不行 —— ProseMirror 有自己的文档模型, 不认外部 DOM 改动。
_PASTE_JS = """
([sel, html, text]) => {
  const el = document.querySelector(sel);
  if (!el) return 'no-editor';
  el.focus();
  const dt = new DataTransfer();
  dt.setData('text/html', html);
  dt.setData('text/plain', text);
  el.dispatchEvent(new ClipboardEvent('paste', {
    clipboardData: dt, bubbles: true, cancelable: true,
  }));
  return 'ok';
}
"""

_READ_JS = """
([selTitle, selBody]) => {
  const t = document.querySelector('#title');
  const ed = document.querySelector(selBody);
  const head = document.querySelector(selTitle);
  return {
    title: t ? (t.value || '') : '',
    title_live: head ? head.innerText.trim() : '',
    body_len: ed ? ed.innerText.trim().length : 0,
  };
}
"""


@dataclass
class DraftResult:
    ok: bool = False
    media_id: str = ""
    step: str = ""
    error: str = ""
    hint: str = ""
    raw: str = ""          # 原始响应片段, 排错用
    via: str = ""          # 走哪条路成功的: http / browser

    def __bool__(self) -> bool:
        return self.ok


def _check_alive(acct: MPAccount) -> str | None:
    """建草稿前先确认登录态, 免得 cookie 过期还以为是自己格式错。

    ★ 顺手刷 token: 建草稿用的是 acct.token, 服务端万一轮换了它, 建草稿会
      412 "token 错误或已过期"。probe 反正已经拉了根目录页, 把新 token 写回
      acct, 本次进程内的后续请求全部用新 token(落库交给下次 mpkeepalive)。
    """
    ok, msg = probe(acct)
    if not ok:
        return msg
    try:
        from publishers.mp_session import refresh_token
        refresh_token(acct)
    except Exception:
        pass  # 刷不到不影响本次(probe 已确认会话有效)
    return None


# ---------------- 建草稿: HTTP multipart(首选) ----------------
def _fingerprint(acct: MPAccount) -> str:
    """每篇请求带的设备指纹(32 位 hex)。

    ★ 必须**按号派生**, 不能几个号共用一个: 抓包模板里的指纹是号A 的浏览器指纹,
      多号原样复用等于主动告诉微信"这些号都在同一台设备上", 是号矩阵最忌讳的信号。
      这里用 bizuin 做种子, 同一个号每次都稳定(看起来像同一台电脑), 不同号则互不相同。
      想固定成某个值, 设环境变量 MP_FINGERPRINT 覆盖。
    """
    fixed = os.getenv("MP_FINGERPRINT", "")
    if fixed:
        return fixed
    # 账号自带指纹（从号续/cookie 导入）优先：登录上下文里可能绑定了这个值
    if getattr(acct, "fingerprint", ""):
        return acct.fingerprint
    seed = f"gzhzdfw:{acct.bizuin or acct.name or 'x'}"
    return hashlib.md5(seed.encode("utf-8")).hexdigest()


def build_form(acct: MPAccount, title: str, content_html: str,
               digest: str = "", author: str = "", cover_url: str = "",
               appmsgid: str = "") -> list[tuple[str, str]]:
    """按模板拼出 multipart 字段。只替换 PER_REQUEST 里的那几个。

    `appmsgid` 为空 = 新建；有值 = 更新已有的那篇草稿（配合 sub=update）。
    """
    repl = {
        "token": acct.token,
        "random": f"{random.random():.17f}",
        "fingerprint": _fingerprint(acct),
        "AppMsgId": str(appmsgid or ""),
        "title0": title,
        "content0": content_html,
        "digest0": digest,
        "author0": author,
    }
    if cover_url:
        repl["cdn_url0"] = cover_url
        repl["show_cover_pic0"] = "1"
    out: list[tuple[str, str]] = []
    for k, v in mp_create_fields.TEMPLATE:
        out.append((k, repl.get(k, v)))
    return out


def _submit_form(acct: MPAccount, form: list[tuple[str, str]],
                 sub: str = "create", timeout: int = 90) -> DraftResult:
    """把拼好的字段 POST 到 operate_appmsg（create / update 共用）。"""
    s = session_from(acct)
    params = {"t": "ajax-response", "sub": sub, "type": "77",
              "token": acct.token, "lang": "zh_CN"}
    try:
        # files= 里放 (None, value) 会强制走 multipart/form-data, 不带文件名
        r = s.post(MP + CREATE_URL, params=params,
                   files={k: (None, v) for k, v in form},
                   timeout=timeout,
                   headers={"Referer": MP + "/cgi-bin/appmsg?t=media/appmsg_edit_v2&action=edit&isNew=1&type=10",
                            "X-Requested-With": "XMLHttpRequest"})
    except Exception as e:
        return DraftResult(ok=False, step="网络", error=f"{type(e).__name__}: {e}",
                           hint="检查网络, 或稍后重试")
    raw = r.text
    if r.status_code != 200:
        return DraftResult(ok=False, step="HTTP", error=f"HTTP {r.status_code}", raw=raw[:300])
    if "action=login" in raw[:3000]:
        return DraftResult(ok=False, step="登录态", error="cookie 失效(返回登录页)",
                           hint=relogin_hint(acct), raw=raw[:300])
    js = _safe_json(raw)
    if js is None:
        return DraftResult(ok=False, step="解析", error="响应不是 json", raw=raw[:300])
    ret = (js.get("base_resp") or {}).get("ret")
    aid = js.get("appMsgId") or js.get("appmsgid") or ""
    if ret == 0 and aid:
        return DraftResult(ok=True, media_id=str(aid), step=f"成功(http {sub})",
                           via="http", raw=raw[:300])
    if ret in _DEAD_RETS:
        return DraftResult(ok=False, step="登录态", error=_err_text(ret),
                           hint=_ret_hint(ret), raw=raw[:300])
    return DraftResult(ok=False, step="接口返回", error=_err_text(ret),
                       hint=_ret_hint(ret), raw=raw[:400])


def create_draft_http(acct: MPAccount, title: str, content_html: str,
                      digest: str = "", author: str = "", cover_url: str = ""
                      ) -> DraftResult:
    """走纯 HTTP(multipart) 建草稿。快(1-2 秒), 不开浏览器。"""
    if not (title and content_html):
        return DraftResult(ok=False, step="参数", error="标题或正文为空")
    if len(title) > 64:
        return DraftResult(ok=False, step="参数",
                           error=f"标题 {len(title)} 字 > 微信上限 64 字")
    form = build_form(acct, title, content_html, digest, author, cover_url)
    return _submit_form(acct, form, sub="create")


def update_draft_http(acct: MPAccount, appmsgid: str, title: str,
                      content_html: str, digest: str = "", author: str = "",
                      cover_url: str = "") -> DraftResult:
    """更新已有草稿（只改草稿，不发布）。

    ★ 2026-10-26 实测：`operate_appmsg?sub=update` + form 里 `AppMsgId=<id>`
      返回 ret=0 且 appMsgId 不变，编辑页的 `cdn_235_1_url` 会变成新封面。
      （`sub=create` 即使带 AppMsgId 也会**新建**一篇，别用错。）
    """
    if not (appmsgid and title and content_html):
        return DraftResult(ok=False, step="参数", error="appmsgid/标题/正文不能为空")
    form = build_form(acct, title, content_html, digest, author, cover_url,
                      appmsgid=str(appmsgid))
    return _submit_form(acct, form, sub="update")


_COVER_RE = re.compile(r'"cdn_235_1_url"\s*:\s*"([^"]*)"')


def list_draft_ids(acct: MPAccount, limit: int = 500, timeout: int = 40
                   ) -> tuple[set[str], bool]:
    """列出草稿箱里实际存在的 appmsgid，并告知是否翻到了底。

    用途：合并前筛掉「本地还记得、平台已删除」的候选。这类草稿打开编辑页会
    返回 `系统错误(320003)` 且没有任何可恢复信息（2026-11-30 实测 11 号
    `100000145`、15 号 `100000128`），读快照只能得到「无法加载」；把它当普通
    候选会让该号每天合并失败一次。列表接口不读正文、无副作用。

    ★ 列表接口单页最多 50 条，必须翻页；没翻到底就**无法证明**某篇已删除，
      返回的 `complete=False` 就是在提醒调用方别据此筛稿。`limit` 只防异常
      账号无限翻页。
    """
    out: set[str] = set()
    begin = 0
    page_size = 50
    s = session_from(acct)
    while len(out) < limit:
        count = min(page_size, limit - len(out))
        r = s.get(MP + LIST_URL, params={
            "type": "77", "action": "list", "begin": str(begin), "count": str(count),
            "f": "json", "token": acct.token, "lang": "zh_CN"}, timeout=timeout)
        js = _safe_json(r.text) or {}
        items = (js.get("app_msg_info") or {}).get("item") or []
        before = len(out)
        for it in items:
            mid = str(it.get("app_id") or "")
            if mid:
                out.add(mid)
        if len(items) < page_size:
            return out, True  # 已翻到底
        if len(out) == before:
            return out, False  # 翻页没有新条目，停在原地只会空转
        begin += len(items)
    return out, False  # 到上限仍可能有下一页：不能据此判断缺失


def list_draft_covers(acct: MPAccount, count: int = 200,
                      timeout: int = 40) -> dict[str, str]:
    """列出草稿箱里每篇的封面（`app_id → img_url`，空串=没封面）。

    比逐篇打开编辑页可靠：编辑页对个别坏草稿会返回 320003，而列表接口
    始终能给出 `img_url`。
    ★ 列表接口单页最多 50 条，必须翻页 —— 否则第 51 篇以后永远检查不到。
    """
    out: dict[str, str] = {}
    begin = 0
    page_size = 50
    s = session_from(acct)
    while len(out) < count:
        try:
            r = s.get(MP + LIST_URL, params={
                "type": "77", "action": "list", "begin": str(begin),
                "count": str(min(page_size, count - len(out))),
                "f": "json", "token": acct.token, "lang": "zh_CN"}, timeout=timeout)
            js = _safe_json(r.text) or {}
        except Exception:  # noqa: BLE001
            break
        items = (js.get("app_msg_info") or {}).get("item") or []
        added = 0
        for it in items:
            mid = str(it.get("app_id"))
            if mid and mid not in out:
                out[mid] = it.get("img_url") or ""
                added += 1
        if not items or added == 0 or len(items) < page_size:
            break
        begin += len(items)
    return out


def pick_account_cover(acct: MPAccount, seed: int = 0) -> str:
    """【已停用】从草稿箱里随便挑一张现成封面。

    ★★ 2026-10-28 起因"封面配错"事故停用：它不区分文章，实测把「汽水音乐」
      的封面配给了「手机灰度模式」、把别的号的关注横幅配给了 Win11 镜像。
      封面缺失时请用 `pipeline.cover_pick.make_cover_file()` 按**标题**生成。
      保留函数只为兼容旧脚本，新代码不要调用。
    """
    covers = sorted(v for v in list_draft_covers(acct).values() if v)
    if not covers:
        return ""
    return covers[int(seed) % len(covers)]


def get_draft_item(acct: MPAccount, media_id: str,
                   timeout: int = 40) -> dict | None:
    """按 appmsgid 取草稿的标题/正文/摘要/作者（`operate_appmsg?sub=edit`）。

    用于**库里没有对应成稿记录**的历史草稿：补封面时必须把原文原样带回去，
    否则 `sub=update` 会用空内容覆盖掉它。
    """
    s = session_from(acct)
    try:
        r = s.post(MP + CREATE_URL,
                   params={"t": "ajax-response", "sub": "edit", "type": "77",
                           "token": acct.token, "lang": "zh_CN"},
                   data={"AppMsgId": str(media_id)}, timeout=timeout)
        js = _safe_json(r.text) or {}
    except Exception:  # noqa: BLE001
        return None
    items = js.get("AppMsgItemList") or []
    return items[0] if items else None


def get_draft_cover(acct: MPAccount, media_id: str, timeout: int = 40) -> tuple[str, str]:
    """读单篇草稿封面 URL（编辑页里的 cdn_235_1_url）。返回 (url, error)。"""
    s = session_from(acct)
    try:
        r = s.get(MP + LIST_URL,
                  params={"t": "media/appmsg_edit", "action": "edit", "type": "77",
                          "appmsgid": media_id, "token": acct.token,
                          "lang": "zh_CN"}, timeout=timeout)
    except Exception as e:  # noqa: BLE001
        return "", f"{type(e).__name__}: {e}"
    if len(r.text) < 20000 and "请重新登录" in r.text:
        return "", "登录态失效"
    m = _COVER_RE.search(r.text)
    return (m.group(1) if m else ""), ""


# ---------------- 建草稿: 浏览器兜底 ----------------
def create_draft_browser(acct: MPAccount, title: str, content_html: str,
                         digest: str = "", author: str = "",
                         headless: bool = True, timeout: float = 60) -> DraftResult:
    """用真实浏览器操作编辑器建草稿。

    为什么保留这条路: HTTP 的字段模板是"抄"来的, 微信一改字段就失效;
    浏览器走的是编辑器自己的逻辑, 对字段变化免疫。代价是慢(约 20 秒)。
    """
    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        return DraftResult(ok=False, step="加载playwright", error=f"{e}",
                           hint="pip install playwright && playwright install chromium")
    if not (title and content_html):
        return DraftResult(ok=False, step="参数", error="标题或正文为空")

    saved: dict = {}
    with sync_playwright() as p:
        b = p.chromium.launch(headless=headless)
        ctx = b.new_context(user_agent=UA, viewport={"width": 1500, "height": 950})
        ctx.add_cookies([{"name": k, "value": v, "domain": ".qq.com", "path": "/"}
                         for k, v in acct.cookies.items()])
        pg = ctx.new_page()

        def on_resp(resp):
            if "sub=create" in resp.url and resp.request.method == "POST":
                try:
                    saved.update(resp.json())
                except Exception:
                    pass

        pg.on("response", on_resp)
        try:
            pg.goto(MP + EDITOR_PATH + f"&token={acct.token}&lang=zh_CN",
                    wait_until="domcontentloaded", timeout=60000)
            pg.wait_for_timeout(3000)
            if "action=login" in pg.url:
                b.close()
                return DraftResult(ok=False, step="登录态", error="cookie 失效",
                                   hint=relogin_hint(acct))
            # 标题: 真实键盘输入
            pg.click(SEL_TITLE_EDITOR, timeout=10000)
            pg.wait_for_timeout(250)
            pg.keyboard.insert_text(title)
            # 正文: 合成 paste
            r = pg.evaluate(_PASTE_JS, [SEL_BODY_EDITOR, content_html,
                                        re.sub(r"<[^>]+>", " ", content_html)[:80]])
            if r != "ok":
                b.close()
                return DraftResult(ok=False, step="写正文",
                                   error="找不到正文编辑器(页面改版了)",
                                   hint=f"检查选择器 {SEL_BODY_EDITOR}")
            pg.wait_for_timeout(2200)
            if digest:
                try:
                    pg.fill("#js_description", digest, timeout=3000)
                except Exception:
                    pass
            # 保存前断言, 免得存出空稿/超长标题
            st = pg.evaluate(_READ_JS, [SEL_TITLE_EDITOR, SEL_BODY_EDITOR])
            if st["body_len"] < 50:
                b.close()
                return DraftResult(ok=False, step="写正文",
                                   error=f"编辑器里只有 {st['body_len']} 字, 判定写入失败")
            if len(st["title"]) > 64 or not st["title"]:
                b.close()
                return DraftResult(ok=False, step="写标题",
                                   error=f"标题框 {len(st['title'])} 字, 不合法")
            btn = pg.query_selector(SEL_SAVE_BTN) or pg.query_selector("#js_submit")
            if btn is None:
                b.close()
                return DraftResult(ok=False, step="保存按钮",
                                   error="找不到『保存为草稿』按钮")
            btn.click()
            # 保存是异步的; 等响应或成功提示出现
            for _ in range(int(timeout)):
                if saved.get("base_resp", {}).get("ret") == 0:
                    break
                pg.wait_for_timeout(1000)
        except Exception as e:
            try:
                pg.screenshot(path=f"logs/mp_draft_fail_{int(time.time())}.png")
            except Exception:
                pass
            b.close()
            return DraftResult(ok=False, step="浏览器操作",
                               error=f"{type(e).__name__}: {e}",
                               hint="截图已存 logs/mp_draft_fail_*.png")
        b.close()

    ret = (saved.get("base_resp") or {}).get("ret")
    aid = saved.get("appMsgId") or saved.get("appmsgid") or ""
    if ret == 0 and aid:
        return DraftResult(ok=True, media_id=str(aid), step="成功(browser)",
                           via="browser")
    return DraftResult(ok=False, step="浏览器保存",
                       error=_err_text(ret) if ret is not None else "未收到保存响应",
                       raw=json.dumps(saved, ensure_ascii=False)[:300])


# ---------------- 建草稿: 对外入口 ----------------
def _draft_cover_state(acct: MPAccount, media_id: str,
                       wait: float = 0.0) -> bool | None:
    """草稿封面是否真的落上了。None = 读不到（接口异常，不能据此判失败）。"""
    url, err = get_draft_cover(acct, media_id, timeout=25)
    if err:
        return None
    if url:
        return True
    if wait:
        # 刚建/刚更新完时编辑页可能还没刷新，给服务端一点时间再判空
        time.sleep(wait)
        url, err = get_draft_cover(acct, media_id, timeout=25)
        if err:
            return None
        return bool(url)
    return False


def _ensure_cover_after_create(acct: MPAccount, media_id: str, title: str,
                               html: str, digest: str, author: str,
                               cover_url: str, from_browser: bool = False
                               ) -> tuple[bool, str]:
    """建稿后确认封面真的落上；浏览器兜底路线必须补写封面。

    ★ 2026-10-27 实测的根因：
      HTTP 建稿失败会退到浏览器，而 `create_draft_browser` 只填标题/正文，
      **cover_url 在函数签名里都没有** —— 草稿建成功了、日志也写"已投草稿"，
      打开草稿箱却是一块灰。问题不是没有封面源，而是兜底路径把封面丢了。
      （实测受影响：草稿 100000163 / 100000147）

    这里用已经验证过的 `update_draft_http` 回写一次，再用编辑页的
    `cdn_235_1_url` 复查。
    ★ 不再用"借同号草稿箱任意封面"兜底：实测会把完全无关的封面配到稿子上
      （汽水音乐 → 手机灰度模式；设计号关注横幅 → Win11 镜像）。补不上就
      如实返回失败，由调用方按标题重新生成，而不是随便抓一张。
    返回 (是否确认有封面, 说明)。无法读取时按"不确定"处理，不误报失败。
    """
    if not cover_url:
        return True, ""

    def _write(url: str) -> bool:
        r = update_draft_http(acct, media_id, title, html, digest=digest,
                              author=author, cover_url=url)
        if not r.ok:
            _log(f"  ! 草稿 {media_id} 补封面失败: {r.step} {r.error}")
        return r.ok

    if from_browser:
        # 浏览器路线一定没带封面 → 无条件补写，不需要先读一次
        _write(cover_url)
    else:
        # HTTP 路线理论上已经带上封面；只有确认读不到时才回写
        state = _draft_cover_state(acct, media_id, wait=1.0)
        if state is not False:
            return True, ""
        _write(cover_url)

    state = _draft_cover_state(acct, media_id, wait=1.2)
    if state is not False:
        return True, ""

    return False, "封面补写后仍为空，请人工检查"


def create_draft(acct: MPAccount, title: str, content_html: str,
                 digest: str = "", author: str = "", cover_url: str = "",
                 allow_browser: bool = True) -> DraftResult:
    """把一篇 HTML 存成草稿。**只建草稿, 绝不群发。**

    先走 HTTP(快), 失败自动切浏览器(稳)。全失败时把两条路的错误都带回,
    便于判断是"登录态问题"还是"接口字段又变了"。
    """
    # 先做零成本校验, 再碰网络 —— 空稿/超长标题不该浪费一次探测请求
    if not (title and content_html):
        return DraftResult(ok=False, step="参数", error="标题或正文为空")
    if len(title) > 64:
        return DraftResult(ok=False, step="参数",
                           error=f"标题 {len(title)} 字 > 微信上限 64 字")

    dead = _check_alive(acct)
    if dead:
        return DraftResult(ok=False, step="登录态", error=dead, hint=relogin_hint(acct))

    warn = _precheck(title, digest)

    r = create_draft_http(acct, title, content_html, digest, author, cover_url)
    if r.ok:
        if cover_url:
            ok, why = _ensure_cover_after_create(
                acct, r.media_id, title, content_html, digest, author, cover_url)
            if not ok:
                _log(f"  ! 草稿 {r.media_id} 已建成功，但封面缺失: {why}")
        return r
    tried = [f"http: {r.step} {r.error}"]
    if not allow_browser:
        return DraftResult(ok=False, step="http 失败", error="; ".join(tried),
                           hint=r.hint, raw=r.raw)
    rb = create_draft_browser(acct, title, content_html, digest, author)
    if rb.ok:
        # ★ 浏览器路线不认 cover_url，必须在这里补；否则「HTTP 失败一次 →
        #   草稿就没封面」，日志还一切正常。
        if cover_url:
            ok, why = _ensure_cover_after_create(
                acct, rb.media_id, title, content_html, digest, author, cover_url,
                from_browser=True)
            if not ok:
                _log(f"  ! 草稿 {rb.media_id} 已建成功，但封面缺失: {why}")
        return rb
    tried.append(f"browser: {rb.step} {rb.error}")
    _dump_debug(acct, "create_draft", "\n".join(tried))
    return DraftResult(ok=False, step="两条路都失败", error="; ".join(tried),
                       hint=(("注意: " + warn + " ") if warn else "")
                            + "先确认登录态有效; 若 http 报 200002/200040 说明字段模板过期,"
                              "重跑 tools/capture_save.py --go + tools/gen_create_fields.py",
                       raw="\n".join(tried))


# ---------------- 草稿箱 ----------------
def _precheck(title: str, digest: str) -> str:
    """本地前置检查 —— 把必然被拒的错误拦在发请求之前。"""
    msgs = []
    if len(title) > 64:
        msgs.append(f"标题 {len(title)} 字 > 64, 微信会拒")
    if len(digest) > 120:
        msgs.append(f"摘要 {len(digest)} 字 > 120, 微信会截断")
    return "; ".join(msgs)


def list_drafts(acct: MPAccount, count: int = 10, kind: int = 77) -> DraftResult:
    """读草稿箱前几条(用于确认草稿真的进去了)。

    端点与参数是从编辑器前端 JS 抄的: /cgi-bin/appmsg?type=77&action=list&f=json
    ★ 之前写成 t=media/list 会返回一整页 HTML, 解析直接失败。
    """
    dead = _check_alive(acct)
    if dead:
        return DraftResult(ok=False, step="登录态", error=dead, hint=relogin_hint(acct))
    s = session_from(acct)
    try:
        r = s.get(MP + LIST_URL,
                  params={"type": str(kind), "action": "list", "begin": "0",
                          "count": str(count), "f": "json",
                          "token": acct.token, "lang": "zh_CN"}, timeout=25)
    except Exception as e:
        return DraftResult(ok=False, step="请求", error=f"{type(e).__name__}: {e}")
    if "action=login" in r.text[:3000]:
        return DraftResult(ok=False, step="登录态", error="cookie 失效",
                           hint=relogin_hint(acct))
    js = _safe_json(r.text)
    if js is None:
        return DraftResult(ok=False, step="解析", error="响应不是 json", raw=r.text[:300])
    items = (js.get("app_msg_info") or {}).get("item") or []
    payload = [{"title": it.get("title", ""),
                "appmsgid": str(it.get("appmsgid") or it.get("app_id") or ""),
                "update_time": it.get("update_time", 0)} for it in items[:count]]
    return DraftResult(ok=True, media_id=json.dumps(payload, ensure_ascii=False),
                       raw=r.text[:200])


def list_all_drafts(acct: MPAccount, max_count: int = 300,
                    page: int = 20) -> DraftResult:
    """翻页读完整个草稿箱, 返回 DraftResult(media_id=json 串)。

    为什么需要翻页: `list_drafts` 只取前 N 条, 而号B 后台实测 **132 篇**。
    只读第一页会让"回填登记"漏掉大部分历史稿 —— 漏掉的正是最该防重复的那些。

    单页失败就停(不要拿半份清单去改成"没投过"), 但已拿到的照常返回,
    并在 media_id 里原样给出, 由调用方决定是否使用。
    """
    dead = _check_alive(acct)
    if dead:
        return DraftResult(ok=False, step="登录态", error=dead, hint=relogin_hint(acct))
    s = session_from(acct)
    out: list[dict] = []
    begin = 0
    while len(out) < max_count:
        try:
            r = s.get(MP + LIST_URL,
                      params={"type": "77", "action": "list", "begin": str(begin),
                              "count": str(page), "f": "json",
                              "token": acct.token, "lang": "zh_CN"}, timeout=30)
        except Exception as e:  # noqa: BLE001
            return DraftResult(ok=False, step="请求", error=f"{type(e).__name__}: {e}",
                               media_id=json.dumps(out, ensure_ascii=False))
        if "action=login" in r.text[:3000]:
            return DraftResult(ok=False, step="登录态", error="cookie 失效",
                               hint=relogin_hint(acct),
                               media_id=json.dumps(out, ensure_ascii=False))
        js = _safe_json(r.text)
        if js is None:
            return DraftResult(ok=False, step="解析", error="响应不是 json",
                               raw=r.text[:300],
                               media_id=json.dumps(out, ensure_ascii=False))
        items = (js.get("app_msg_info") or {}).get("item") or []
        if not items:
            break
        for it in items:
            out.append({"title": it.get("title", ""),
                        "appmsgid": str(it.get("appmsgid") or it.get("app_id") or ""),
                        "update_time": it.get("update_time", 0)})
        if len(items) < page:
            break
        begin += page
    return DraftResult(ok=True, media_id=json.dumps(out[:max_count], ensure_ascii=False))


def draft_stats(acct: MPAccount) -> dict:
    """读该号后台的真实计数: 草稿 / 图片素材 / 已群发。

    ★ 为什么需要: `wechat_draft.draft_box_size()` 走的是**官方 API**, 只对配了
      AppSecret 的号有效。走 mp 后台的号在 `main.py check` 里一直是空白 + 一句
      "上限 100 条", 而实测号B 草稿箱已经 132 条 —— 那个 100 是官方 API 的口径,
      套到后台路上就是错的数字, 会让人误判"快满了要清理"。

    端点 /cgi-bin/filepage?type=2 的 page_info.file_cnt 里带全部计数,
    一次请求拿到, 不额外花钱。
    失败返回 {} (调用方显示 "?"), 不抛。
    """
    dead = _check_alive(acct)
    if dead:
        return {"ok": False, "error": dead}
    # ★ 建 session 也要包在 try 里: cookie 结构不对时 session_from 会抛,
    #   而这是体检命令调用的函数, 一个号读失败不能中断整场体检。
    try:
        s = session_from(acct)
        r = s.get(MP + "/cgi-bin/filepage",
                  params={"type": "2", "begin": "0", "count": "1", "f": "json",
                          "token": acct.token, "lang": "zh_CN"}, timeout=25)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    js = _safe_json(r.text)
    if js is None:
        return {"ok": False, "error": "响应不是 json", "raw": r.text[:200]}
    fc = ((js.get("page_info") or {}).get("file_cnt") or {})
    if not fc:
        return {"ok": False, "error": "没有 file_cnt 字段"}
    return {
        "ok": True,
        "draft": int(fc.get("draft_count") or 0),
        "draft_raw": int(fc.get("raw_draft_count") or 0),
        "sent": int(fc.get("app_msg_sent_cnt") or 0),
        "img": int(fc.get("img_cnt") or 0),
        "app": int(fc.get("app_msg_cnt") or 0),
    }


def delete_draft(acct: MPAccount, media_id: str) -> DraftResult:
    """删草稿。端点抄自编辑器 JS: operate_appmsg?sub=del&t=ajax-response, 字段 AppMsgId。"""
    s = session_from(acct)
    try:
        r = s.post(MP + CREATE_URL,
                   params={"sub": "del", "t": "ajax-response",
                           "token": acct.token, "lang": "zh_CN"},
                   data={"AppMsgId": media_id}, timeout=25)
    except Exception as e:
        return DraftResult(ok=False, step="请求", error=f"{type(e).__name__}: {e}")
    js = _safe_json(r.text)
    ret = ((js or {}).get("base_resp") or {}).get("ret", (js or {}).get("ret"))
    if str(ret) == "0":
        return DraftResult(ok=True, media_id=media_id, raw=r.text[:200])
    return DraftResult(ok=False, step="接口返回", error=_err_text(ret),
                       raw=r.text[:300], hint=_ret_hint(ret))


def get_draft(acct: MPAccount, media_id: str) -> DraftResult:
    """按 appmsgid 读草稿详情(标题/摘要)。用于建完自检。"""
    s = session_from(acct)
    try:
        r = s.get(MP + LIST_URL,
                  params={"t": "media/appmsg_edit", "action": "edit", "type": "77",
                          "appmsgid": media_id, "token": acct.token,
                          "lang": "zh_CN"}, timeout=40)
    except Exception as e:
        return DraftResult(ok=False, step="请求", error=f"{type(e).__name__}: {e}")
    if "action=login" in r.url:
        return DraftResult(ok=False, step="登录态", error="cookie 失效",
                           hint=relogin_hint(acct))
    return DraftResult(ok=True, media_id=media_id, raw=r.text[:200])


UPLOAD_CDN_URL = "/cgi-bin/uploadimg2cdn"


def upload_cdn_image(acct: MPAccount, img: bytes, filename: str = "img.jpg",
                     timeout: int = 60) -> DraftResult:
    """把本地图片传到微信 CDN，返回可直接用于正文/封面的外链。

    ★ 2026-10-26 实测打通：新版编辑器用的是
      `POST /cgi-bin/uploadimg2cdn?t=ajax-editor-upload-img&lang=zh_CN&token=..`
      multipart 字段名 `upfile`，返回 `{"errcode":0,"url":"https://mmbiz.qlogo.cn/..."}`。
      老的 `uploadimg2img` 已经 404，别再用了。
    ★ 这条路走通后，cookie 路线也能上传**本地生成/裁剪过的图**（去水印、2.35:1 封面）。
    """
    if not img:
        return DraftResult(ok=False, step="参数", error="图片内容为空")
    mime = "image/png" if filename.lower().endswith(".png") else "image/jpeg"
    s = session_from(acct)
    try:
        r = s.post(MP + UPLOAD_CDN_URL,
                   params={"t": "ajax-editor-upload-img", "lang": "zh_CN",
                           "token": acct.token},
                   files={"upfile": (filename, img, mime)},
                   timeout=timeout,
                   headers={"Referer": MP + "/cgi-bin/appmsg?t=media/appmsg_edit_v2&action=edit&isNew=1&type=10",
                            "X-Requested-With": "XMLHttpRequest"})
    except Exception as e:  # noqa: BLE001
        return DraftResult(ok=False, step="网络", error=f"{type(e).__name__}: {e}")
    if r.status_code != 200:
        return DraftResult(ok=False, step="HTTP", error=f"HTTP {r.status_code}",
                           raw=r.text[:300])
    js = _safe_json(r.text) or {}
    ret = (js.get("base_resp") or {}).get("ret")
    url = str(js.get("url") or "")
    if ret in (0, None) and js.get("errcode") in (0, None) and url.startswith(("http://", "https://")):
        return DraftResult(ok=True, media_id=url, step="成功(uploadimg2cdn)",
                           via="http", raw=r.text[:300])
    return DraftResult(ok=False, step="接口返回",
                       error=f"ret={ret} errcode={js.get('errcode')}",
                       raw=r.text[:300])


def upload_image(acct: MPAccount, img: bytes, filename: str = "img.png") -> DraftResult:
    """把正文图传到微信图床, 拿到微信 CDN 的 url。

    ★★ 2026-10-22 实测: **这条路已经不通了**, 别再拿它当可用能力。
       `/cgi-bin/uploadimg2img` 现在直接 **404**, 调它只会得到"响应不是 json"
       (那是 404 的 HTML 错误页, 不是接口返回)。

    现在能用的只有 `/cgi-bin/filetransfer?action=upload_material`, 但它返回的是
    **素材库 file_id**(形如 100000858), 不是 CDN 地址; 而反查地址的
    `/cgi-bin/filepage` 在号B 上 `file_item` 恒为空 ⇒ 拿不到 url。

    ⇒ 结论: **走 mp 后台无法把本地图片变成正文图/封面**。需要的号只能上官方 API
      (`wechat_draft` 的 `media/uploadimg` 认本地文件)。详见
      `doc/mp后台接口备忘.md` 的"正文图/封面上传"一节。

    保留这个函数是为了: ① 微信哪天恢复端点, 这里自动又能用; ② 统一"失败"的
    返回形态, 调用方不必区分。**调用方必须能优雅降级**(dispatch 的做法是:
    传不上去就把 <img> 从正文里删掉, 不留裂图)。
    """
    dead = _check_alive(acct)
    if dead:
        return DraftResult(ok=False, step="登录态", error=dead, hint=relogin_hint(acct))
    s = session_from(acct)
    try:
        r = s.post(MP + "/cgi-bin/uploadimg2img",
                   params={"t": "ajax-response", "token": acct.token, "lang": "zh_CN"},
                   files={"file": (filename, img, "image/png")},
                   data={"imgcount": 1}, timeout=60)
    except Exception as e:
        return DraftResult(ok=False, step="请求", error=f"{type(e).__name__}: {e}")
    if r.status_code == 404:
        return DraftResult(
            ok=False, step="端点下线",
            error="/cgi-bin/uploadimg2img 已 404(微信改过接口)",
            hint="mp 后台无法传图, 带图稿请走官方 API(AppSecret)",
            raw=r.text[:200])
    js = _safe_json(r.text)
    if js is None:
        return DraftResult(ok=False, step="解析", error="响应不是 json", raw=r.text[:300])
    ret = js.get("base_resp", {}).get("ret")
    if ret == 0:
        url = js.get("url") or (js.get("img_url") or "")
        return DraftResult(ok=True, media_id=url, raw=r.text[:300])
    return DraftResult(ok=False, step="接口返回", error=_err_text(ret),
                       raw=r.text[:300], hint=_ret_hint(ret))


# ---------------- 工具 ----------------
def _safe_json(text: str) -> Any:
    try:
        return json.loads(text)
    except Exception:
        # 微信有时会给 "JSON.parse(...)" 包装
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                return None
        return None


def _err_text(ret) -> str:
    return _RET_TEXT.get(ret, f"ret={ret}")


def _ret_hint(ret) -> str:
    return _RET_HINT.get(ret, "")


def _dump_debug(acct: MPAccount, tag: str, raw: str) -> None:
    """把失败时的原始响应留档, 排错时直接看这个文件。"""
    if not raw:
        return
    try:
        from core.log import log
        d = os.path.join(os.getcwd(), "logs")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, f"mp_debug_{tag}_{int(time.time())}.txt")
        with open(p, "w", encoding="utf-8") as f:
            f.write(f"account={acct.name} bizuin={acct.bizuin} "
                    f"token={acct.token[:6]}...\n\n{raw}")
        log(f"  [mp_debug] 原始响应已留档: {p}")
    except Exception:
        pass


# 登录态已死的错误码 —— 遇到这些换方案/换字段都没用, 直接提示重扫
_DEAD_RETS = (-6, 412, 200003, 45166)

_RET_TEXT = {
    0: "成功",
    -6: "cookie 已过期/未登录",
    412: "token 错误或已过期",
    200003: "登录态失效(invalid session)",
    45166: "会话已过期, 需重新登录",
    200002: "参数错误(字段没被服务端收到, 首查是否为 multipart)",
    200040: "参数校验失败(字段组合与当前版本不匹配)",
    200013: "参数错误",
    640002: "内容涉及违规, 被接口拒绝",
    -8: "被限流, 稍后重试",
    800003: "封面发生错误, 需重新上传封面后再保存",
    -10196: "请手动保存草稿后再重试",
    53505: "内容命中审核, 请手动保存",
}

_RET_HINT = {
    -6: "cookie 过期, 重新扫码: python main.py mplogin",
    412: "token 失效, 重新登录即可",
    200003: "重新扫码: python main.py mplogin",
    45166: "重新扫码: python main.py mplogin",
    200002: "确认请求是 multipart/form-data; 若已是, 说明字段模板过期, 重跑抓包工具",
    200040: "字段模板与当前微信版本不匹配, 重跑 tools/capture_save.py --go 再生成",
    640002: "正文里有敏感内容(外链/二维码/诱导词), 检查后再投",
    -8: "微信侧限流, 等几分钟再试",
    800003: "封面错误: 先不传 cover_url 试试, 或重新上传封面",
}
