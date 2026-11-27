"""把草稿箱里的一篇稿子**发表**或**群发**出去（真实点击微信后台按钮）。

★★ 这是整个项目里唯一允许"发出去"的地方 ★★
    在此之前，全项目的硬约束是"只投草稿，绝不群发"（doc/API.md、
    publishers/wechat_draft.py、server/main.py 的 description、tests 里的源码断言）。
    自动发表是**主动放开**这道闸门，所以本模块按"能力新增、默认关闭"设计：

      1. `WX_ALLOW_FREEPUBLISH=0`（默认）时本模块**直接拒绝**，连浏览器都不开；
      2. 群发再多一把钥匙 `PUBLISH_ALLOW_MASS=1`，且每条定时还要 `confirm_mass`；
      3. 每次动作只做一次，点过提交（`clicked`）就绝不自动重试。

★ 为什么另起文件、不改 mp_draft.py:
    `tests/test_mp_draft.py::test_no_publish_endpoint_anywhere` 断言 mp_draft.py
    里不得出现 freepublish / masssend / sendall —— 那条断言是有意保留的安全护栏，
    新能力放在独立文件里，旧护栏继续有效。

★ 判定只有三态，且"不确定"一律当不确定处理:
    sent    = 收到 ret=0 或明确成功提示                      → 不重试
    failed  = 未点击就失败，或点击后收到明确错误码            → 仅未点击可重试
    unknown = 点过提交但拿不到明确结果（超时/断网/看不懂）    → **永不重试**，
              转人工核对（草稿箱/已发表列表里有没有它）
"""
from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from config.settings import settings
from core.log import log as _log
from publishers import mp_draft, mp_store
from publishers.mp_session import (
    MP,
    MPAccount,
    browser_profile,
    chromium_proxy,
    profile_init_script,
    relogin_hint,
    session_from,
)

MODE_PUBLISH = "publish"   # 发表: 进推荐流, 不推粉丝, 不占群发额度
MODE_MASS = "mass"         # 群发: 推全部粉丝, 订阅号每月 4 次
MODES = (MODE_PUBLISH, MODE_MASS)

#: 编辑器里的两个真实提交按钮(证据: logs/appmsg_edit_v2_gray_fe.js)
SEL_PUBLISH = "#js_publish_freely"
SEL_SEND = "#js_send"
#: 发表按钮候选（2026-11-27 真机实测：新版编辑器 #js_publish_freely 已消失，
#: 「发表」= #js_send 内层 `<button class="mass_send">`（文案=发表）。
#: 逐个试，第一个可见的生效；旧 selector 保留兜底兼容灰度。
PUBLISH_SELECTORS = (SEL_PUBLISH, "#js_send button.mass_send", SEL_SEND)
SEL_TITLE = ".title-editor__input .ProseMirror"
SEL_BODY = ".rich_media_content .ProseMirror"

EDITOR = "/cgi-bin/appmsg?t=media/appmsg_edit&action=edit&type=77&isMul=0"

#: 确认弹窗里允许点的按钮文案 —— 只认这几个词，其它一律不点
CONFIRM_WORDS = ("确定", "确认", "继续", "发表", "群发", "发送")
#: 这些弹窗出现说明有前置条件没满足（完善资料/法务自检/协议/额度），一律停下
BLOCK_WORDS = ("完善", "头像", "昵称", "协议", "法务", "额度", "次数已用完",
               "实名", "绑定", "风险", "违规")

#: 抓包关注端点：预检 / 群发提交 / 发表提交
_WATCH = ("/cgi-bin/masssend", "/cgi-bin/appmsgpublish", "freepublish")
#: 明确表示成功的页面文案
_OK_TEXT = ("发表成功", "群发成功", "已发表", "发送成功", "已群发")

#: 已知错误码（与 mp_draft 保持同一份口径，不另写一套）
_KNOWN_ERR_RETS = frozenset(mp_draft._RET_TEXT) - {0}

#: 只读探针：按钮可见性 + 弹窗 + 标题/正文状态（不做任何点击）
_PROBE_JS = """
() => {
  const vis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4) return false;
    const st = getComputedStyle(el);
    return st.display !== 'none' && st.visibility !== 'hidden' && st.opacity !== '0';
  };
  const btn = (sel) => {
    const el = document.querySelector(sel);
    if (!el) return {exists: false, visible: false, disabled: false, text: ''};
    return {exists: true, visible: vis(el), disabled: !!el.disabled,
            text: (el.innerText || el.value || '').trim().slice(0, 40)};
  };
  const dlgSel = '.weui-desktop-dialog, .weui-desktop-dialog__wrp, .weui-dialog, ' +
                 '[role="dialog"], .dialog, .modal';
  const dialogs = [];
  for (const el of document.querySelectorAll(dlgSel)) {
    if (!vis(el)) continue;
    const txt = (el.innerText || '').replace(/\\s+/g, ' ').trim();
    if (!txt) continue;
    dialogs.push(txt.slice(0, 300));
  }
  const t = document.querySelector('.title-editor__input .ProseMirror');
  const b = document.querySelector('.rich_media_content .ProseMirror');
  return {
    url: location.href,
    publish: btn('#js_publish_freely'),
    publish2: btn('#js_send button.mass_send'),
    send: btn('#js_send'),
    title: t ? t.innerText.trim() : '',
    body_len: b ? b.innerText.trim().length : 0,
    dialogs: dialogs,
    body_text: (document.body ? document.body.innerText : '').slice(0, 4000),
  };
}
"""

