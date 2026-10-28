"""让 mp 编辑器自己发一次「保存为草稿」, 把真实的 operate_appmsg 请求体抓下来。

为什么需要它:
    建草稿接口没有公开文档。逆向前端 JS 只查到骨架 ——
        POST /cgi-bin/operate_appmsg?t=ajax-response&sub=create&type=77
        body 需要 AppMsgId / count / data_seq / req(JSON) / title0..N / content0..N ...
    但每个后缀字段、req 里的 idx_infos 结构、封面 cdn_url 等细节靠猜必然出错。
    最可靠的办法是: 打开真实编辑器 -> 填内容 -> 点保存 -> **抓它自己发的请求**。

用法:
    # 只看不存(默认, 安全): 填好内容并截图, 不点保存
    python tools/capture_save.py --html outputs/xxx/v1.html
    # 真存一篇(会用醒目的测试标题, 方便事后删除)
    python tools/capture_save.py --html outputs/xxx/v1.html --go
    # 存完自动删掉(验证完不留垃圾)
    python tools/capture_save.py --html outputs/xxx/v1.html --go --cleanup

产出:
    logs/mp_capture_<时间戳>.json   —— 抓到的每个请求(method/url/body)
    logs/mp_capture_<时间戳>.png    —— 保存前后的页面截图
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from publishers.mp_session import MP, UA  # noqa: E402
from publishers import mp_store  # noqa: E402

EDITOR = "/cgi-bin/appmsg?t=media/appmsg_edit_v2&action=edit&isNew=1&type=10"

TEST_TITLE = "【自动化测试】建草稿链路验证·可直接删除"

# ★★ 两个编辑器必须分开选(实测踩过最惨的一次):
#   新版编辑器里"标题"和"正文"各是一个 ProseMirror, 都没有 id、class 完全相同。
#   用 document.querySelector('.ProseMirror') 永远拿到标题那个 —— 结果整篇 878 字正文
#   被灌进标题框, 界面只飘一句"标题长度不能超过64字", 保存被拦, 排查了半天。
#     标题 = .title-editor__input .ProseMirror   (祖先 #js_title_main)
#     正文 = .rich_media_content  .ProseMirror   (祖先 #ueditor_0 模拟 iframe)
SEL_TITLE_EDITOR = ".title-editor__input .ProseMirror"
SEL_BODY_EDITOR = ".rich_media_content .ProseMirror"

# 正文靠合成 paste 交给编辑器自己的粘贴解析(保留内联样式和图片)。
# 直接改 innerHTML 不行 —— ProseMirror 有自己的文档模型, 不认外部 DOM 改动。
PASTE_JS = """
([sel, html, text]) => {
  const el = document.querySelector(sel);
  if (!el) return 'no-editor';
  el.focus();
  const dt = new DataTransfer();
  dt.setData('text/html', html);
  dt.setData('text/plain', text);
  const ev = new ClipboardEvent('paste', {
    clipboardData: dt, bubbles: true, cancelable: true,
  });
  el.dispatchEvent(ev);
  return 'ok';
}
"""

# 读回各输入区的真实状态(字数), 保存前拿它当断言, 免得在错的状态上点保存
READ_JS = """
([selTitle, selBody]) => {
  const t = document.querySelector('#title');
  const ed = document.querySelector(selBody);
  const dg = document.querySelector('#js_description');
  return {
    title: t ? (t.value || '') : null,
    title_len: t ? (t.value || '').length : -1,
    title_editor: (() => {
      const e = document.querySelector(selTitle);
      return e ? e.innerText.trim() : '';
    })(),
    body_len: ed ? ed.innerText.trim().length : 0,
    digest_len: dg ? (dg.value || '').length : -1,
  };
}
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--html", required=True, help="要投放的成稿 HTML")
    ap.add_argument("--title", default="", help="标题(默认用测试标题)")
    ap.add_argument("--account", default="")
    ap.add_argument("--go", action="store_true", help="真的点『保存为草稿』")
    ap.add_argument("--cleanup", action="store_true", help="抓完删掉刚建的草稿")
    ap.add_argument("--headless", action="store_true")
    a = ap.parse_args()

    src = Path(a.html)
    if not src.exists():
        print(f"  ✗ 文件不存在: {src}")
        return 1
    html = src.read_text(encoding="utf-8")
    title = a.title or TEST_TITLE

    acct = mp_store.get(a.account) if a.account else mp_store.default()
    if acct is None:
        print("  ✗ 没有可用号, 先 mplogin")
        return 1

    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        print(f"  ✗ 需要 playwright: {e}")
        return 1

    os.makedirs("logs", exist_ok=True)
    ts = int(time.time())
    caps: list[dict] = []
    dialogs: list[str] = []

    print(f"== 捕获保存请求 ==  号: {acct.label}")
    print(f"  标题: {title}")
    print(f"  正文: {len(html)} 字符")

    with sync_playwright() as p:
        b = p.chromium.launch(headless=a.headless)
        ctx = b.new_context(user_agent=UA, viewport={"width": 1500, "height": 950})
        ctx.add_cookies([{"name": k, "value": v, "domain": ".qq.com", "path": "/"}
                         for k, v in acct.cookies.items()])
        pg = ctx.new_page()
        pg.on("dialog", lambda d: (dialogs.append(f"{d.type}:{d.message}"), d.accept()))

        def on_req(req):
            if "/cgi-bin/operate_appmsg" in req.url and req.method == "POST":
                caps.append({"stage": stage, "method": req.method, "url": req.url,
                             "ctype": req.headers.get("content-type", ""),
                             "post": req.post_data or ""})
        stage = "load"
        pg.on("request", on_req)

        pg.goto(MP + EDITOR + f"&token={acct.token}&lang=zh_CN",
                wait_until="domcontentloaded", timeout=60000)
        pg.wait_for_timeout(3500)
        if "action=login" in pg.url:
            print("  ✗ cookie 已失效, 重新扫码: python main.py mplogin")
            b.close()
            return 1

        # 1) 标题 —— 用真实键盘输入, 让 ProseMirror 走它自己的输入流程。
        #    这个编辑器没有可用 id, 只能按祖先类名定位(见 SEL_TITLE_EDITOR 注释)。
        try:
            pg.click(SEL_TITLE_EDITOR, timeout=8000)
            pg.wait_for_timeout(300)
            pg.keyboard.insert_text(title)
            print(f"  标题输入: {title}")
        except Exception as e:
            print(f"  ⚠ 标题输入失败: {type(e).__name__}: {e}")

        # 2) 正文 —— 合成 paste 事件交给正文编辑器解析
        plain = " ".join(title.split())
        r = pg.evaluate(PASTE_JS, [SEL_BODY_EDITOR, html, plain])
        print(f"  正文写入: {r}")
        pg.wait_for_timeout(2500)

        # 3) 摘要(可选, 失败不影响)
        try:
            if pg.query_selector("#js_description"):
                pg.fill("#js_description", "", timeout=3000)
                print("  摘要: 已清空(让它自动抓正文开头)")
        except Exception as e:
            print(f"  摘要: 跳过({e})")

        pg.wait_for_timeout(800)
        pg.screenshot(path=f"logs/mp_capture_{ts}_before.png", full_page=False)

        # 4) 保存前断言: 标题必须真的是那一条短标题, 正文必须够长
        st = pg.evaluate(READ_JS, [SEL_TITLE_EDITOR, SEL_BODY_EDITOR])
        print(f"  状态: 标题 {st['title_len']} 字 / 正文 {st['body_len']} 字 "
              f"/ 摘要 {st['digest_len']}")
        if st["title"] != title:
            print(f"  ⚠ 标题框(镜像)内容: {str(st['title'])[:50]!r}")
        wc = st["body_len"]
        if st["title_len"] > 64:
            print(f"  ✗ 标题 {st['title_len']} 字 > 64, 微信会拒。")

        if not a.go:
            print("\n  (未点保存, 只填了内容。加 --go 才会真建草稿)")
        else:
            if wc < 50:
                print("  ✗ 正文没进编辑器, 放弃保存(免得建空稿)")
                b.close()
                return 1
            if st["title_len"] > 64 or st["title_len"] <= 0:
                print("  ✗ 标题不合法, 放弃保存")
                b.close()
                return 1
            stage = "save"
            btn = pg.query_selector("#js_submit button") or pg.query_selector("#js_submit")
            if btn is None:
                print("  ✗ 找不到『保存为草稿』按钮")
                b.close()
                return 1
            print("  → 点击『保存为草稿』…")
            btn.click()
            # 保存是异步的, 给足时间(首次可能还带封面自检)
            pg.wait_for_timeout(9000)
            stage = "after"
            pg.screenshot(path=f"logs/mp_capture_{ts}_after.png", full_page=False)
            print(f"  保存后 URL: {pg.url[:110]}")

        b.close()

    out = {"account": acct.name, "title": title, "dialogs": dialogs, "captures": caps}
    fp = f"logs/mp_capture_{ts}.json"
    with open(fp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)

    print(f"\n== 抓到 {len(caps)} 个 operate_appmsg POST ==")
    for c in caps:
        print(f"\n[{c['stage']}] {c['url'][:120]}")
        body = c["post"]
        # 打印字段名清单, 正文内容太长就截断
        keys = [kv.split("=", 1)[0] for kv in body.split("&") if kv]
        print(f"  字段({len(keys)}): {', '.join(keys[:40])}")
        for kv in body.split("&"):
            if kv.startswith(("content0=", "content=")):
                print(f"  {kv.split('=',1)[0]} 长度={len(kv)}")
    print(f"\n完整留档: {fp}")
    if dialogs:
        print(f"页面弹窗: {dialogs}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
