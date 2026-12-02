# -*- coding: utf-8 -*-
"""★ 横切基础设施层(`app/infra`)—— 2026-10-22 架构审查 M2 抽出。

## 为什么要有这一层

审查前，"发请求 / 取凭据 / 开浏览器 / 走代理" 这些东西都住在 `app/services`
里，而**平台适配器要用它们**，于是出现 26 处 `adapters → services` 的越层
import（其中大半还是"函数内 import"——那是为了绕开模块级循环）。
层与层互相伸手，新人看依赖图判断不出"改这个会不会影响那个"。

这一层的定位很清楚：**它只提供"怎么把请求发出去"的能力，不懂业务**。
- 不懂"养号"、"发帖"、"转存"这些词；
- 只依赖 `app.db.models`（读存档）、`config`、和本层内部；
- **不许** import `app.services.*` 或 `app.adapters.*` —— 谁 import 谁
  就是把这个层又搞回去了（`tools/arch_audit.py` 会把越层调用列出来）。

## 依赖方向（改完之后）

    api → services → adapters → infra → (db.models / config / vendor)

## 已断的一个环

`services/http.py` 顶层 import `services/egress.RequestContext`，而
`services/egress.py` 又在函数里 import `services/http.get` —— 互相依赖，
只是靠延迟 import 藏住了。现在 `RequestContext` 住在本层 `context.py`，
两边都向下依赖它，环自然没了。
"""