#: 在可见弹窗里找一个白名单按钮并点它（最多点一次）。返回结构化结果。
_CLICK_CONFIRM_JS = """
([confirmWords, blockWords]) => {
  const vis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4) return false;
    const st = getComputedStyle(el);
    return st.display !== 'none' && st.visibility !== 'hidden' && st.opacity !== '0';
  };
  const dlgSel = '.weui-desktop-dialog, .weui-desktop-dialog__wrp, .weui-dialog, ' +
                 '[role="dialog"], .dialog, .modal';
  let target = null;
  const all = [];
  for (const el of document.querySelectorAll(dlgSel)) {
    if (!vis(el)) continue;
    const txt = (el.innerText || '').replace(/\\s+/g, ' ').trim();
    if (!txt) continue;
    all.push(txt.slice(0, 300));
    if (!target) target = el;
  }
  if (!target) return {found: false, dialogs: all};
  const txt = (target.innerText || '').replace(/\\s+/g, ' ').trim();
  const blocked = blockWords.find((w) => txt.includes(w));
  if (blocked) {
    return {found: true, clicked: false, reason: 'blocked:' + blocked,
            text: txt.slice(0, 300), dialogs: all};
  }
  const btns = [...target.querySelectorAll(
    'button, a.weui-desktop-btn, .weui-desktop-btn, input[type="button"]'
  )].filter(vis);
  const label = (b) => (b.innerText || b.value || '').trim();
  const labels = btns.map(label).slice(0, 10);
  const hit = btns.find((b) => confirmWords.includes(label(b)))
           || btns.find((b) => confirmWords.some((w) => label(b).includes(w)));
  if (!hit) {
    return {found: true, clicked: false, reason: 'no-confirm',
            text: txt.slice(0, 300), buttons: labels, dialogs: all};
  }
  hit.click();
  return {found: true, clicked: true, text: txt.slice(0, 300),
          button: label(hit).slice(0, 20), dialogs: all};
}
"""


#: 创作来源声明窗 —— 点发表后可能出现的前置弹窗（2026-11-27 真机实测）：
#:   「若你发表的内容涉及国内外时事…需对创作来源进行声明…」按钮 [无需声明并发表|去声明]
#: 用户决策（2026-11-27）：**一律选「无需声明」**。只在弹窗文本含「创作来源」时点，
#: 绝不盲点含「发表」字样的按钮 —— 万一哪道窗点了就直接发出去，就炸了。
_DECLINE_JS = """
() => {
  const vis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4) return false;
    const st = getComputedStyle(el);
    return st.display !== 'none' && st.visibility !== 'hidden' && st.opacity !== '0';
  };
  const dlgSel = '.weui-desktop-dialog, .weui-desktop-dialog__wrp, .weui-dialog, ' +
                 '[role="dialog"], .dialog, .modal, .weui-mask-wrp, .weui-desktop-dialog__wrp';
  for (const el of document.querySelectorAll(dlgSel)) {
    if (!vis(el)) continue;
    const txt = (el.innerText || '').replace(/\\s+/g, ' ').trim();
    if (!txt.includes('创作来源')) continue;
    const btns = [...el.querySelectorAll(
      'button, a.weui-desktop-btn, .weui-desktop-btn, input[type="button"]')].filter(vis);
    const hit = btns.find((b) => /无需声明并发表/.test((b.innerText || '').trim()));
    if (hit) {
      hit.click();
      return {clicked: true, text: txt.slice(0, 200)};
    }
    return {clicked: false, reason: 'declare-dialog-no-btn', text: txt.slice(0, 200)};
  }
  return {clicked: false, reason: 'no-declare-dialog'};
}
"""


#: 编辑器功能引导弹窗（如「路线指南」新功能引导，2026-11-27 号2 实测挡住发表
#: 按钮点击 30s 超时）。只点这些纯"关闭"词的按钮 —— 词表绝不含「发表/群发」。
_GUIDE_CLOSE_JS = """
() => {
  const vis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4) return false;
    const st = getComputedStyle(el);
    return st.display !== 'none' && st.visibility !== 'hidden' && st.opacity !== '0';
  };
  const words = ['我知道了', '知道了', '不再提示', '下次再说', '跳过', '关闭'];
  const dlgSel = '.weui-desktop-dialog, .weui-desktop-dialog__wrp, .weui-dialog, ' +
                 '[role="dialog"], .dialog, .modal, .education-dialog';
  for (const el of document.querySelectorAll(dlgSel)) {
    if (!vis(el)) continue;
    const txt = (el.innerText || '').replace(/\\s+/g, ' ').trim();
    if (!txt || /群发|发表通知/.test(txt)) continue;   // 确认窗绝不能误关
    const btns = [...el.querySelectorAll(
      'button, a.weui-desktop-btn, .weui-desktop-btn, input[type="button"]')].filter(vis);
    const hit = btns.find((b) => {
      const t = (b.innerText || '').trim();
      return words.some((w) => t === w);
    }) || el.querySelector('.weui-desktop-dialog__close, .weui-desktop-icon-close');
    if (hit) {
      hit.click();
      return {closed: true, text: txt.slice(0, 120)};
    }
  }
  return {closed: false};
}
"""


