# -*- coding: utf-8 -*-
"""回填盘链的来源帖关联(pan_links.source_post_id)。

★ 为什么需要:2026-10-31 之前采集入库的盘链**没记**来源帖 —— 没有这层
  关联,"按标题对自有盘索引、重合直接建链去发"(pan_bridge._reuse_by_title)
  就无处取标题。本工具用"帖子正文/标题里含这条分享链接的特征串"把老数据
  的关联补回来。

★ 判据:盘链 URL 最后一段特征(如 `s/1AbCdEf...` 的 token)在
  `source_posts.snippet` 或 `title` 里出现过 ⇒ 认定该帖就是来源。
  幂等:已有关联的行不动;找不到的行不动(不猜)。

用法:
    python tools/backfill_link_source.py            # 只看会补多少(干跑)
    python tools/backfill_link_source.py --write    # 真正写库
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select  # noqa: E402

from app.db.database import get_session_factory  # noqa: E402
from app.db.models import PanLink, SourcePost  # noqa: E402


def _token(url: str) -> str:
    """取分享链接里的特征串:最后一段路径(去掉 ?pwd= 之类尾巴)。"""
    return (url or "").rstrip("/").rsplit("/", 1)[-1].split("?")[0]


def main(write: bool = False) -> None:
    with get_session_factory()() as db:
        posts = db.scalars(select(SourcePost)).all()
        fixed = 0
        for pan in db.execute(select(PanLink)).scalars():
            if pan.source_post_id is not None:
                continue
            token = _token(pan.origin_url)
            if len(token) < 8:
                continue
            for sp in posts:
                if token in (sp.snippet or "") or token in (sp.title or ""):
                    pan.source_post_id = sp.id
                    db.add(pan)
                    fixed += 1
                    break
        if write:
            db.commit()
        print(f"{'已写库' if write else '干跑(加 --write 生效)'}:"
              f" 本轮回填 {fixed} 条来源帖关联")


def func_count():
    from sqlalchemy import func

    return func.count(PanLink.id)


if __name__ == "__main__":
    main(write="--write" in sys.argv)
