# -*- coding: utf-8 -*-
"""只读:查「飞鱼知州」(#4)在某吧的发帖资格。

背景(2026-11-11):昨天 17:02 发帖失败报"填不进标题",截图却停在**吧首页**
(右侧仍是「关注本吧」蓝按钮)—— 说明不是选择器漂了,是入口点下去之后被
弹回了吧页。最可能是"未关注/等级不足/该吧限制发帖"。

本探针只读:打开吧页 → 读关注状态与我的等级 → 点一次发帖入口看跳哪 →
截图 → 关闭。**不填内容、不提交**。

用法:
    python -X utf8 tools/_tieba_forum_eligibility.py --account 4 --forum 广东工业大学
    python -X utf8 tools/_tieba_forum_eligibility.py --account 4 --forum 广东工业大学 --click
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

#: 读吧页上与"资格"有关的全部线索
JS_INFO = r"""() => {
  const txt = (e) => (e ? (e.textContent || '').trim().replace(/\s+/g, ' ') : '');
  const out = {
    title: document.title,
    url: location.href,
    focus_btn: '',
    focus_candidates: [],
    level: '',
    level_candidates: [],
    login_hint: '',
    notice: '',
  };
  // 关注按钮:找文本恰好是"关注本吧/已关注/+ 关注"的元素
  document.querySelectorAll('a,div,span,button').forEach(e => {
    if (e.childElementCount > 0) return;
    const t = txt(e);
    if (!t || t.length > 12) return;
    if (/^(关注本吧|已关注|\+ ?关注|关注)$/.test(t)) {
      out.focus_candidates.push(t + ' <' + e.tagName +
        (e.className ? '.' + String(e.className).split(' ')[0] : '') + '>');
      if (!out.focus_btn) out.focus_btn = t;
    }
    // 等级:文本里带"等级"或形如 Lv.3
    if (/等级|Lv\.?\s*\d/i.test(t)) out.level_candidates.push(t);
  });
  // 我的等级区块(吧页右上角用户卡)
  const lv = document.querySelector('.user_level, .level, [class*="userLevel"], [class*="level"]');
  out.level = txt(lv);
  // 登录提示 / 权限提示
  const body = document.body ? document.body.innerText : '';
  for (const kw of ['请登录', '登录后', '无权限', '没有权限', '禁止', '等级不足',
                    '仅限', '会员', '验证']) {
    if (body.includes(kw)) { out.login_hint = kw; break; }
  }
  return out;
}"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", type=int, default=4)
    ap.add_argument("--forum", default="广东工业大学")
    ap.add_argument("--click", action="store_true",
                    help="额外点一次发帖入口,看会跳到哪(不填内容)")
    args = ap.parse_args()

    from app.adapters.tieba import _BODY_SELECTORS, _ENTRY_SELECTORS, _slider_hit
    from app.db.database import get_session_factory
    from app.db.models import Account
    from app.infra.browser import first_hit, open_session

    db = get_session_factory()()
    acc = db.get(Account, args.account)
    nick = acc.nickname if acc else "?"
    db.close()

    s = open_session(acc, platform="tieba", headless=False)
    with s:
        url = f"https://tieba.baidu.com/f?kw={quote(args.forum)}"
        print(f"[1] 打开 {args.forum}吧 —— {nick}")
        ok = s.goto(url)
        print("    goto:", ok)
        s.human_pause(1.5, 2.5)
        if _slider_hit(s):
            print("    !! 命中百度安全验证(滑块墙),后面的判断都不可信")
            print("    截图:", s.screenshot("elig-slider"))
            return 2

        info = s.page.evaluate(JS_INFO)
        print("    页面标题:", info["title"])
        print("    关注按钮:", info["focus_btn"] or "(没找到)")
        print("    关注候选:", info["focus_candidates"][:6])
        print("    等级文本:", info["level"] or "(空)")
        print("    等级候选:", info["level_candidates"][:6])
        print("    页内提示词:", info["login_hint"] or "(无)")
        print("    截图:", s.screenshot(f"elig-{args.forum}"))

        if not args.click:
            print("\n(只读模式,未点发帖入口。要试入口加 --click)")
            return 0

        print("\n[2] 点发帖入口(不填内容)")
        for sel in _ENTRY_SELECTORS:
            try:
                if not s.wait_for(sel, timeout=4000):
                    continue
                before = s.page.url
                s.page.click(sel)
                s.human_pause(1.5, 2.5)
                after = s.page.url
                has_body = bool(first_hit(s, _BODY_SELECTORS, timeout=6000))
                print(f"    {sel}")
                print(f"      before={before}")
                print(f"      after ={after}")
                print(f"      正文编辑器在: {has_body}")
                print("      截图:", s.screenshot("elig-after-click"))
                if not has_body:
                    # 打印页面上的 toast / 弹窗文字
                    toast = s.page.evaluate(
                        "() => [...document.querySelectorAll("
                        "'[class*=toast],[class*=Toast],[class*=dialog],"
                        "[class*=Dialog],[class*=tip]')]"
                        ".map(e => (e.textContent||'').trim())"
                        ".filter(t => t && t.length < 120).slice(0, 8)")
                    print("      页内提示:", toast)
                return 0
            except Exception as exc:  # noqa: BLE001
                print(f"    {sel} 失败: {type(exc).__name__}")
                continue
        print("    没点到任何入口")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