#: 微信验证扫码窗 —— 发表/定时发表的最后一步（2026-11-27 真机实锤）：
#:   「微信验证」+ 二维码 + 「扫码后，请联系管理员进行验证」。
#: 平台风控：必须管理员/运营者手机扫码，自动流程到此为止。只识别，不点任何东西。
_SCAN_JS = """
() => {
  const vis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4) return false;
    const st = getComputedStyle(el);
    return st.display !== 'none' && st.visibility !== 'hidden' && st.opacity !== '0';
  };
  const sels = '.weui-desktop-dialog, .weui-desktop-dialog__wrp, .weui-dialog, ' +
               '[role="dialog"], .dialog, .modal, .weui-mask-wrp, [class*="verify"], ' +
               '[class*="qrcode"], [class*="safe"]';
  for (const el of document.querySelectorAll(sels)) {
    if (!vis(el)) continue;
    const txt = (el.innerText || '').replace(/\\s+/g, ' ').trim();
    if (!txt) continue;
    const isScan = txt.includes('微信验证')
      || (txt.includes('扫码') && txt.includes('验证'))
      || (txt.includes('管理员') && txt.includes('验证'));
    if (!isScan) continue;
    const qr = el.querySelector('img[src*="qrcode"], img[src*="safeqr"], canvas');
    return {need_scan: true, has_qr: !!qr,
            qr_src: qr && qr.tagName === 'IMG' ? String(qr.src).slice(0, 200) : '',
            text: txt.slice(0, 200)};
  }
  return {need_scan: false};
}
"""


#: 「群发通知」勾选 —— 位于点发表后弹出的确认窗里（2026-11-27 真机实锤）：
#:   控件是 `label.weui-desktop-switch`，邻近文案「群发通知」，
#:   同窗还有「分组通知」「定时发表」开关与「今天还有N次通知次数」。
#: 找不到**绝不阻断发表**（发表主按钮已经点了，通知只是附加项）。
_NOTIFY_WORDS = ("群发通知", "通知粉丝", "推送通知", "发送通知")
_NOTIFY_JS = """
(words) => {
  const vis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const st = getComputedStyle(el);
    return st.display !== 'none' && st.visibility !== 'hidden' && st.opacity !== '0';
  };
  const dlgSel = '.weui-desktop-dialog, .weui-desktop-dialog__wrp, .weui-dialog, ' +
                 '[role="dialog"], .dialog, .modal';
  const scope = [...document.querySelectorAll(dlgSel)].filter(vis);
  const roots = scope.length ? scope : [document];
  // 通知是每日限额(窗里写「今天还有N次通知次数」)：0 次时不点, 交给 hint
  const quotaTxt = scope.map((d) => d.innerText || '').join(' ');
  const quotaM = quotaTxt.match(/还有\\s*(\\d+)\\s*次/);
  const quotaLeft = quotaM ? Number(quotaM[1]) : null;
  const nearText = (el) => {
    let p = el;
    for (let i = 0; i < 4 && p; i++, p = p.parentElement) {
      const t = (p.innerText || '').replace(/\\s+/g, ' ').trim();
      if (t) return t.slice(0, 120);
    }
    return '';
  };
  const cands = [];
  for (const root of roots) {
    for (const el of root.querySelectorAll(
        'input[type="checkbox"], input[type="radio"], ' +
        '.weui-desktop-switch, [role="switch"], [role="checkbox"]')) {
      if (!vis(el)) continue;
      cands.push({el: el, txt: nearText(el)});
    }
  }
  const labels = cands.map((c) => c.txt).slice(0, 10);
  const isOn = (el) => (el.tagName === 'INPUT')
    ? !!el.checked
    : (el.getAttribute('aria-checked') === 'true'
       || el.classList.contains('weui-desktop-switch__checked'));
  for (const w of words) {
    for (const c of cands) {
      if (!c.txt.includes(w)) continue;
      if (quotaLeft === 0) {
        return {found: true, word: w, quota_left: 0, checked_before: false,
                checked_after: false, clicked: false, text: c.txt, labels: labels};
      }
      const el = c.el;
      if (isOn(el)) {
        return {found: true, word: w, quota_left: quotaLeft,
                checked_before: true,
                checked_after: true, clicked: false, text: c.txt, labels: labels};
      }
      const hit = (el.tagName === 'INPUT')
        ? (el.closest('label') || el)
        : (el.querySelector('[role="switch"], input') || el);
      try { hit.click(); } catch (e) {}
      return {found: true, word: w, quota_left: quotaLeft,
              checked_before: false,
              checked_after: isOn(el), clicked: true, text: c.txt, labels: labels};
    }
  }
  return {found: false, quota_left: quotaLeft, labels: labels};
}
"""


@dataclass
class PublishResult:
    ok: bool = False
    verdict: str = ""            # sent / failed / unknown / blocked / dry_run
    step: str = ""               # 闸门/草稿核对/打开编辑器/标题核对/预检/点击/确认弹窗/结果判定
    error: str = ""
    hint: str = ""
    raw: str = ""
    mode: str = ""
    appmsgid: str = ""
    account_id: int = 0
    account_name: str = ""
    clicked: bool = False        # 已执行过可能触发提交的动作 —— True 就绝不自动重试
    retryable: bool = False
    requests: list = field(default_factory=list)   # 抓到的提交请求(留档/未来改纯 HTTP)
    dialogs: list = field(default_factory=list)

    def __bool__(self) -> bool:
        return self.ok


def _res(**kw) -> PublishResult:
    return PublishResult(**kw)


def _blocked(step: str, error: str, acct: MPAccount | None = None,
             mode: str = "", appmsgid: str = "", hint: str = "") -> PublishResult:
    return PublishResult(
        ok=False, verdict="blocked", step=step, error=error, hint=hint,
        mode=mode, appmsgid=str(appmsgid or ""),
        account_id=int(getattr(acct, "id", 0) or 0),
        account_name=getattr(acct, "name", "") or "",
        retryable=False,
    )


# ---------------------------------------------------------------- 判定
def _ret_of(body: str) -> object | None:
    """从响应体里捞 ret / errcode。拿不到返回 None（= 看不懂）。"""
    js = mp_draft._safe_json(body or "")
    if not isinstance(js, dict):
        return None
    base = js.get("base_resp")
    if isinstance(base, dict) and base.get("ret") is not None:
        return base.get("ret")
    for key in ("ret", "errcode", "errCode"):
        if js.get(key) is not None:
            return js.get(key)
    return None


