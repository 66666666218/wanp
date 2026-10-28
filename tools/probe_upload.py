"""探 mp 后台「传正文图」的真实接口(一次性排障工具, 不参与主流程)。

为什么要它: 建草稿时 `cdn_url0` 和正文 `<img>` 都必须是微信 CDN 的地址,
本地文件要先传到图床。`mp_draft.upload_image` 原先用的 `/cgi-bin/uploadimg2img`
只带 `t=ajax-response&token=..`, 实测返回 **HTML**(不是 JSON), 说明参数缺了
`action` 之类的必填项, 或者端点根本不对。

用法:
    python tools/probe_upload.py --account 2
    python tools/probe_upload.py --account 2 --img outputs/_cards/x/01_内容速览.jpg

逐个候选端点/参数组合试, 打印 状态码 + 前 200 字符, 谁返回 JSON 且带 url 谁就是对的。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from publishers import mp_store                     # noqa: E402
from publishers.mp_session import MP, session_from  # noqa: E402

CANDIDATES = [
    # (路径, 查询参数, 表单字段)
    ("/cgi-bin/uploadimg2img", {"t": "ajax-response", "action": "uploadimage"},
     {"imgcount": 1}),
    ("/cgi-bin/uploadimg2img", {"action": "uploadimage"}, {"imgcount": 1}),
    ("/cgi-bin/uploadimg2img", {"t": "ajax-response"}, {"imgcount": 1}),
    ("/cgi-bin/filetransfer", {"action": "upload_material", "t": "ajax-response",
                               "f": "json"}, {"id": "0", "name": "", "type": "image",
                                             "size": "", "fileid": "0"}),
    ("/cgi-bin/uploadmaterial", {"action": "uploadimage", "t": "ajax-response",
                                 "f": "json"}, {}),
    ("/cgi-bin/operate_appmsg", {"t": "ajax-response", "sub": "checkeditimg"},
     {}),
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", type=int, default=2)
    ap.add_argument("--img", default="")
    a = ap.parse_args()

    acct = mp_store.get(a.account) or mp_store.default()
    if not (acct and acct.configured):
        print(f"✗ 账号 {a.account} 没有可用登录态, 先 python main.py mplogin")
        return 1
    print(f"账号: {acct.name} (bizuin={acct.bizuin})")

    if a.img:
        p = Path(a.img)
    else:
        cards = sorted(ROOT.glob("outputs/_cards/*/*.jpg"))
        if not cards:
            print("✗ 没有测试图, 用 --img 指定一个")
            return 1
        p = cards[0]
    img = p.read_bytes()
    print(f"测试图: {p} ({len(img)} 字节)\n")

    s = session_from(acct)
    good = []
    for path, params, data in CANDIDATES:
        q = dict(params)
        q["token"] = acct.token
        q["lang"] = "zh_CN"
        try:
            r = s.post(MP + path, params=q, files={"file": (p.name, img, "image/jpeg")},
                       data=data, timeout=45)
        except Exception as e:  # noqa: BLE001
            print(f"[ERR] {path} {params} → {type(e).__name__}: {e}")
            continue
        body = r.text
        head = body[:200].replace("\n", " ")
        try:
            js = json.loads(body)
            ret = (js.get("base_resp") or {}).get("ret")
            url = js.get("url") or js.get("cdn_url") or ""
            tag = "JSON"
            print(f"[{tag}] {path} {params}\n      HTTP {r.status_code} ret={ret} url={url[:70]}")
            if ret == 0 and url:
                good.append((path, params))
        except Exception:  # noqa: BLE001
            print(f"[HTML] {path} {params}\n      HTTP {r.status_code} {head}")

    print("\n== 可用组合 ==")
    if not good:
        print("  无。需要打开浏览器 F12, 在编辑器里拖一张图进正文, Network 里看真实请求。")
        return 1
    for path, params in good:
        print(f"  {path}  params={params}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
