# -*- coding: utf-8 -*-
"""一次性诊断:问题页点『写回答』后,观测回答编辑器的真实 DOM 结构。

背景:2026-11-07/08 两连败于「没找到回答编辑器」——写回答按钮已点中,
但 _ZH_BODY_SELECTORS 三路候选全不命中。本脚本 dump 点击后页面上的
contenteditable / Draft.js / iframe / 弹窗结构,用于校准选择器。
只做 UI 探测,不输入、不发布,不烧发布尝试。
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db.database import get_session_factory
from app.db.models import Account
from app.infra.browser import open_session

URL = "https://www.zhihu.com/question/1948476117431354079"

JS_BTNS = """() => {
  const out = [];
  for (const e of document.querySelectorAll('button, a')) {
    const t = (e.textContent || '').trim();
    if (!t || t.length > 12) continue;
    if (t.indexOf('回答') === -1) continue;
    const r = e.getBoundingClientRect();
    out.push(e.tagName + ' "' + t + '" cls=' + String(e.className).slice(0, 60)
      + ' vis=' + (r.width > 0 && r.height > 0)
      + ' pos=' + Math.round(r.x) + ',' + Math.round(r.y));
  }
  return out.join(' ||| ');
}"""

JS_CLICK = """() => {
  const els = [...document.querySelectorAll('button, a')]
    .filter(e => (e.textContent || '').trim() === '写回答')
    .filter(e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; });
  if (!els.length) return 'NO-VISIBLE-BTN';
  const e = els[0];
  e.click();
  return 'clicked ' + e.tagName + ' ' + String(e.className).slice(0, 60);
}"""

JS_SNAP = """() => {
  const ces = [...document.querySelectorAll('[contenteditable="true"]')]
    .map(e => e.tagName + '.' + String(e.className).slice(0, 70)
      + ' vis=' + (e.getBoundingClientRect().width > 0));
  const draft = [...document.querySelectorAll('.public-DraftEditor-content, .DraftEditor-root, .DraftEditor-editorContainer, .PostEditor-content, [data-slate-editor], .Editable, textarea')]
    .map(e => e.tagName + '.' + String(e.className).slice(0, 60));
  const modals = [...document.querySelectorAll('[role="dialog"], .Modal-wrapper, .modal-wrapper')]
    .map(m => String(m.className).slice(0, 60) + ' vis=' + (m.getBoundingClientRect().width > 0));
  const ifr = [...document.querySelectorAll('iframe')].map(f => f.src.slice(0, 70));
  return {ce: ces, draft: draft, modals: modals, iframes: ifr,
          url: location.href.slice(0, 100)};
}"""


def main() -> int:
    db = get_session_factory()()
    acc = db.get(Account, 2)
    db.close()

    s = open_session(acc, platform="zhihu")
    with s:
        s.goto("https://www.zhihu.com/")
        s.human_pause(2.0, 3.0)
        banner = s.page.evaluate(
            "() => ['请进行安全验证','异常行为','反作弊','限制使用']"
            ".some(k => document.body.innerText.includes(k))")
        print("风控横幅:", banner)
        s.goto(URL)
        s.human_pause(3.0, 4.5)
        print("问题页 URL:", s.page.url[:90])
        print("--- 回答相关入口 ---")
        print(s.page.evaluate(JS_BTNS))
        # 用真实流程同款选择器点击(:has-text 子串匹配,能穿透零宽字符)
        btn_sel = ""
        for sel in ("button:has-text('写回答')", "a:has-text('写回答')"):
            try:
                if s.wait_for(sel, timeout=4000):
                    btn_sel = sel
                    break
            except Exception:
                continue
        print("命中按钮选择器:", btn_sel)
        n_pages = len(s.page.context.pages)
        if btn_sel:
            # 页面上有两个写回答:顶栏一个(被 AppHeader 拦截点击),
            # 问题卡片里一个 —— 点问题卡片里的(nth(1))
            loc = s.page.locator(btn_sel)
            cnt = loc.count()
            print(f"按钮数量: {cnt}")
            if cnt > 1:
                loc.nth(1).click(timeout=8000)
            else:
                loc.first.click(timeout=8000)
            print("已点击")
        else:
            print("按钮也没命中,直接观测页面")
        for i in range(20):
            time.sleep(1)
            # 检查是否开了新标签页
            if len(s.page.context.pages) > n_pages:
                print(f"t={i+1}s 新标签页出现! 共 {len(s.page.context.pages)} 个")
                for p in s.page.context.pages:
                    print("  page:", p.url[:100])
            info = s.page.evaluate(JS_SNAP)
            print(f"t={i+1}s ce={info['ce']}")
            if info["ce"] or info["draft"]:
                print("draft:", info["draft"])
                print("modals:", info["modals"])
                print("iframes:", info["iframes"][:6])
                print("URL:", info["url"])
                break
        else:
            print("20 秒内无 contenteditable。")
            print("modals:", info["modals"])
            print("iframes:", info["iframes"])
            print("URL:", info["url"])
            for p in s.page.context.pages:
                print("  page:", p.url[:100])
            shot = s.screenshot("diag-editor-probe-1108")
            print("截图:", shot)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