def _is_for_check(url: str) -> bool:
    """预检响应不能被当成提交结果 —— 它 ret=0 只代表"可以发"，不是"已发"。"""
    return "for_check=1" in (url or "") or "for_check%3D1" in (url or "")


def _is_result_query(url: str) -> bool:
    """「发表结果」查询页的响应不能当提交证据。

    ★ 2026-11-27 误判教训: 点完确认窗后微信会请求
      `masssendpage?f=json&preview_appmsgid=…`（发表记录页数据），它 ret=0
      只代表"查询成功"——当时被判成 sent，实际根本没发表（记录 28 次没变）。
    """
    u = url or ""
    return "masssendpage" in u and ("preview_appmsgid" in u or "f=json" in u)


def _is_check_like(url: str) -> bool:
    """masssend 的**检查类** action —— ret=0 只代表"检查通过"。

    ★ 号2 实测（2026-11-27）: `masssend?action=check_music` ret=0 被误判 sent，
      发表记录 143 次没变。检查类全部排除，提交证据只认真正的提交端点。
    """
    m = re.search(r"masssend\?(?:[^ ]*?)action=([a-z_]+)", url or "")
    if not m:
        return False
    action = m.group(1)
    return action.startswith("check") or action.startswith("get") \
        or action in ("preview", "preview_appmsgid")


def _verdict_from_url(url: str, *, mode: str = MODE_PUBLISH) -> str | None:
    """页面跳到群发/发表流水线时给结论；空串/不相关返回 None。

    ★ mass 一律 `unknown`：`#js_send` 通过预检后只是**整页跳转**到
      `/cgi-bin/masssendpage?t=mass/send…`，真正的最终提交在另一个页面完成，
      这里看不到响应。判 `sent` 会让用户以为已经推给粉丝了，实际可能还停在
      确认页 —— 工具宁可按"不确定"转人工，也不能报一个没发生的成功。
    """
    u = url or ""
    if "/masssendpage" not in u and "appmsgpublish" not in u:
        return None
    return "unknown" if mode == MODE_MASS else "sent"


def _known_ret(ret: object) -> bool:
    try:
        return int(ret) in _KNOWN_ERR_RETS      # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False


def _verdict_from_response(ret: object, *, clicked: bool,
                           mode: str = MODE_PUBLISH) -> tuple[str, bool]:
    """把一次提交响应翻成 (verdict, 是否可重试)。

    ★ 这张表是本模块的安全核心，改动前先读模块顶部的三态说明。
    """
    if not clicked:
        # 还没点就已经失败：一定没发出去，可以重试
        return "failed", True
    try:
        code = int(ret)          # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "unknown", False
    if code == 0:
        return "sent", False
    if code in _KNOWN_ERR_RETS:
        # 明确错误码 ⇒ 服务端确实拒了。群发仍然按"不确定"处理：
        # 群发会整页跳转，响应可能不是这一次点击的。
        if mode == MODE_PUBLISH:
            return "failed", True
        return "unknown", False
    return "unknown", False


# ---------------------------------------------------------------- 闸门
def preflight(acct: MPAccount, appmsgid: str, mode: str,
              expected_title: str = "", html: str = "", digest: str = "",
              my_links: list[str] | None = None,
              article_id: int = 0) -> PublishResult | None:
    """打开浏览器之前的所有硬闸门。放行返回 None，否则返回 blocked 结果。

    顺序固定：开关 → 群发第二把钥匙 → 出口隔离 → 内容红线 → 卡密授权 → 外链审计。
    """
    mode = (mode or MODE_PUBLISH).strip().lower()
    if mode not in MODES:
        return _blocked("参数", f"未知的发表模式: {mode}", acct, mode, appmsgid)
    if not getattr(settings, "wx_allow_freepublish", False):
        return _blocked(
            "开关", "自动发表未开启（WX_ALLOW_FREEPUBLISH=0）", acct, mode, appmsgid,
            hint="确认要在本机开启自动发表后，把 .env 里的 WX_ALLOW_FREEPUBLISH 设为 1")
    if mode == MODE_MASS and not getattr(settings, "publish_allow_mass", False):
        return _blocked(
            "开关", "群发未开启（PUBLISH_ALLOW_MASS=0）", acct, mode, appmsgid,
            hint="群发会推给全部粉丝且消耗每月 4 次额度；确认要开后设 PUBLISH_ALLOW_MASS=1")

    # 出口隔离：多号共用本机 IP 时按 EGRESS_GUARD 拦（与 dispatch 同口径）
    try:
        from pipeline import egress

        ok, why = egress.guard(int(acct.id or 0))
        if not ok:
            return _blocked("出口隔离", why, acct, mode, appmsgid)
        if why:
            _log(f"  · 出口提醒: {why}")
    except Exception as e:  # noqa: BLE001 - 检查本身异常不阻断，交给后续闸门
        _log(f"  ! 出口检查异常: {type(e).__name__}: {e}")

    # 内容红线：成稿标题也必须过（源标题放行不代表成稿放行）
    if expected_title:
        try:
            from pipeline import filters

            ban = filters.blocked_reason(expected_title)
            if ban:
                return _blocked("内容红线", f"{ban} —— 已拒绝发表({expected_title[:40]})",
                                acct, mode, appmsgid)
        except Exception as e:  # noqa: BLE001
            _log(f"  ! 内容红线检查异常: {type(e).__name__}: {e}")

    # 卡密授权（仅安装版）：令牌绑定 article_id + 内容 SHA，改过内容就会被拒
    try:
        if getattr(settings, "license_enforce", False):
            from core import cloud_license

            cloud_license.publish_authorize(
                expected_title or "", html or "",
                account_id=int(acct.id or 0), article_id=int(article_id or 0),
                action=mode)
    except Exception as e:  # noqa: BLE001
        return _blocked("云授权", f"云端发布授权失败: {e}", acct, mode, appmsgid)

    # 外链审计：原文有外链就拒绝（群发外链是封号高危动作）
    try:
        from publishers import wechat_draft

        wechat_draft.audit_links(expected_title or "", digest or "", html or "", my_links)
    except Exception as e:  # noqa: BLE001
        return _blocked("外链审计", str(e), acct, mode, appmsgid)

    return None


