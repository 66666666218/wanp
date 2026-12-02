# -*- coding: utf-8 -*-
"""URL 形状规则（**叶子模块**：谁都能 import，它不 import 任何本项目的东西）。

## 为什么单独放这里

2026-10-22 架构审查的 P0-2：这条规则原来住在 `app/adapters/zhihu.py`
（`_web_url`），而 `app/db/database.py` 的存量数据迁移要用它 —— 结果**最底层的
db 去 import 最上层的 adapters**，还得靠"函数内延迟导入"绕开模块级循环。

它是**数据形状知识**，不属于"平台适配器"（适配器要发请求、要登录态），
所以下沉到这个谁都能用的叶子模块：db 与 adapters 都从这儿取，依赖方向顺了。

★ 只放"纯字符串 → 字符串"的归一规则。**不许**在这里发请求、读配置、摸数据库。
"""
from __future__ import annotations

#: 知乎 API 端点前缀（vendor 的 `obj.url` 给的是这种形状）
ZH_API = "https://api.zhihu.com/"
#: `articles/{id}` → 专栏页；`answers/{id}` → 回答**短链**（会 302 到
#: `question/{qid}/answer/{aid}`）。不拼 qid 是因为 vendor 不发射 `question.id`,
#: 而 vendor 禁改（本仓改动走上游同步流程）—— 短链是网页可点的最小真值。
#: ★ 别拼成 `question/None/answer/...`：那是个 404,会被 probe 读成删帖。
#:   （2026-10-22 从 app/adapters/zhihu.py 逐字搬过来,一个字符都没改）
ZH_WEB = {"articles": "https://zhuanlan.zhihu.com/p/",
          "answers": "https://www.zhihu.com/answer/"}


def zhihu_web_url(api_url: str) -> str:
    """`api.zhihu.com/articles|answers/{id}` → 网页 URL。

    ★ 为什么必须归一(2026-10-18 真号采集才发现,之前知乎采集从没被真跑过):
    vendor 的 `obj.url` 给的是 `https://api.zhihu.com/articles/1916517486192484648`
    这种 **API 端点**。直接当 `origin_url` 存,三个后果:
      1. `probe()` 认 `/answer/{id}` 路径 —— `…/answers/{id}` 是**复数**,
         判定失败 → 知乎存活探测 100% 走"活着、无指标"分支,
         **PostMetric 对知乎等于没接**;
      2. 控制台/告警里的链接点不开(API 端点不是给人看的);
      3. 与"我们自己发的帖"的 URL 形状不一致(浏览器发完拿到的是网页 URL),
         两套形状混在同一张表里,后续按形状做的判断会各漏一半。

    认不出来就原样返回(不动没把握的 URL,比自作聪明安全)。

    ⚠️ `answers` 那条要小心:网页端回答的完整形状是
    `/question/{qid}/answer/{aid}`,而 API 只给 `answers/{aid}` —— **没有 qid**,
    所以只能产出 `/answer/{aid}` 短链(靠 302 跳到完整页)。别在这里凭空补 qid。
    """
    u = (api_url or "").strip()
    for kind, prefix in ZH_WEB.items():
        pre = f"{ZH_API}{kind}/"
        if u.startswith(pre):
            oid = u[len(pre):].split("?")[0].split("/")[0].strip()
            if oid.isdigit():
                return f"{prefix}{oid}"
    return u
