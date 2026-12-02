# -*- coding: utf-8 -*-
"""用系统 HTTP 客户端验证知乎帖子是否公开可见。"""
import sys
sys.path.insert(0, r"D:\code\zidongfatieyanghao")

from app.infra.http import get
from app.infra.egress import request_context

ctx = request_context(None)
for pid in ("2101247664344059936", "2101248080096114278"):
    u = f"https://zhuanlan.zhihu.com/p/{pid}"
    try:
        r = get(ctx, u, timeout=12)
        text = getattr(r, "text", "") or ""
        title = ""
        if "<title>" in text:
            title = text.split("<title>")[1].split("</title>")[0][:60]
        print(f"{r.status_code}  {pid}  {title}")
    except Exception as exc:  # noqa: BLE001
        print(f"ERR  {pid}  {exc}")
