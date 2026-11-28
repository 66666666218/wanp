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
from typing import TYPE_CHECKING

from config.settings import settings
from core.db import DraftSource
from core.log import log as _log
from publishers import mp_draft, mp_store
from publishers.mp_editor_snapshot import (
    EditorSnapshot,
    SnapshotError,
    load_readonly_editor,
    open_editor_page,
    read_snapshot,
    valid_draft_id,
)
from publishers.mp_link_targets import LinkError
from publishers.mp_publish_links import audit_snapshot
from publishers.mp_session import MP, MPAccount, session_from

if TYPE_CHECKING:
    from playwright.sync_api import ElementHandle, Page

MODE_PUBLISH = "publish"   # 发表: 进推荐流, 不推粉丝, 不占群发额度
MODE_MASS = "mass"         # 群发: 推全部粉丝, 每号每天一次（以账号实际权限为准）
MODES = (MODE_PUBLISH, MODE_MASS)

#: 编辑器里的两个真实提交按钮(证据: logs/appmsg_edit_v2_gray_fe.js)
SEL_PUBLISH = "#js_publish_freely"
SEL_SEND = "#js_send"
#: 发表按钮候选（2026-11-27 真机实测：新版编辑器 #js_publish_freely 已消失，
#: 「发表」= #js_send 内层 `<button class="mass_send">`（文案=发表）。
#: 逐个试，第一个可见的生效；旧 selector 保留兜底兼容灰度。
PUBLISH_SELECTORS = (SEL_PUBLISH, "#js_send button.mass_send", SEL_SEND)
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
    step: str = ""               # 当前执行阶段；逐篇拦截时供任务页定位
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
def preflight(acct: MPAccount, appmsgid: str, mode: str, *,
              confirm_mass: bool = False) -> PublishResult | None:
    """打开浏览器之前校验开关、群发确认和出口隔离。"""
    mode = (mode or MODE_PUBLISH).strip().lower()
    if mode not in MODES:
        return _blocked("参数", "未知的发表模式", acct, mode, appmsgid)
    if not getattr(settings, "wx_allow_freepublish", False):
        return _blocked(
            "开关", "自动发表未开启（WX_ALLOW_FREEPUBLISH=0）", acct, mode, appmsgid,
            hint="确认要在本机开启自动发表后，把 .env 里的 WX_ALLOW_FREEPUBLISH 设为 1")
    if mode == MODE_MASS:
        if not getattr(settings, "publish_allow_mass", False):
            return _blocked(
                "开关", "群发未开启（PUBLISH_ALLOW_MASS=0）", acct, mode, appmsgid,
                hint="群发会推给全部粉丝，每号每天一次（以账号实际权限为准）；确认要开后设 PUBLISH_ALLOW_MASS=1")
        if not confirm_mass:
            return _blocked("群发确认", "群发必须逐条显式确认", acct, mode, appmsgid)

    try:
        from pipeline import egress

        ok, why = egress.guard(int(acct.id or 0))
        if not ok:
            return _blocked("出口隔离", why, acct, mode, appmsgid)
        if why:
            _log(f"  · 出口提醒: {why}")
    except Exception as e:  # noqa: BLE001 - 沿用出口检查异常处理
        _log(f"  ! 出口检查异常: {type(e).__name__}")
    return None


def verify_draft(acct: MPAccount, appmsgid: str,
                 expected_title: str = "") -> PublishResult | None:
    """确认草稿还在箱里、标题没被改过。放行返回 None。

    ★ 标题核对是防"人工改过标题/换过稿"：定时任务入表时的标题是快照，
      到点执行时如果对不上，说明中间有人动过，这时候发出去就是事故。
    """
    try:
        item = mp_draft.get_draft_item(acct, appmsgid)
        if not item:
            return _blocked("草稿核对", "草稿不在草稿箱里或无法读取", acct, "", appmsgid)
        live = str(item.get("title") or "").strip()
        if expected_title and live and live != expected_title.strip():
            return _blocked("草稿核对", "第 1 篇：标题已被改动，与入表快照不符", acct, "", appmsgid)
    except Exception:  # noqa: BLE001 - 不输出原始地址或响应
        return _blocked("草稿核对", "无法核对指定草稿", acct, "", appmsgid)
    return None


def _http_precheck(acct: MPAccount, appmsgid: str) -> tuple[bool, str]:
    """HTTP 预检不提交；只返回已知错误，不回显登录地址或原始响应。"""
    try:
        s = session_from(acct)
        r = s.post(
            MP + "/cgi-bin/masssend",
            params={"t": "ajax-response", "for_check": "1",
                    "is_release_publish_page": "1",
                    "token": acct.token, "lang": "zh_CN"},
            data={"appmsgid": appmsgid}, timeout=40, allow_redirects=False,
        )
        if r.status_code != 200:
            return False, "预检请求未成功"
        ret = _ret_of(r.text)
    except Exception:  # noqa: BLE001
        return False, "预检请求失败"
    if type(ret) not in {str, int}:
        return False, "无法核实预检返回码"
    if str(ret) == "0":
        return True, ""
    if str(ret) == "67010":
        # 多图文待声明时会弹「创作来源声明」窗，由原确认流程处理。
        return True, "创作来源待声明（发表时自动选『无需声明』）"
    if _known_ret(ret):
        return False, f"预检未通过：{mp_draft._err_text(int(ret))}"
    return False, "预检未通过，平台返回未知错误"


