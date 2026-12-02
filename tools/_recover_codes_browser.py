#!/usr/bin/env python3
"""缺码链一次性恢复(2026-11-04):用真浏览器回源抓全文,回挖提取码。

背景:201 条链卡"缺提取码",全部来自 7 个知乎源帖;采集端只存了
excerpt(正文截断在"通过网盘分享的文件:"处,码在截断之后),库内文本
挖不到;知乎网页端匿名/纯 cookie requests 一律 403,必须真浏览器。

做法:对 7 个源帖逐个用知乎号的浏览器档案开页,取 body innerText,
跑 pan_codes.code_for_link(share id 定位 + 链后窗口,**不猜**)给该源帖
名下每条缺码链取码;取到就回填 src_pwd 并复位重试(status=pending)。

用法:py -X utf8 tools/_recover_codes_browser.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def main() -> int:
    from sqlalchemy import func, or_, select

    from app.adapters.base import get_adapter
    from app.db.database import get_session_factory
    from app.db.models import Account, PanLink, SourcePost
    from app.infra.browser import open_session
    from app.services.pan_codes import code_for_link

    db = get_session_factory()()
    src_rows = db.execute(
        select(SourcePost.id, SourcePost.origin_url, func.count(PanLink.id))
        .join(PanLink, PanLink.source_post_id == SourcePost.id)
        .where(PanLink.status == "failed",
               PanLink.dead_reason.like("缺提取码%"),
               or_(PanLink.src_pwd.is_(None), PanLink.src_pwd == ""))
        .group_by(SourcePost.id)).all()
    print(f"待恢复源帖:{len(src_rows)} 个")
    if not src_rows:
        return 0

    acc = db.query(Account).filter(
        Account.platform == "zhihu", Account.enabled.is_(True)).first()
    if acc is None:
        print("!! 没有启用的知乎账号(浏览器档案)")
        return 1
    ad = get_adapter("zhihu")
    fixed = 0

    with open_session(acc, platform="zhihu") as s:
        for sid, url, n_links in src_rows:
            if not s.goto(url):
                print(f"源帖#{sid} 打不开:{url[:60]}")
                continue
            try:
                text = s.page.inner_text("body")
            except Exception as exc:  # noqa: BLE001
                print(f"源帖#{sid} 取正文失败:{type(exc).__name__}")
                continue
            links = db.scalars(
                select(PanLink).where(
                    PanLink.source_post_id == sid,
                    PanLink.status == "failed",
                    PanLink.dead_reason.like("缺提取码%"),
                    or_(PanLink.src_pwd.is_(None), PanLink.src_pwd == ""))).all()
            got = 0
            for pan in links:
                code = code_for_link(text, pan.origin_url or "")
                if not code:
                    continue
                pan.src_pwd = code[:16]
                pan.status = "pending"
                pan.dead_reason = ""      # NOT NULL 列,清死因用空串
                pan.tries = 0
                got += 1
            db.commit()
            fixed += got
            print(f"源帖#{sid}(链x{n_links}):正文 {len(text)} 字,补码 {got} 条")
            import random
            import time
            time.sleep(random.uniform(3, 6))

    print(f"\n共补码 {fixed} 条(其余为源帖已删码或链接真心失效)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
