"""用抓到的真实 multipart 模板, 走纯 HTTP 建一篇草稿(验证可行性)。

背景: 之前三套 urlencoded 方案全部失败(ret=200040/200002), 真正原因是
      保存请求用的是 **multipart/form-data** —— urlencoded 发过去, 服务端
      一个字段都收不到, 只能返回参数错误。

做法: 把 capture_save.py 抓到的 129 个字段当模板, 只替换
      title0 / content0 / digest0 / author0, 其余保持原值(它们是编辑器
      必须回传的完整状态, 少一个都可能被拒)。

用法:
    python tools/try_replay.py --html <成稿.html> [--title 标题] [--delete]
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from publishers.mp_session import MP, session_from  # noqa: E402
from publishers import mp_store  # noqa: E402

CREATE_URL = "/cgi-bin/operate_appmsg"


def parse_multipart(ctype: str, body: str) -> list[tuple[str, str]]:
    """把抓到的 multipart body 还原成有序 (name, value) 列表。"""
    m = re.search(r"boundary=(.+)", ctype)
    if not m:
        raise ValueError("没有 boundary")
    bnd = m.group(1).strip()
    out: list[tuple[str, str]] = []
    for part in body.split("--" + bnd):
        part = part.strip()
        if not part or part == "--":
            continue
        mm = re.search(r'name="([^"]+)"', part)
        if not mm:
            continue
        val = part.split("\r\n\r\n", 1)[1] if "\r\n\r\n" in part else ""
        out.append((mm.group(1), val.rstrip("\r\n-").rstrip()))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--html", required=True)
    ap.add_argument("--title", default="")
    ap.add_argument("--digest", default="")
    ap.add_argument("--author", default="")
    ap.add_argument("--capture", default="", help="用哪份抓包做模板(默认最新)")
    ap.add_argument("--delete", action="store_true", help="建完立刻删掉(只验证接口)")
    ap.add_argument("--clean-derived", action="store_true",
                    help="清空 compose_info0 / copyright_img_list0 这类派生字段")
    a = ap.parse_args()

    html = Path(a.html).read_text(encoding="utf-8")
    title = a.title or "【自动化测试】HTTP复现验证·可直接删除"

    # 找模板
    cp = a.capture or sorted(glob.glob("logs/mp_capture_*.json"))[-1]
    d = json.load(open(cp, encoding="utf-8"))
    tpl = None
    for c in d["captures"]:
        if "sub=create" in c["url"]:
            tpl = c
            break
    if not tpl:
        print("✗ 抓包里没有 sub=create, 先跑 tools/capture_save.py --go")
        return 1
    print(f"模板: {cp}")

    fields = parse_multipart(tpl["ctype"], tpl["post"])
    print(f"模板字段: {len(fields)} 个")

    # 替换关键字段
    repl = {
        "title0": title,
        "content0": html,
        "digest0": a.digest,
        "author0": a.author,
    }
    if a.clean_derived:
        # 这两个字段是编辑器从正文派生的, 模板里带着上一篇的旧数据。
        # 清成空结构, 看服务端能不能自己重建。
        repl["compose_info0"] = '{"list":[]}'
        repl["copyright_img_list0"] = '{"max_width":586,"img_list":[]}'
        repl["req"] = ('{"idx_infos":[{"save_old":0,"cps_info":{"cps_import":0},'
                       '"red_packet_cover_list":{},"podcast_task_info":null,'
                       '"love_like_style_info":{"style":0},"claim_source":{},'
                       '"line_info":{"is_appmsg_flag":0,"scene":2},'
                       '"window_product":{},"link_info":{},"appmsg_link":{},'
                       '"weapp_link":{},"topic_card":{},"yqj_info":{},'
                       '"ai_pic_info":{"ai_pic_id":[]},'
                       '"single_video_snap_card":{},"product_activity":{},'
                       '"footer_gift_activity":{},"footer_common_shops":[],'
                       '"location":{}}],"appmsg_id":0,"is_use_flag":0,'
                       '"template_version":"81108510"}')
    got = set()
    out: list[tuple[str, str]] = []
    for k, v in fields:
        if k in repl:
            out.append((k, repl[k]))
            got.add(k)
        else:
            out.append((k, v))
    for k, v in repl.items():
        if k not in got:
            out.append((k, v))

    acct = mp_store.default()
    if acct is None:
        print("✗ 没有可用号")
        return 1
    s = session_from(acct)

    # 用 files= 强制走 multipart; 值是 (None, str) 表示不带文件名
    files = {k: (None, v) for k, v in out}
    q = {"t": "ajax-response", "sub": "create", "type": "77",
         "token": acct.token, "lang": "zh_CN"}
    print(f"POST {CREATE_URL}  type=77  multipart/{len(files)} 字段")
    r = s.post(MP + CREATE_URL, params=q, files=files, timeout=90)
    print(f"HTTP {r.status_code}  响应 {len(r.text)} 字节")
    try:
        js = r.json()
    except Exception:
        print("非 json:", r.text[:300])
        return 1
    print("base_resp:", js.get("base_resp"))
    aid = js.get("appMsgId") or js.get("appmsgid")
    print("appMsgId:", aid)
    if js.get("base_resp", {}).get("ret") == 0 and aid:
        print(f"\n✓ 成功, 草稿 id = {aid}")
        if a.delete:
            from publishers import mp_draft
            rr = mp_draft.delete_draft(acct, str(aid))
            print(f"删除: ok={rr.ok} {rr.error}")
        return 0
    print("\n✗ 失败")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