def verify_draft(acct: MPAccount, appmsgid: str,
                 expected_title: str = "") -> PublishResult | None:
    """确认草稿还在箱里、标题没被改过。放行返回 None。

    ★ 标题核对是防"人工改过标题/换过稿"：定时任务入表时的标题是快照，
      到点执行时如果对不上，说明中间有人动过，这时候发出去就是事故。
    """
    item = mp_draft.get_draft_item(acct, str(appmsgid))
    if not item:
        return _blocked("草稿核对",
                        f"草稿 {appmsgid} 不在草稿箱里（可能已发表/已删除）",
                        acct, "", appmsgid)
    live = str(item.get("title") or "").strip()
    if expected_title and live and live.strip() != expected_title.strip():
        return _blocked("草稿核对",
                        f"标题已被改动：入表时 {expected_title[:40]!r}，现在 {live[:40]!r}",
                        acct, "", appmsgid)
    return None


def _http_precheck(acct: MPAccount, appmsgid: str) -> tuple[bool, str, str]:
    """HTTP 预检（不会发布）。返回 (是否通过, 说明, 原始响应)。

    `ret!=0` 时**一定还没点过提交**，可以安全重试。
    """
    try:
        s = session_from(acct)
        r = s.post(
            MP + "/cgi-bin/masssend",
            params={"t": "ajax-response", "for_check": "1",
                    "is_release_publish_page": "1",
                    "token": acct.token, "lang": "zh_CN"},
            data={"appmsgid": str(appmsgid)}, timeout=40,
        )
    except Exception as e:  # noqa: BLE001
        return False, f"预检请求失败: {type(e).__name__}: {e}", ""
    js = mp_draft._safe_json(r.text) or {}
    ret = ((js.get("base_resp") or {}).get("ret")
           if isinstance(js, dict) else None)
    if str(ret) == "0":
        return True, "", r.text[:400]
    if ret == 67010:
        # 2026-11-27 真机实测: 多图文未声明创作来源时预检回 67010，
        # 发表流程会弹「创作来源声明」窗 —— 我们一律自动选「无需声明」，不算失败。
        return True, "创作来源待声明（发表时自动选『无需声明』）", r.text[:400]
    if ret is None:
        return False, "预检响应看不懂（不是 json / 没有 ret）", r.text[:400]
    return False, f"预检未通过: {mp_draft._err_text(ret)}", r.text[:400]


# ---------------------------------------------------------------- 浏览器
def _profile_of(acct: MPAccount) -> dict:
    try:
        prof = json.loads(acct.browser_profile or "{}")
    except Exception:  # noqa: BLE001
        prof = {}
    seed = acct.bizuin or acct.name or "publish"
    group = acct.proxy_group or ""
    if not prof:
        prof = browser_profile(seed, group)
    return {"profile": prof, "seed": seed, "group": group}


def _open_page(p, acct: MPAccount, headless: bool):
    """按号的身份三件套开浏览器（UA/代理/指纹），与登录时保持一致。"""
    from publishers.mp_session import UA

    info = _profile_of(acct)
    prof = info["profile"]
    launch_kw: dict = {"headless": headless}
    proxy = acct.proxy or prof.get("proxy") or ""
    cp = chromium_proxy(proxy) if proxy else None
    if cp:
        launch_kw["proxy"] = cp
    b = p.chromium.launch(**launch_kw)
    ctx = b.new_context(
        user_agent=acct.ua or prof.get("ua") or UA,
        viewport=prof.get("viewport") or {"width": 1500, "height": 950},
        device_scale_factor=float(prof.get("device_scale_factor") or 1.0),
        locale=prof.get("locale", "zh-CN"),
        timezone_id=prof.get("timezone_id", "Asia/Shanghai"),
    )
    try:
        ctx.add_init_script(profile_init_script(info["seed"], info["group"]))
    except Exception:  # noqa: BLE001 - 指纹注入失败不阻断（但会记在日志里）
        _log("  · 浏览器指纹注入失败，本次以基础身份运行")
    ctx.add_cookies([{"name": k, "value": v, "domain": ".qq.com", "path": "/"}
                     for k, v in acct.cookies.items()])
    return b, ctx, ctx.new_page()


