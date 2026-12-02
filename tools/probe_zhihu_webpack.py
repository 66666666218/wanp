"""从知乎页面里取出 webpack 加密模块，直接调用得到权威签名。

思路：webpack 运行时会把 `__webpack_require__` 注入到我们自己 push 的
模块函数里，于是可以按模块 id 取到加密模块，用任意输入调用它。

★ 纯读：只在页面上下文里算数学，不发任何业务请求，不改任何数据。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import argparse  # noqa: E402
import json  # noqa: E402

from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Account  # noqa: E402

#: 先探测有哪些 webpack chunk 全局，以及能否抓到 require
JS_PROBE = r"""
() => {
  const keys = Object.keys(window).filter(k => /^webpackChunk/i.test(k));
  if (!keys.length) return {err: '没有 webpackChunk 全局'};

  let captured = null;
  const key = keys[0];
  try {
    window[key].push([[`zse_probe_${Date.now()}`], {}, function (req) { captured = req; }]);
  } catch (e) {
    return {err: 'push 失败: ' + e.message, keys};
  }
  if (!captured) return {err: '没抓到 __webpack_require__', keys};

  // 找出所有已定义模块 id，顺便看看哪个像加密模块
  const ids = Object.keys(captured.m || {});
  const interesting = ids.filter(id => {
    try {
      const m = captured(id);
      if (!m) return false;
      const s = Object.keys(m);
      return s.some(k => /encrypt|sign|zse|md5/i.test(k));
    } catch (e) { return false; }
  });
  return {keys, idCount: ids.length, interesting: interesting.slice(0, 20)};
}
"""

#: 调用候选模块，看能否算出 `2.0_` 开头的签名
JS_CALL = r"""
(moduleId) => {
  const keys = Object.keys(window).filter(k => /^webpackChunk/i.test(k));
  let captured = null;
  window[keys[0]].push([[`zse_probe2_${Date.now()}`], {}, function (req) { captured = req; }]);
  if (!captured) return {err: 'no require'};
  let m;
  try { m = captured(moduleId); } catch (e) { return {err: 'require 失败: ' + e.message}; }
  if (!m) return {err: '模块为空'};

  const out = {keys: Object.keys(m), types: {}, samples: {}};
  for (const k of Object.keys(m)) {
    const v = m[k];
    out.types[k] = typeof v;
    if (typeof v === 'function') {
      // 只抓函数体前 200 字符，判断是不是加密实现
      try { out.samples[k] = String(v).slice(0, 200); } catch (e) {}
    }
  }
  // 常见形态：default.encrypt / encrypt / ENCRYPT_VERSION
  const cand = m.default && typeof m.default === 'object' ? m.default : m;
  out.hasEncrypt = typeof cand.encrypt === 'function';
  out.hasVersion = typeof m.ENCRYPT_VERSION !== 'undefined' ? m.ENCRYPT_VERSION : null;
  if (out.hasEncrypt) {
    try {
      out.tryHello = cand.encrypt('hello');
      out.tryHelloType = typeof out.tryHello;
      if (out.tryHello && out.tryHello.then) out.tryHello = '<Promise>';
    } catch (e) { out.tryHello = 'ERR: ' + e.message; }
  }
  return out;
}
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", type=int, default=5)
    ap.add_argument("--module", default="", help="已知模块 id 时直接调用")
    args = ap.parse_args()

    from app.infra.browser import open_session

    with get_session_factory()() as db:
        acc = db.get(Account, args.account)
        if acc is None:
            print(f"✗ 账号 {args.account} 不存在")
            return 3

    with open_session(acc, platform="zhihu") as s:
        s.goto("https://www.zhihu.com/")
        s.human_pause(3.0, 4.0)

        print("① 探测 webpack 运行时…")
        probe = s.page.evaluate(JS_PROBE)
        print(json.dumps(probe, ensure_ascii=False)[:800])

        if probe.get("err"):
            return 4

        if args.module:
            ids = [args.module]
        else:
            ids = probe.get("interesting") or []
            # 补上 amadeus-rn 里引用的那两个 id
            ids = list(dict.fromkeys(ids + ["3+Qb", "n7uV"]))

        for mid in ids[:8]:
            print(f"\n② 尝试模块 {mid!r}")
            try:
                info = s.page.evaluate(JS_CALL, mid)
            except Exception as exc:                 # noqa: BLE001
                print(f"   异常 {type(exc).__name__}: {exc}")
                continue
            print("   " + json.dumps(info, ensure_ascii=False)[:700])

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
