# -*- coding: utf-8 -*-
"""一次性诊断2:点问题卡片『写回答』后,宽口径 dump 编辑器候选结构。"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db.database import get_session_factory
from app.db.models import Account
from app.infra.browser import open_session

URL = "https://www.zhihu.com/question/1948476117431354079"

JS_WIDE = """() => {
  function vis(e) { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; }
  const pick = (sel) => [...document.querySelectorAll(sel)].map(e =>
    e.tagName + '.' + String(e.className).slice(0, 70) + ' vis=' + vis(e)).slice(0, 10);
  const out = {};
  out.editorish = pick("[class*='Editor'], [class*='editor']");
  out.answerish = pick("[class*='AnswerForm'], [class*='answerForm'], [class*='Write']");
  out.forms = pick('form');
  out.ta = pick('textarea');
  out.ce = pick('[contenteditable]');
  out.act = document.activeElement ? document.activeElement.tagName + '.' + String(document.activeElement.className).slice(0, 50) : '';
  out.toolbar = pick("[class*='toolbar'], [class*='Toolbar'], [aria-label*='加粗'], [title*='加粗']");
  out.pub = pick("button[class*='Publish'], .Button--blue");
  return out;
}"""


def main() -> int:
    db = get_session_factory()()
    acc = db.get(Account, 2)
    db.close()

    s = open_session(acc, platform="zhihu")
    with s:
        s.goto(URL)
        s.human_pause(3.0, 4.0)
        loc = s.page.locator("button:has-text('写回答')")
        cnt = loc.count()
        print("按钮数量:", cnt)
        if cnt > 1:
            loc.nth(1).click(timeout=8000)
        else:
            loc.first.click(timeout=8000)
        print("已点击问题卡片写回答")
        for i in range(12):
            time.sleep(1)
            info = s.page.evaluate(JS_WIDE)
            if info["ce"] or info["editorish"] or info["ta"] or info["forms"]:
                print(f"t={i+1}s 命中:")
                for k, v in info.items():
                    print(f"  {k}: {v}")
                break
            print(f"t={i+1}s 空 ce={info['ce']} editor={info['editorish']} form={info['forms']}")
        else:
            print("12 秒仍无。宽口径结果:")
            for k, v in info.items():
                print(f"  {k}: {v}")
        # 视口截图(不被整页压缩)
        p = s.page.screenshot(
            path=str(Path(__file__).resolve().parent.parent
                     / "data" / "screens" / "zhihu-probe-viewport-1108.png"))
        print("视口截图:", p)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