# ---------------------------------------------------------------- 浏览器
def _audit_editor(snapshot: EditorSnapshot, expected_title: str, task_id: int,
                  schedule_id: int, res: PublishResult) -> tuple[DraftSource | None, ...]:
    from pipeline import filters

    if expected_title and snapshot.items[0].title.strip() != expected_title.strip():
        res.step = "标题核对"
        raise SnapshotError("第 1 篇：标题与入表快照不一致")
    res.step = "逐篇链接校验"
    sources = audit_snapshot(snapshot, task_id=task_id, schedule_id=schedule_id)
    res.step = "内容红线"
    for i, item in enumerate(snapshot.items, 1):
        try:
            banned = filters.blocked_reason(item.title)
        except Exception:  # noqa: BLE001 - 规则检查失败不能放行
            raise SnapshotError(f"第 {i} 篇：无法完成内容红线检查") from None
        if banned:
            raise SnapshotError(f"第 {i} 篇：标题触发内容红线")
    return sources


def _authorize_editor(snapshot: EditorSnapshot, article_ids: tuple[int, ...], mode: str) -> None:
    if not getattr(settings, "license_enforce", False):
        return
    from core import cloud_license

    for i, (item, article_id) in enumerate(zip(snapshot.items, article_ids, strict=True), 1):
        try:
            token = cloud_license.publish_authorize(
                item.title, item.content, account_id=snapshot.account_id,
                article_id=article_id, action=mode)
        except Exception:  # noqa: BLE001 - 原始云响应可能含正文或凭证
            raise SnapshotError(f"第 {i} 篇：云端发布授权未通过") from None
        if not token:
            raise SnapshotError(f"第 {i} 篇：云端未返回有效发布授权")


def _close_guides(page: Page, res: PublishResult) -> None:
    for _ in range(3):
        try:
            closed = page.evaluate(_GUIDE_CLOSE_JS).get("closed")
        except Exception:  # noqa: BLE001 - 引导可能已关闭
            break
        if not closed:
            break
        res.dialogs.append("已关闭功能引导")
        page.wait_for_timeout(800)


def _submit_button(page: Page, mode: str) -> ElementHandle | None:
    selectors = PUBLISH_SELECTORS if mode == MODE_PUBLISH else (SEL_SEND,)
    for selector in selectors:
        el = page.query_selector(selector)
        if el is not None and el.is_visible():
            return el if el.is_enabled() else None
    return None


