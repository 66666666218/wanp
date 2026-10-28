"""接入其它项目的数据源(可选) —— 改这个文件就能多吃一份数据, 不用动代码。

用途: 除了 redian, 你其它项目里攒的公众号文章/资源清单也能当选题池。
例如举报监控项目里已经抓到的侵权文章、某个爬虫项目里的资源列表。

怎么加一个源
------------
取消下面示例的注释, 按自己的库改 `db` 和 `sql` 即可。

约定(只有三条, 照抄就行):
1. `sql` 必须按**固定顺序返回 7 列**:
       row_id, title, url, content, pan_urls, my_pan_urls, publish_at
   - row_id    : 该库里的主键, 用来拼全局 article_id(本系统靠它去重)
   - url       : 原文链接, 抓全文用; 没有就给空串(会降级用 content 洗稿)
   - pan_urls / my_pan_urls : 每行一个链接, 用换行分隔; 没有给空串
   - publish_at: 发布时间字符串, 没有给空串
2. `id_base` 给这个源分一段 id 空间, 不能和别的源或 redian 的正数 id 撞。
   建议: 900000、910000、920000…
3. `days_col` 用来按天过滤(可选, 给空串就不过滤)。SQL 里用 `?` 占位符接时间下界。

注意: 本系统**只读**这些库(`mode=ro`), 不会写、不会加锁、不会改你的表结构。
"""
from __future__ import annotations

# enabled=False 或整段注释掉 = 不启用
SOURCES: list[dict] = [
    # ------------------------------------------------------------------ 示例
    # {
    #     "key": "gzhjb",                       # 唯一标识(英文, 用于日志与 id 段)
    #     "label": "举报监控项目",                 # 给人看的名字
    #     "enabled": False,
    #     "db": r"D:\code\gzhjb\data\gzhjb.db",
    #     "id_base": 900000,
    #     "days_col": "created_at",
    #     "sql": (
    #         "SELECT id, title, COALESCE(url,''), COALESCE(content,''), "
    #         "       COALESCE(pan_urls,''), COALESCE(my_pan_urls,''), "
    #         "       COALESCE(publish_at,'') "
    #         "FROM wechat_articles "
    #         "WHERE (? = '' OR created_at >= ?) "
    #         "ORDER BY created_at DESC LIMIT 200"
    #     ),
    # },
]