def _run_browser(acct: MPAccount, appmsgid: str, mode: str, *,
                 expected_title: str = "", dry_run: bool = False,
                 notify: bool = False,
                 on_before_click: Callable[[], None] | None = None,
                 timeout: int = 180, headless: bool = True,
                 screenshots: bool = True) -> PublishResult:
    """真实的浏览器执行段（单元测试一律 monkeypatch 掉本函数）。"""
    from playwright.sync_api import sync_playwright

    cands = PUBLISH_SELECTORS if mode == MODE_PUBLISH else (SEL_SEND,)
    sel = cands[0]
    res = PublishResult(mode=mode, appmsgid=str(appmsgid),
                        account_id=int(acct.id or 0), account_name=acct.name or "")
    caps: list[dict] = []

    with sync_playwright() as p:
        b, _ctx, pg = _open_page(p, acct, headless)
        try:
            def on_dialog(d):
                res.dialogs.append(f"{d.type}:{d.message}"[:300])
                try:
                    d.accept()          # 原生 alert/confirm 全部接受
                except Exception:       # noqa: BLE001
                    pass

            def on_req(req):
                if req.method == "POST" and any(w in req.url for w in _WATCH):
                    caps.append({"kind": "request", "url": req.url[:400],
                                 "ctype": req.headers.get("content-type", ""),
                                 "post": (req.post_data or "")[:8000]})

            def on_resp(resp):
                if any(w in resp.url for w in _WATCH):
                    body = ""
                    try:
                        body = resp.text()[:8000]
                    except Exception:   # noqa: BLE001
                        pass
                    caps.append({"kind": "response", "status": resp.status,
                                 "url": resp.url[:400], "body": body})

            pg.on("dialog", on_dialog)
            pg.on("request", on_req)
            pg.on("response", on_resp)

            res.step = "打开编辑器"
            url = f"{MP}{EDITOR}&appmsgid={appmsgid}&token={acct.token}&lang=zh_CN"
            pg.goto(url, wait_until="domcontentloaded", timeout=60000)
            pg.wait_for_timeout(3000)
            if "action=login" in pg.url:
                try:
                    pg.screenshot(path=f"logs/mp_publish_login_{int(time.time())}.png")
                except Exception:       # noqa: BLE001
                    pass
                res.verdict, res.error = "failed", "登录态失效（页面跳到了登录页）"
                res.hint, res.retryable = relogin_hint(acct), True
                return res

            # 等编辑器就绪（正文 ProseMirror 出现）
            try:
                pg.wait_for_selector(SEL_BODY, timeout=30000)
            except Exception:           # noqa: BLE001
                res.verdict, res.error = "failed", "编辑器没有加载出来（页面可能改版）"
                res.step, res.retryable = "等待编辑器", True
                return res
            pg.wait_for_timeout(800)
            # 关掉功能引导弹窗（「路线指南」之类挡住发表按钮，号2 实测 30s 超时）
            for _ in range(3):
                try:
                    gc = pg.evaluate(_GUIDE_CLOSE_JS)
                except Exception:       # noqa: BLE001
                    gc = {}
                if not gc.get("closed"):
                    break
                res.dialogs.append("guide:" + json.dumps(gc, ensure_ascii=False)[:160])
                pg.wait_for_timeout(800)

            # 二次核对标题：HTTP 核对过还不够，真实页面上也可能被模板改过
            st = pg.evaluate(_PROBE_JS)
            live_title = str(st.get("title") or "").strip()
            if expected_title and live_title and live_title != expected_title.strip():
                res.verdict = "failed"
                res.step = "标题核对"
                res.error = (f"编辑器里的标题与入表快照不一致："
                             f"{live_title[:40]!r} ≠ {expected_title[:40]!r}")
                res.retryable = True
                return res

            # 按钮必须存在且可见，否则谈不上"发表"。新版编辑器把「发表」挪到了
            # #js_send 内层的 button.mass_send（#js_publish_freely 已消失），
            # 所以按候选序列找第一个可见的。
            btn = {}
            for c in cands:
                key = ("publish" if c == SEL_PUBLISH
                       else "publish2" if c == "#js_send button.mass_send" else "send")
                b2 = st.get(key) or {}
                if b2.get("exists") and b2.get("visible"):
                    sel, btn = c, b2
                    break
            if not btn:
                res.verdict = "failed"
                res.step = "提交按钮"
                res.error = (f"找不到可用的发表按钮（候选 {cands} 全部不可见）")
                res.retryable = True
                return res
            if btn.get("disabled"):
                res.verdict = "failed"
                res.step = "提交按钮"
                res.error = f"{sel} 处于禁用状态（{btn.get('text') or '无文案'}）"
                res.retryable = True
                return res

            if screenshots:
                try:
                    import os

                    os.makedirs("logs", exist_ok=True)
                    pg.screenshot(path=f"logs/mp_publish_{int(time.time())}_before.png")
                except Exception:       # noqa: BLE001
                    pass

            if dry_run:
                res.verdict, res.step = "dry_run", "dry_run"
                res.requests = caps
                return res

            # ★ 点按钮前最后一刻落库 clicked_at：从这里开始，"有没有发出去"不再确定
            if on_before_click is not None:
                try:
                    on_before_click()
                except Exception as e:  # noqa: BLE001 - 落库失败不阻断发表，但要留痕
                    _log(f"  ! 记录点击时间失败: {e}")
            res.step = "点击提交"
            res.clicked = True
            el = None
            for c in cands:
                e = pg.query_selector(c)
                if e is not None and e.is_visible():
                    el, sel = e, c
                    break
            if el is None:
                res.verdict, res.error = "failed", f"按钮 {cands} 在点击前全部消失"
                res.retryable = False
                return res
            el.click()

            # 确认弹窗：只点一次白名单按钮；看不懂的弹窗一律中止
            pg.wait_for_timeout(1800)

            # 创作来源声明窗（用户决策 2026-11-27：一律「无需声明」）。
            # 只在弹窗含「创作来源」时点「无需声明并发表」，最多处理两道。
            for _ in range(2):
                try:
                    dc = pg.evaluate(_DECLINE_JS)
                except Exception as e:  # noqa: BLE001
                    dc = {"clicked": False, "error": f"{type(e).__name__}: {e}"}
                if not dc.get("clicked"):
                    if dc.get("reason") == "declare-dialog-no-btn":
                        res.hint = (res.hint + "；" if res.hint else "") + (
                            "出现创作来源声明窗但没找到「无需声明并发表」按钮，"
                            "已停止（不盲点含「发表」字样的按钮）")
                        res.verdict = "failed"
                        res.step = "创作来源声明"
                        res.error = f"声明窗无法自动处理：{dc}"
                        res.retryable = False   # 主按钮已点，结果不确定，绝不自动重试
                        return res
                    break
                res.dialogs.append("declare:" + json.dumps(dc, ensure_ascii=False)[:200])
                pg.wait_for_timeout(1200)

            # 「群发通知」在确认窗里（用户确认的位置）。找不到只记提示，不阻断发表。
            if notify:
                try:
                    nr = pg.evaluate(_NOTIFY_JS, [list(_NOTIFY_WORDS)])
                except Exception as e:  # noqa: BLE001
                    nr = {"found": False, "error": f"{type(e).__name__}: {e}"}
                res.dialogs.append("notify:" + json.dumps(nr, ensure_ascii=False)[:300])
                if nr.get("quota_left") == 0:
                    res.hint = (res.hint + "；" if res.hint else "") + (
                        "确认窗显示通知次数已用完（今天还有0次），本次未勾「群发通知」")
                elif not nr.get("found"):
                    res.hint = (res.hint + "；" if res.hint else "") + (
                        "确认窗里没找到「群发通知」勾选项，本次按未通知发表"
                        "（用 tools/probe_publish.py --click-and-probe 核对 selector）")
                elif nr.get("clicked") and not nr.get("checked_after"):
                    res.hint = (res.hint + "；" if res.hint else "") + (
                        "「群发通知」点了但状态未变成已勾选，本次可能未带通知")

            # 确认窗链（2026-11-27 真机完整摸清）：
            #   确认窗「发表」→「已开启群发通知…继续发表」→ **微信验证扫码窗**
            #   → 扫码后才真正提交。前两道用白名单自动点；扫码窗必须人工。
            # ★ 窗渲染慢（号2 实测 1800ms 时确认窗还没出现）：没找到不立即放弃，
            #   重试等待，连续 2 次没有弹窗才收工。
            missing = 0
            for _round in range(6):
                cf = pg.evaluate(_CLICK_CONFIRM_JS,
                                 [list(CONFIRM_WORDS), list(BLOCK_WORDS)])
                if not cf.get("found"):
                    missing += 1
                    if missing >= 2:
                        break
                    pg.wait_for_timeout(1500)
                    continue
                missing = 0
                res.dialogs.extend([d for d in (cf.get("dialogs") or [])
                                    if d not in res.dialogs])
                if not cf.get("clicked"):
                    txt = (cf.get("text") or "")
                    # 先查扫码窗 —— 是它就明确 blocked（别报成"弹窗未确认"）
                    try:
                        scan_early = pg.evaluate(_SCAN_JS)
                    except Exception:   # noqa: BLE001
                        scan_early = {}
                    if scan_early.get("need_scan"):
                        res.dialogs.append("scan:" + json.dumps(
                            scan_early, ensure_ascii=False)[:200])
                        qr_path = ""
                        if screenshots:
                            try:
                                import os as _os

                                _os.makedirs("logs", exist_ok=True)
                                qr_path = f"logs/publish_scan_{int(time.time())}.png"
                                pg.screenshot(path=qr_path)
                            except Exception:   # noqa: BLE001
                                qr_path = ""
                        res.verdict = "blocked"
                        res.step = "扫码验证"
                        res.error = ("发表需要管理员/运营者微信扫码验证（平台风控），"
                                     "自动流程到此为止")
                        res.hint = ("完整自动发表当前不可行：最后一步必须人工扫码。"
                                    + (f"二维码截图: {qr_path}（几分钟内有效），"
                                       "用管理员微信扫即可继续。" if qr_path else ""))
                        res.retryable = False
                        res.requests = caps
                        return res
                    if "正在发表" in txt or "发布中" in txt or "提交中" in txt:
                        # 提交进行中（号7/10 直连实测：直接进结果判定, 不需要扫码）
                        break
                    res.verdict = "failed"
                    res.step = "确认弹窗"
                    res.error = (f"弹窗未自动确认（{cf.get('reason')}）：{txt[:160]}")
                    res.retryable = False    # 已点过主按钮，不再自动重试
                    return res
                res.step = "确认弹窗"
                pg.wait_for_timeout(2200)

            # 结果判定：网络响应优先，其次页面 URL / 成功文案。
            # 每轮先查扫码窗 —— 出现「微信验证」就不可能已发表（必须人工扫码）。
            deadline = time.time() + max(15, int(timeout))
            reason = ""
            while time.time() < deadline:
                try:
                    scan2 = pg.evaluate(_SCAN_JS)
                except Exception:       # noqa: BLE001
                    scan2 = {}
                if scan2.get("need_scan"):
                    res.dialogs.append("scan:" + json.dumps(scan2, ensure_ascii=False)[:200])
                    qr_path = ""
                    if screenshots:
                        try:
                            import os as _os

                            _os.makedirs("logs", exist_ok=True)
                            qr_path = f"logs/publish_scan_{int(time.time())}.png"
                            pg.screenshot(path=qr_path)
                        except Exception:   # noqa: BLE001
                            qr_path = ""
                    res.verdict = "blocked"
                    res.step = "扫码验证"
                    res.error = "发表需要管理员/运营者微信扫码验证（平台风控），自动流程到此为止"
                    res.hint = ("完整自动发表当前不可行：最后一步必须人工扫码。"
                                + (f"二维码截图: {qr_path}（几分钟内有效），"
                                   "用管理员微信扫即可继续。" if qr_path else ""))
                    res.retryable = False
                    res.requests = caps
                    return res
                for c in caps:
                    if c.get("kind") != "response" or _is_for_check(c["url"]):
                        continue
                    # masssendpage 查询页 ret=0 ≠ 已发表（2026-11-27 误判教训）
                    if _is_result_query(c.get("url", "")):
                        continue
                    # masssend?action=check_*/get_* 是检查类，ret=0 ≠ 已发表
                    if _is_check_like(c.get("url", "")):
                        continue
                    ret = _ret_of(c.get("body") or "")
                    if ret is None:
                        continue
                    verdict, retry = _verdict_from_response(
                        ret, clicked=True, mode=mode)
                    if verdict == "sent":
                        res.verdict, res.retryable = "sent", False
                        res.raw = (c.get("body") or "")[:400]
                        break
                    if verdict == "failed":
                        res.verdict, res.retryable = "failed", retry
                        res.error = mp_draft._err_text(ret)
                        res.raw = (c.get("body") or "")[:400]
                        break
                    reason = f"返回码 {ret} 无法判定"
                if res.verdict:
                    break
                # 页面侧证据
                try:
                    page_url = pg.url
                except Exception:       # noqa: BLE001
                    page_url = ""
                by_url = _verdict_from_url(page_url, mode=mode)
                if by_url:
                    res.verdict = by_url
                    res.raw = page_url[:300]
                    if by_url == "unknown":
                        res.retryable = False
                        res.error = ("已跳转到群发流水线，但最终提交结果不可见"
                                     "（去公众号后台核对是否已群发）")
                    break
                try:
                    txt = pg.evaluate("() => (document.body ? document.body.innerText : '')")
                except Exception:       # noqa: BLE001
                    txt = ""
                hit = next((w for w in _OK_TEXT if w in (txt or "")), "")
                if hit:
                    res.verdict, res.raw = "sent", hit
                    break
                pg.wait_for_timeout(1000)

            res.step = res.step or "结果判定"
            if not res.verdict:
                res.verdict = "unknown"
                res.retryable = False
                res.error = reason or f"{timeout}s 内没有拿到明确的提交结果"
                res.hint = ("点过提交但没拿到结果，**不要自动重发**。"
                            "先去公众号后台「已发表/已群发」列表核对，"
                            "确认没有这篇再人工处理。")
            res.requests = caps
            res.ok = res.verdict == "sent"
            if screenshots:
                try:
                    pg.screenshot(path=f"logs/mp_publish_{int(time.time())}_after.png")
                except Exception:       # noqa: BLE001
                    pass
            return res
        except Exception as e:  # noqa: BLE001 - 浏览器异常统一落 unknown/failed
            res.error = f"{type(e).__name__}: {e}"
            res.requests = caps
            if res.clicked:
                res.verdict, res.retryable = "unknown", False
                res.hint = ("浏览器在点击之后异常退出，无法确认是否已发出。"
                            "先去后台核对，**不要自动重发**。")
            else:
                res.verdict, res.retryable = "failed", True
            return res
        finally:
            try:
                b.close()
            except Exception:           # noqa: BLE001
                pass


