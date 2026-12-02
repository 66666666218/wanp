# -*- coding: utf-8 -*-
"""一次性诊断(2026-11-09 试水后):横幅阴性但编辑器不挂载,判墙还是判漂?

只读探测,不发布不写正文。复用 1108 校准思路:
1) 进问题页先抓横幅(四关键词 + 额外扫可见短文本条)
2) 点问题卡片的『写回答』(最后一个)
3) 15s 内宽口径轮询编辑器挂载
4) 视口截图取证
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db.database import get_session_factory
from app.db.models import Account
from app.infra.browser import open_session

URL = "https://www.zhihu.com/question/1948476117431354079"

JS_BANNER = """() => {
  const kws = ['请进行安全验证','安全验证','异常行为','反作弊','限制使用',
               '网络环境或行为异常'];
  const hits = kws.filter(k => (document.body.innerText || '').includes(k));
  return hits;
}"""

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
  out.modal = pick(".Modal, [role='dialog']");
  out.avatar = pick(".AppHeader-profile, img.Avatar[width='30']");
  return out;
}"""


def main() -> int:
    db = get_session_factory()()
    acc = db.get(Account, 2)
    db.close()

    s = open_session(acc, platform="zhihu")
    with s:
        print("== 首页探针 ==")
        s.goto("https://www.zhihu.com/")
        s.human_pause(2.5, 3.5)
        print("首页横幅命中:", s.page.evaluate(JS_BANNER))
        print("== 进问题页 ==")
        s.goto(URL)
        s.human_pause(3.0, 4.5)
        print("问题页URL:", s.page.url)
        print("问题页横幅命中:", s.page.evaluate(JS_BANNER))
        print("问题页横幅命中(等3s再查):", (s.human_pause(2.5, 3.5) or
              s.page.evaluate(JS_BANNER)))
        loc = s.page.locator("button:has-text('写回答')")
        cnt = loc.count()
        print("写回答按钮数量:", cnt)
        if cnt == 0:
            s.page.screenshot(path=str(Path(__file__).resolve().parent.parent
                               / "data" / "screens" / "zhihu-probe-1109-nobtn.png"))
            print("无按钮,截图 zhihu-probe-1109-nobtn.png")
            return 1
        (loc.nth(cnt - 1) if cnt > 1 else loc.first).click(timeout=8000)
        print("已点问题卡片写回答")
        info = {}
        for i in range(15):
            time.sleep(1)
            info = s.page.evaluate(JS_WIDE)
            if info["ce"] or info["editorish"] or info["ta"]:
                print(f"t={i+1}s 编辑器挂载命中:")
                for k, v in info.items():
                    print(f"  {k}: {v}")
                break
            if i in (2, 6, 10, 14):
                print(f"t={i+1}s 空 ce={info['ce']} editor={info['editorish']} "
                      f"ta={info['ta']} form={info['forms']} modal={info['modal']}")
        else:
            print("15s 仍无编辑器。宽口径结果:")
            for k, v in info.items():
                print(f"  {k}: {v}")
            print("此时横幅命中:", s.page.evaluate(JS_BANNER))
        p = s.page.screenshot(path=str(Path(__file__).resolve().parent.parent
                               / "data" / "screens" / "zhihu-probe-viewport-1109.png"))
        print("视口截图:", p)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