def _run_browser(acct: MPAccount, appmsgid: str, mode: str, *,
                 expected_title: str = "", task_id: int = 0, schedule_id: int = 0,
                 dry_run: bool = False, notify: bool = False,
                 on_before_click: Callable[[tuple[DraftSource | None, ...]], None] | None = None,
                 timeout: int = 180, headless: bool = True,
                 screenshots: bool = True) -> PublishResult:
    """在同一编辑页全稿核验，才允许进入原有的提交和确认流程。"""
    from playwright.sync_api import sync_playwright
    res = PublishResult(mode=mode, appmsgid=str(appmsgid),
                        account_id=int(acct.id or 0), account_name=acct.name or "")
    caps: list[dict] = []

    with sync_playwright() as p:
        b, ctx, pg = open_editor_page(p, acct, headless)
        try:
            def on_dialog(d):
                try:
                    if res.clicked:
                        res.dialogs.append(f"{d.type}:{d.message}"[:300])
                        d.accept()
                    else:
                        d.dismiss()
                except Exception:  # noqa: BLE001
                    pass

            def on_req(req):
                if res.clicked and req.method == "POST" and any(w in req.url for w in _WATCH):
                    caps.append({"kind": "request", "url": req.url[:400],
                                 "ctype": req.headers.get("content-type", ""),
                                 "post": (req.post_data or "")[:8000]})

            def on_resp(resp):
                if res.clicked and any(w in resp.url for w in _WATCH):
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

            res.step = "编辑器快照"
            snapshot, release_readonly = load_readonly_editor(ctx, pg, acct, appmsgid)
            sources = _audit_editor(snapshot, expected_title, task_id, schedule_id, res)
            if dry_run:
                res.verdict, res.step = "dry_run", "dry_run"
                return res

            res.step = "提交按钮"
            _close_guides(pg, res)
            el = _submit_button(pg, mode)
            if el is None:
                res.verdict, res.error = "failed", "没有可用的提交按钮"
                res.retryable = True
                return res

            res.step = "云授权"
            _authorize_editor(snapshot, tuple(src.article_id if src else 0 for src in sources), mode)
            if not el.is_visible() or not el.is_enabled():
                res.step = "提交按钮"
                raise SnapshotError("已核对的提交按钮不可用")
            res.step = "编辑器复核"
            if read_snapshot(pg, acct, appmsgid) != snapshot:
                raise SnapshotError("实际草稿在核验后发生变化")
            res.step = "逐篇链接校验"
            latest = audit_snapshot(snapshot, task_id=task_id, schedule_id=schedule_id)
            for i, (before, after) in enumerate(zip(sources, latest, strict=True), 1):
                if before != after:
                    raise LinkError(f"第 {i} 篇：核验后可信来源或白名单已变化")

            res.step = "点击提交"
            if on_before_click is not None:
                try:
                    on_before_click(sources)
                except Exception:  # noqa: BLE001
                    raise SnapshotError("无法记录提交标记，已停止发表") from None
            # 完成复核及提交标记才解除只读限制；已落标记后不再自动重试。
            try:
                release_readonly()
            except Exception:  # noqa: BLE001
                raise SnapshotError("无法退出只读检查，未点击提交") from None
            res.clicked = True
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
                        "确认窗里没找到「群发通知」勾选项，本次按未通知发表")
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
        except Exception as exc:  # noqa: BLE001 - 不回显可能含登录参数的异常
            if not res.clicked and isinstance(exc, (SnapshotError, LinkError)):
                return _blocked(res.step, str(exc), acct, mode, appmsgid)
            res.requests = caps
            if res.clicked:
                res.verdict, res.retryable = "unknown", False
                res.error = "浏览器在点击提交后异常退出"
                res.hint = ("浏览器在点击之后异常退出，无法确认是否已发出。"
                            "先去后台核对，**不要自动重发**。")
            else:
                res.verdict, res.retryable = "failed", True
                res.error = "提交前浏览器操作失败"
            return res
        finally:
            try:
                b.close()
            except Exception:           # noqa: BLE001
                pass


# ---------------------------------------------------------------- 入口
def publish(acct: MPAccount | None, appmsgid: str, mode: str = MODE_PUBLISH, *,
            expected_title: str = "", task_id: int = 0, schedule_id: int = 0,
            confirm_mass: bool = False, dry_run: bool = False, notify: bool = False,
            on_before_click: Callable[[tuple[DraftSource | None, ...]], None] | None = None,
            timeout: int = 180, headless: bool = True,
            screenshots: bool = True) -> PublishResult:
    """发表/群发指定草稿；可信来源按任务身份解析，内容以实际全稿为准。

    `dry_run=True` 只读审稿，不发起发表预检、不授权、不点按钮。`notify` 仅用于发表。
    """
    if acct is None:
        try:
            acct = mp_store.default()
        except Exception:  # noqa: BLE001
            return _blocked("账号", "无法读取默认 mp 账号")
    if acct is None:
        return _blocked("账号", "没有可用的 mp 账号，先 python main.py mplogin")
    appmsgid = str(appmsgid or "").strip()
    mode = (mode or MODE_PUBLISH).strip().lower()
    if not valid_draft_id(appmsgid):
        return _blocked("参数", "草稿 ID 格式不正确", acct, mode)

    gate = preflight(acct, appmsgid, mode, confirm_mass=confirm_mass)
    if gate is not None:
        return gate

    bad = verify_draft(acct, appmsgid, expected_title=expected_title)
    if bad is not None:
        bad.mode = mode
        return bad

    if not dry_run:
        ok, why = _http_precheck(acct, appmsgid)
        if not ok:
            return PublishResult(
                verdict="failed", step="预检", error=why,
                mode=mode, appmsgid=appmsgid,
                account_id=int(acct.id or 0), account_name=acct.name or "",
                retryable=True,
            )

    _log(f"  · 发表 {mode}: {acct.label} appmsgid={appmsgid}"
         f"{' (dry-run, 不会真发)' if dry_run else ''}")
    try:
        return _run_browser(
            acct, appmsgid, mode, expected_title=expected_title,
            task_id=task_id, schedule_id=schedule_id,
            dry_run=dry_run, notify=notify and mode == MODE_PUBLISH,
            on_before_click=on_before_click,
            timeout=timeout, headless=headless, screenshots=screenshots,
        )
    except Exception:  # noqa: BLE001 - Playwright 缺失等启动异常
        return PublishResult(
            verdict="failed", step="浏览器", error="无法运行发表浏览器",
            hint="检查 Playwright、Chromium 安装和账号网络设置",
            mode=mode, appmsgid=appmsgid,
            account_id=int(acct.id or 0), account_name=acct.name or "",
            retryable=True,
        )
