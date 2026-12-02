# -*- coding: utf-8 -*-
"""端到端验证:改名之后再建分享,链上的 title 是不是真的干净了。

为什么必须验这一步:
  `clean_promo_name` 洗得对、`rename_file` 改得动,都不等于"读者点开看到的名字
  干净" —— 夸克分享的 title 是**建链那一刻的目录名快照**,建完再改就晚了。
  所以真正要证明的是:**先改名、再建链**,token 接口返回的 title 是干净名。

安全边界:
  · 用**空目录**做样本(不占空间、不碰真实资源);
  · 用完先删分享(否则留一条公开链),再删目录;
  · 全程只在一个临时 fid 上操作。

用法: python -X utf8 tools/_quark_share_title_probe.py
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services.pan_accounts import primary_cookie  # noqa: E402
from app.services.pan_bridge import clean_promo_name  # noqa: E402
from vendor.quark_transfer import QuarkTransfer  # noqa: E402

DIRTY = "probe分享【公众号：测试号】"


def share_title(q, url: str) -> str:
    """读分享的 title(夸克 token 接口;这里直接走 requests,免得起会话状态)。"""
    sid = url.rstrip("/").split("/")[-1]
    r = q._request("POST", "/1/clouddrive/share/sharepage/token",
                   json={"pwd_id": sid, "passcode": ""})
    return str((r.get("data") or {}).get("title") or "")


def main() -> int:
    ck = primary_cookie("quark")
    if not ck:
        print("✗ 无夸克 cookie")
        return 1
    q = QuarkTransfer(ck)

    fid = q._mk_dir("0", DIRTY)
    print(f"[1] 建脏名目录 {DIRTY!r} → {fid}")

    clean = clean_promo_name(DIRTY)
    print(f"[2] 清洗规则:{DIRTY!r} → {clean!r}")
    ok_rename = q.rename_file(fid, clean)
    print(f"[3] 改名:{'成功' if ok_rename else '失败'}")
    time.sleep(2)

    share = q.share_fids([fid], title=clean)
    url = share["share_url"]
    print(f"[4] 已建分享:{url}")

    time.sleep(1)
    title = share_title(q, url)
    print(f"[5] 分享 title(读者看到的):{title!r}")

    # 清理:先删分享,再删目录
    try:
        q._request("POST", "/1/clouddrive/share/delete",
                   json={"share_ids": [share.get("share_id")]})
        print("[6] 分享已删除")
    except Exception as exc:  # noqa: BLE001
        print(f"[6] ⚠ 删分享失败(需手工清理):{str(exc)[:90]}")
    d = q.delete_files([fid])
    print(f"[7] 目录清理:{d.get('message')}")

    good = ok_rename and bool(title) and title == clean
    print("结论:", "✓ 改名后分享标题是干净名" if good
          else f"✗ 标题仍为 {title!r}")
    return 0 if good else 2


if __name__ == "__main__":
    raise SystemExit(main())
