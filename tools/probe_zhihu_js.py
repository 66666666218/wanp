"""在知乎页面里定位真正生成 `x-zse-96` 的 JS 代码。

做法：拿页面已加载的资源清单，逐个取回文本，搜 `x-zse-96`，把命中处
前后文摘回来。纯读 —— 不触发任何写接口。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import argparse  # noqa: E402
import json  # noqa: E402

from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Account  # noqa: E402

JS_TMPL = r"""
async () => {
  const urls = performance.getEntriesByType('resource')
      .map(e => e.name)
      .filter(u => /\.js(\?|$)/.test(u));
  const hits = [];
  for (const u of urls) {
    try {
      const r = await fetch(u);
      if (!r.ok) continue;
      const txt = await r.text();
      const KEY = __KEYWORD__;
      let i = txt.indexOf(KEY);
      if (i < 0) continue;
      hits.push({
        url: u,
        size: txt.length,
        ctx: txt.slice(Math.max(0, i - 1200), i + 500),
      });
    } catch (e) { /* 跨域/网络失败就跳过 */ }
  }
  return {total: urls.length, hits: hits};
}
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", type=int, default=5)
    ap.add_argument("--out", default="data/tmp/zhihu_js_hits.json")
    ap.add_argument("--keyword", default="x-zse-96")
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
        js = JS_TMPL.replace("__KEYWORD__", json.dumps(args.keyword))
        data = s.page.evaluate(js)

    hits = data.get("hits") or []
    print(f"扫描 JS 资源 {data.get('total')} 个，命中 {len(hits)} 个")
    if hits:
        Path(args.out).write_text(
            json.dumps(hits, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"已存 {args.out}")
        for h in hits:
            print(f"  {h['size']:>9} 字节  {h['url'][:90]}")
    return 0 if hits else 4


if __name__ == "__main__":
    raise SystemExit(main())
