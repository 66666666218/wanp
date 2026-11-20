"""从抓包生成 publishers/mp_create_fields.py(建草稿的 127 字段模板)。

一次性工具: 只有在微信改了建草稿字段时才需要重跑。
重跑方式:
    1) python tools/capture_save.py --html <任意成稿.html> --go
    2) python tools/gen_create_fields.py
"""
import glob
import json
import re

# 每次请求都必须换掉/清空的字段
PER_REQUEST = {
    "token": "",
    "random": "",
    "fingerprint": "",      # 按号派生, 见 mp_draft._fingerprint(多号不能共用)
    "AppMsgId": "",
    "title0": "",
    "author0": "",
    "digest0": "",
    "content0": "",
    "compose_info0": '{"list":[]}',
    "copyright_img_list0": '{"max_width":586,"img_list":[]}',
    "req": ('{"idx_infos":[{"save_old":0,"cps_info":{"cps_import":0},'
            '"red_packet_cover_list":{},"podcast_task_info":null,'
            '"love_like_style_info":{"style":0},"claim_source":{},'
            '"line_info":{"is_appmsg_flag":0,"scene":2},'
            '"window_product":{},"link_info":{},"appmsg_link":{},'
            '"weapp_link":{},"topic_card":{},"yqj_info":{},'
            '"ai_pic_info":{"ai_pic_id":[]},'
            '"single_video_snap_card":{},"product_activity":{},'
            '"footer_gift_activity":{},"footer_common_shops":[],'
            '"location":{}}],"appmsg_id":0,"is_use_flag":0,'
            '"template_version":"81108510"}'),
}


def parse_multipart(ctype, body):
    bnd = re.search(r"boundary=(.+)", ctype).group(1).strip()
    out = []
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


def main():
    cp = sorted(glob.glob("logs/mp_capture_*.json"))[-1]
    d = json.load(open(cp, encoding="utf-8"))
    tpl = None
    for c in d["captures"]:
        if "sub=create" in c["url"]:
            tpl = c
            break
    if not tpl:
        raise SystemExit("抓包里没有 sub=create, 先跑 capture_save.py --go")

    fields = parse_multipart(tpl["ctype"], tpl["post"])
    lines = [
        '"""建草稿(operate_appmsg sub=create type=77)的完整字段模板 —— 自动生成, 勿手改。',
        "",
        "来源: 2026-10-21 用真实公众号(号A)在后台编辑器里点『保存为草稿』,",
        "      抓下它自己发出的 multipart 请求, 共 %d 个字段, 逐字段照抄。" % len(fields),
        "",
        "★ 为什么必须是 multipart: 之前按网上文章用 application/x-www-form-urlencoded 发,",
        "  三套字段组合全部返回 ret=200040 / 200002 —— 服务端一个字段都收不到。",
        "  换成 multipart 后一次通过(ret=0)。这是本项目最贵的一条教训。",
        "",
        "★ 为什么字段要全带: 编辑器保存时会把整篇文章的完整状态回传(含封面、评论开关、",
        "  原创声明、合集、广告位等上百个字段)。只发 title/content 会被判参数不合法。",
        "",
        "★ 每次请求必须重算的字段见 PER_REQUEST, 其余保持原值即可。",
        "",
        "重新生成: python tools/capture_save.py --html <成稿.html> --go && python tools/gen_create_fields.py",
        '"""',
        "",
        "from __future__ import annotations",
        "",
        "# 每次请求都要替换/清空的字段(其余字段是编辑器状态, 原样回传即可)",
        "PER_REQUEST = " + repr(list(PER_REQUEST)) + "",
        "",
        "# 有序字段模板 —— 顺序与真实请求一致(服务端不要求有序, 但保持有序便于比对)",
        "TEMPLATE: list[tuple[str, str]] = [",
    ]
    for k, v in fields:
        v = PER_REQUEST.get(k, v)
        lines.append(f"    ({k!r}, {v!r}),")
    lines.append("]")
    lines.append("")
    lines.append("# 便捷查表")
    lines.append("DEFAULTS: dict[str, str] = dict(TEMPLATE)")
    lines.append("")

    p = "publishers/mp_create_fields.py"
    open(p, "w", encoding="utf-8").write("\n".join(lines))
    print(f"已生成 {p}: {len(fields)} 个字段, 其中 {len(PER_REQUEST)} 个每次重算")


if __name__ == "__main__":
    main()
