"""候选路由: 从 redian 取选题列表"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from core import db
from sources import redian_source

router = APIRouter(tags=["candidates"])


def _row(c) -> dict:
    return {
        "article_id": c.article_id,
        "title": c.title,
        "url": c.url,
        "author": c.author,
        "score": c.score,
        "read_num": c.read_num,
        "swapped": c.swapped,
        "content_len": len(c.content or ""),
        "repost": c.repost,
        "res_repost": c.res_repost,
        "res_key": c.res_key,
        "publish_at": c.publish_at,
        "my_links": len(c.my_pan_urls),
        "pan_links": len(c.pan_urls),
    }


@router.get("/candidates")
def candidates(
    days: int = Query(7, ge=1, le=365),
    keyword: str = "",
    only_swapped: bool = True,
    limit: int = Query(40, ge=1, le=200),
) -> dict:
    done = db.processed_ids()
    try:
        cds = redian_source.list_candidates(
            days=days, only_swapped=only_swapped, keyword=keyword,
            limit=limit, exclude_ids=done,
        )
    except Exception as exc:  # noqa: BLE001
        # 云端候选失败必须让用户看见，不能悄悄回退到空库/旧库
        raise HTTPException(503, detail=f"候选获取失败: {str(exc)[:300]}") from exc
    return {
        "items": [_row(c) for c in cds],
        "total": len(cds),
        "excluded": len(done),
        "days": days,
        "only_swapped": only_swapped,
    }
