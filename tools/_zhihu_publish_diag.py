#!/usr/bin/env python3
"""知乎发布全程诊断:填稿 → 点发布 → 每秒观测 URL/弹窗,截图取证。

目的:搞清点"发布"后页面到底发生什么(确认弹窗?点击没生效?报错?)。
**真发一条**素材(#8),但每一步都有截图和 DOM dump。
"""
import json
import sqlite3
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db.database import get_session_factory
from app.db.models import Account, Material
from app.infra.browser import first_hit, open_session

API = "http://127.0.0.1:9006/api/pipeline"
MATERIAL_ID = int(sys.argv[1]) if len(sys.argv) > 1 else 8


def main() -> int:
    # 素材
    db = get_session_factory()()
    acc = db.get(Account, 2)
    mat = db.get(Material, MATERIAL_ID)
    title, body = mat.title, mat.body
    db.close()
    print(f"素材#{MATERIAL_ID}: {title}")

    s = open_session(acc, platform="zhihu", headless=False)
    with s:
        s.goto("https://zhuanlan.zhihu.com/write")
        s.human_pause(3.0, 4.5)
        print("编辑器页:", s.page.url[:60])
        # 填标题
        tsel = first_hit(s, ("textarea[placeholder*='标题']",
                             ".WriteIndex-titleInput textarea",
                             "input[placeholder*='标题']"), timeout=8000)
        print("标题框:", tsel)
        s.human_type(tsel, title)
        s.human_pause(0.8, 1.5)
        # 填正文
        bsel = first_hit(s, ("div[contenteditable='true']",
                             ".public-DraftEditor-content"), timeout=8000)
        print("正文框:", bsel)
        s.human_type(bsel, body)
        s.move_mouse()
        s.human_pause(1.5, 2.5)
        print("填完 URL:", s.page.url)      # ← 关键:输入过程中 URL 变没变
        s.screenshot("diag-before-publish")
        # 点发布
        btn = first_hit(s, ("button:has-text('发布')",
                            "button:has-text('发布文章')"), timeout=5000)
        print("发布按钮:", btn)
        if btn:
            s.page.click(btn)
        # 逐秒观测 15 秒
        for i in range(15):
            time.sleep(1)
            u = s.page.url
            modals = s.page.evaluate("""() => {
              const out = [];
              document.querySelectorAll('.Modal, [role=dialog], '
                + '.Modal-wrapper').forEach(m => {
                const t = (m.textContent || '').trim().replace(/\\s+/g, ' ');
                const btns = [...m.querySelectorAll('button')]
                  .map(b => b.textContent.trim()).filter(Boolean);
                out.push(t.slice(0, 80) + ' || 按钮:' + btns.join(','));
              });
              return out;
            }""")
            print(f"{i+1}s url={u[:70]}  modal={modals}")
            if i in (2, 6):
                s.screenshot(f"diag-after-click-{i}s")
        s.screenshot("diag-final")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
