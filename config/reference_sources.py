"""外部跨平台参考源 —— 小红书等 redian 里没有的数据，改这里就能接。

## 为什么单独一个文件

redian 有抖音/B站/微博的采集，但**没有小红书的内容表**。如果你的小红书采集
在别的项目里（自建爬虫、第三方导出、素材库），按下面的契约挂上即可，
不需要改 `sources/reference.py`。

## 契约（只有两条）

1. `sql` 按固定顺序返回 **5 列**：

       title, author, heat, url, published_at

   - `title`       : 标题/笔记标题（必填）
   - `author`      : 作者名（可空）
   - `heat`        : 热度数字（点赞/收藏/评论，可空；用于排序和展示）
   - `url`         : 原帖链接（可空；**只会用于内部定位，不会进 prompt**）
   - `published_at`: 发布时间字符串（可空）

2. SQL 里的 `?` 用来接"时间下界"：
   - 写 1 个 `?` → 传 1 个 cutoff
   - 写 2 个 `?` → 传 2 个（方便写 `(? = '' OR created_at >= ?)`）

## 只读

本系统只用 `mode=ro` 打开这些库，不写、不加锁、不改表结构；单个源出错只跳过。
"""
from __future__ import annotations

# enabled=False 或整段注释掉 = 不启用
SOURCES: list[dict] = [
    # ------------------------------------------------------------------ 小红书
    # {
    #     "key": "xiaohongshu",
    #     "label": "小红书",
    #     "enabled": False,
    #     "db": r"D:\code\xhs\data\xhs.db",
    #     "sql": (
    #         "SELECT title, COALESCE(author,''), "
    #         "       COALESCE(liked_count,0) + COALESCE(collected_count,0), "
    #         "       COALESCE(url,''), COALESCE(published_at,'') "
    #         "FROM notes "
    #         "WHERE (? = '' OR created_at >= ?) "
    #         "ORDER BY liked_count DESC LIMIT 200"
    #     ),
    # },
]
