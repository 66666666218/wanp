"""直接调用知乎页面里的 `__g._encrypt`（WebAssembly）拿权威签名结果。

为什么值得做：签名对不对有两个变量（算法 / 原文构造）。页面里的
`__g._encrypt` 是线上真正用的那个实现，用它做基准，就能把两个变量分开。

★ 纯读：只算数学，不发业务请求。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import argparse  # noqa: E402
import json  # noqa: E402

from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Account  # noqa: E402

JS = r"""
() => {
  const out = {};
  out.typeof_g = typeof __g;
  out.typeof_encrypt = (typeof __g !== 'undefined') ? typeof __g._encrypt : 'n/a';
  if (out.typeof_encrypt === 'function') {
    const cases = ['hello', 'abc', '', 'd41d8cd98f00b204e9800998ecf8427e'];
    out.cases = {};
    for (const c of cases) {
      try { out.cases[c] = __g._encrypt(encodeURIComponent(c)); }
      catch (e) { out.cases[c] = 'ERR: ' + e.message; }
    }
  }
  // 顺便看看有没有别的入口
  out.g_keys = (typeof __g !== 'undefined') ? Object.keys(__g).slice(0, 30) : [];
  return out;
}
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", type=int, default=5)
    args = ap.parse_args()

    from app.infra.browser import open_session

    with get_session_factory()() as db:
        acc = db.get(Account, args.account)
        if acc is None:
            print(f"✗ 账号 {args.account} 不存在")
            return 3

    with open_session(acc, platform="zhihu") as s:
        s.goto("https://www.zhihu.com/")
        s.human_pause(3.0, 4.5)

        # ★ `__g` 是懒加载的：页面不发 API 请求就不会初始化 wasm。
        #   先滚动制造请求，再等它加载完。
        for _ in range(2):
            try:
                s.page.mouse.wheel(0, 1600)
            except Exception:                        # noqa: BLE001
                pass
            s.human_pause(1.8, 2.6)

        res = s.page.evaluate(JS)

    print(json.dumps(res, ensure_ascii=False, indent=1))

    if res.get("typeof_encrypt") == "function":
        Path("data/tmp/encrypt_probe.json").write_text(
            json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
        print("\n已存 data/tmp/encrypt_probe.json")
        return 0
    print("\n✗ 页面里拿不到 __g._encrypt")
    return 4


if __name__ == "__main__":
    raise SystemExit(main())
