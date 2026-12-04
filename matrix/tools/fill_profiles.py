# -*- coding: utf-8 -*-
"""按 data/bios.md 把账号资料填到平台侧(当前支持知乎)。

## 为什么需要单独一个工具

`tools/gen_bios.py` 只负责**写文案**,文案躺在 data/bios.md 里没人执行。
两个知乎号的数据实测(2026-11-09):headline / description **双双为空** ——
一个连简介都没有的号,+ 关注/专栏/回答全空,是"裸号"最典型的特征之一。
平台侧画像分第一输入就是资料页,不填 = 白养。

## 为什么走浏览器 UI 而不是 PATCH /api/v4/people/me

知乎所有写接口都带 `x-zse-96` 签名(MSecurity),纯 HTTP 伪造签名等于
自己往风控脸上递证据。UI 操作走的是真人同一条链路,风险最低。

## 两个必须踩住的坑

1. **React 受控组件**:直接 `el.value = x` 不会触发 onChange,界面上看着
   改了、点保存提交的是旧值。必须用原型上的原生 setter 再派发 input 事件。
2. **保存要验证**:点完"保存"只代表点了按钮,不代表入库。收尾一律回读
   `/api/v4/me` 比对,不一致就报失败(不许假成功)。

用法:
    python tools/fill_profiles.py --account 2 --probe   # 只看页面结构
    python tools/fill_profiles.py --account 2 --dry     # 填但不保存
    python tools/fill_profiles.py --account 2           # 真填真保存
    python tools/fill_profiles.py --all                 # 全部平台/账号
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import select                        # noqa: E402

from app.db.database import get_session_factory      # noqa: E402
from app.db.models import Account, AccountEvent      # noqa: E402
from app.infra.browser import open_session           # noqa: E402

BIOS = ROOT / "data" / "bios.md"

#: 打开资料页后先把表单结构 dump 出来 —— 选择器不写死(知乎改版频繁),
#: 一律按"标签文字/占位符"定位。
_PROBE_JS = """() => {
  const fields = [...document.querySelectorAll('input, textarea')]
    .filter(e => e.offsetParent !== null)
    .map(e => ({
      tag: e.tagName.toLowerCase(),
      ph: e.placeholder || '',
      name: e.name || '',
      id: e.id || '',
      maxlen: e.maxLength > 0 ? e.maxLength : null,
      val: (e.value || '').slice(0, 40),
    }));
  const btns = [...document.querySelectorAll('button, [role=button]')]
    .filter(e => e.offsetParent !== null)
    .map(e => (e.textContent || '').trim())
    .filter(t => t && t.length <= 8);
  const labels = [...document.querySelectorAll('label, .SettingTitle, h2, h3')]
    .map(e => (e.textContent || '').trim()).filter(t => t && t.length <= 12);
  return {url: location.href, title: document.title,
          fields, btns: [...new Set(btns)], labels: [...new Set(labels)].slice(0, 20)};
}"""

#: 填一个受控输入框:原生 setter + input/change 双事件(React 才认)。
_FILL_JS = """(args) => {
  const {tag, match, value} = args;
  const els = [...document.querySelectorAll(tag)]
    .filter(e => e.offsetParent !== null);
  const hit = els.find(e => (e.placeholder || '').includes(match))
           || els.find(e => (e.getAttribute('aria-label') || '').includes(match));
  if (!hit) return {ok: false, reason: 'not-found:' + match};
  const proto = hit.tagName === 'TEXTAREA'
    ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
  hit.focus();
  setter.call(hit, value);
  hit.dispatchEvent(new Event('input', {bubbles: true}));
  hit.dispatchEvent(new Event('change', {bubbles: true}));
  return {ok: true, now: hit.value.slice(0, 60), maxlen: hit.maxLength};
}"""

#: 点按文字精确匹配的按钮(保存)。
_CLICK_JS = """(text) => {
  const btns = [...document.querySelectorAll('button, [role=button]')]
    .filter(e => e.offsetParent !== null);
  const hit = btns.find(e => (e.textContent || '').trim() === text);
  if (!hit) return {ok: false, reason: 'no-button:' + text};
  hit.click();
  return {ok: true};
}"""

_ME_JS = """async () => {
  const r = await fetch('/api/v4/me', {credentials: 'include',
    headers: {'Accept': 'application/json'}});
  if (!r.ok) return {ok: false, status: r.status};
  const d = await r.json();
  return {ok: true, name: d.name || '', headline: d.headline || '',
          description: d.description || '', token: d.url_token || ''};
}"""


# ----------------------------- 文案读取 -----------------------------

_SECTION = re.compile(r"^##\s+(\w+)\s+#(\d+)\s", re.M)


def load_bios() -> dict[tuple[str, int], dict[str, str]]:
    """解析 data/bios.md → {(platform, id): {headline, desc}}。"""
    if not BIOS.exists():
        return {}
    text = BIOS.read_text(encoding="utf-8")
    marks = list(_SECTION.finditer(text))
    out: dict[tuple[str, int], dict[str, str]] = {}
    for i, m in enumerate(marks):
        body = text[m.end(): marks[i + 1].start() if i + 1 < len(marks) else len(text)]
        hl = re.search(r"\*\*一句话介绍\(headline\)\*\*:\s*(.+)", body)
        ds = re.search(r"\*\*简介\*\*:\s*(.+)", body)
        out[(m.group(1).lower(), int(m.group(2)))] = {
            "headline": (hl.group(1).strip() if hl else ""),
            "desc": (ds.group(1).strip() if ds else ""),
        }
    return out


# ----------------------------- 单号执行 -----------------------------

def fill_zhihu(acc: Account, bio: dict[str, str], *,
               dry: bool, probe: bool, show: bool) -> tuple[bool, str]:
    name = acc.nickname or acc.label
    if acc.state in ("need_verify",):
        print(f"[{name}] 状态 need_verify(待手机验证),先不碰资料页")
        # 不 return:资料页是独立路径,验证墙主要卡回答/发布。交给下面真跑试一次。
    with open_session(acc, platform="zhihu", headless=not show) as s:
        if not s.goto("https://www.zhihu.com/settings/profile"):
            return False, "资料页打不开"
        s.human_pause(2.0, 3.2)
        if "signin" in (s.page.url or ""):
            return False, "登录态失效,跳到登录页"
        info = s.page.evaluate(_PROBE_JS)
        if probe:
            print(json.dumps(info, ensure_ascii=False, indent=2))
            return True, "probe-only"
        before = s.page.evaluate(_ME_JS)
        print(f"[{name}] 改前: headline={before.get('headline')!r} "
              f"desc={before.get('description')!r}")
        changed = []
        for tag, match, key, label in (("input", "一句话", "headline", "一句话介绍"),
                                       ("textarea", "简介", "desc", "个人简介")):
            val = (bio.get(key) or "").strip()
            if not val:
                continue
            r = s.page.evaluate(_FILL_JS, {"tag": tag, "match": match, "value": val})
            print(f"[{name}] 填{label}: {r}")
            if not r.get("ok"):
                return False, f"找不到{label}输入框({r.get('reason')})"
            changed.append(key)
            s.human_pause(0.6, 1.4)
        if not changed:
            return False, "bios.md 里没有这个号的文案"
        if dry:
            now = s.page.evaluate(_ME_JS)
            print(f"[{name}] dry-run 结束(未保存),页面值已改但后端仍是 "
                  f"headline={now.get('headline')!r}")
            return True, "dry-run"
        r = s.page.evaluate(_CLICK_JS, "保存")
        if not r.get("ok"):
            # 有的版本按钮叫"保存修改"
            r = s.page.evaluate(_CLICK_JS, "保存修改")
        if not r.get("ok"):
            buttons = [b for b in info.get("btns", []) if "保存" in b]
            return False, f"没找到保存按钮(可选项:{buttons})"
        s.human_pause(2.5, 4.0)
        after = s.page.evaluate(_ME_JS)
        print(f"[{name}] 改后: headline={after.get('headline')!r} "
              f"desc={after.get('description')!r}")
        ok = (after.get("headline") or "").strip() == bio["headline"].strip()
        if bio.get("desc"):
            ok = ok and (after.get("description") or "").strip() == bio["desc"].strip()
        if not ok:
            return False, "保存后回读不一致(可能被审核/字数限制/未真正提交)"
        try:
            with get_session_factory()() as db:
                db.add(AccountEvent(account_id=acc.id, kind="profile_fill",
                                    note=f"资料已填: headline/desc {len(bio['headline'])}/{len(bio['desc'] or '')} 字"))
                db.commit()
        except Exception as exc:              # noqa: BLE001 - 记账失败不算失败
            print(f"[{name}] 记账失败:{exc}")
        return True, "ok"


_FILLERS = {"zhihu": fill_zhihu}


def main() -> int:
    ap = argparse.ArgumentParser(description="把 bios.md 的文案填到平台资料页")
    ap.add_argument("--account", type=int, action="append", default=[],
                    help="账号 id,可重复")
    ap.add_argument("--all", action="store_true", help="全部启用账号")
    ap.add_argument("--dry", action="store_true", help="填但不点保存")
    ap.add_argument("--probe", action="store_true", help="只 dump 页面结构")
    ap.add_argument("--show", action="store_true", help="有头窗口(默认无头)")
    a = ap.parse_args()

    bios = load_bios()
    with get_session_factory()() as db:
        q = select(Account).where(Account.enabled.is_(True)).order_by(Account.id)
        accs = db.scalars(q).all()
        if a.account:
            accs = [x for x in accs if x.id in a.account]
        elif not a.all:
            print("请给 --account <id> 或 --all")
            return 2
        results = []
        for acc in accs:
            fn = _FILLERS.get(acc.platform)
            if fn is None:
                print(f"#{acc.id} {acc.platform}: 该平台暂无填资料实现,跳过")
                continue
            bio = bios.get((acc.platform, acc.id)) or {}
            if not bio:
                print(f"#{acc.id} {acc.platform}: bios.md 里没有文案,跳过")
                continue
            try:
                ok, msg = fn(acc, bio, dry=a.dry, probe=a.probe, show=a.show)
            except Exception as exc:          # noqa: BLE001
                ok, msg = False, f"{type(exc).__name__}: {exc}"
            results.append((acc.id, acc.platform, acc.nickname or acc.label, ok, msg))
            print(f"#{acc.id} {acc.platform} {acc.nickname or acc.label}: "
                  f"{'OK' if ok else 'FAIL'} {msg}")

    bad = [r for r in results if not r[3]]
    print(f"\n合计 {len(results)} 个账号,成功 {len(results) - len(bad)},失败 {len(bad)}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