# ---------------------------------------------------------------- 入口
def publish(acct: MPAccount | None, appmsgid: str, mode: str = MODE_PUBLISH, *,
            expected_title: str = "", html: str = "", digest: str = "",
            my_links: list[str] | None = None, article_id: int = 0,
            dry_run: bool = False, notify: bool = False,
            on_before_click: Callable[[], None] | None = None,
            timeout: int = 180, headless: bool = True,
            screenshots: bool = True) -> PublishResult:
    """把一篇草稿发表/群发出去。

    acct=None 时用默认 mp 号。所有闸门在打开浏览器之前完成；
    `dry_run=True` 会打开编辑器、核对标题、跑预检，但**绝不点按钮**。

    `notify=True` 时在发表确认窗里勾上「群发通知」（仅 MODE_PUBLISH 有意义；
    群发本身就会推粉丝，不再叠通知）。
    """
    if acct is None:
        acct = mp_store.default()
    if acct is None:
        return _blocked("账号", "没有可用的 mp 账号，先 python main.py mplogin")
    appmsgid = str(appmsgid or "").strip()
    mode = (mode or MODE_PUBLISH).strip().lower()
    if not appmsgid:
        return _blocked("参数", "appmsgid 为空", acct, mode)
    if notify and mode != MODE_PUBLISH:
        notify = False          # 群发不叠加通知，静默降级

    gate = preflight(acct, appmsgid, mode, expected_title=expected_title,
                     html=html, digest=digest, my_links=my_links,
                     article_id=article_id)
    if gate is not None:
        return gate

    bad = verify_draft(acct, appmsgid, expected_title=expected_title)
    if bad is not None:
        bad.mode = mode
        return bad

    ok, why, raw = _http_precheck(acct, appmsgid)
    if not ok:
        return PublishResult(
            ok=False, verdict="failed", step="预检", error=why, raw=raw,
            mode=mode, appmsgid=appmsgid,
            account_id=int(acct.id or 0), account_name=acct.name or "",
            retryable=True,
        )

    _log(f"  · 发表 {mode}: {acct.label} appmsgid={appmsgid}"
         f"{' (dry-run, 不会真发)' if dry_run else ''}")
    try:
        return _run_browser(
            acct, appmsgid, mode, expected_title=expected_title,
            dry_run=dry_run, notify=notify, on_before_click=on_before_click,
            timeout=timeout, headless=headless, screenshots=screenshots,
        )
    except Exception as e:  # noqa: BLE001 - playwright 缺失等
        return PublishResult(
            ok=False, verdict="failed", step="浏览器",
            error=f"{type(e).__name__}: {e}",
            hint="pip install playwright && playwright install chromium",
            mode=mode, appmsgid=appmsgid,
            account_id=int(acct.id or 0), account_name=acct.name or "",
            retryable=True,
        )
