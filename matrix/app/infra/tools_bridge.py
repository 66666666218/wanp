# -*- coding: utf-8 -*-
"""生产代码 → `tools.*` 协议实现的**唯一**桥（2026-11-24 边界收口）。

## 为什么要有这一层
贴吧/知乎协议实现历史上住在 `tools/tieba_publish.py`(752 行) 与
`tools/zhihu_draft.py`(786 行)，里面既有生产发布函数也有 CLI。生产侧曾在
`adapters/tieba.py` / `adapters/zhihu.py` / `scheduler.py` 散落 **11 处**
`from tools.* import ...`：

- 改一次 tools 的私有函数 signature，不知道会炸哪个生产路径；
- "把有效路径搬进 app/" 的计划没有单一落点，搬迁时到处找引用。

现在所有生产引用只经过本模块。它仍是兼容层（**没有**把 1538 行实现搬进来），
但改动面从 11 处收敛到 1 处：日后真搬迁时只改这里，adapter 不动。

## 纪律
- 逐符号白名单，不做 `import *` / 模糊 `__getattr__`：tools 里同名符号
  （如两个模块都有 `main`）不能靠"谁先被找到"决定。
- 保持惰性：真实导入发生在函数被调用时（adapter 原本就是函数内 import），
  模块导入阶段不碰 DB/凭据/浏览器。
- 本模块**只被生产代码引用**；tools 内部继续直接互引，CLI 不受影响。
"""
from __future__ import annotations

import importlib
from typing import Any

#: 白名单：符号 → 来源模块。新增生产引用必须先在这里登记。
_SYMBOLS: dict[str, str] = {}
for _name in ("EmptyContentError", "classify_protocol_error",
              "reply_sync", "reply_via_web_sync", "publish_thread_sync"):
    _SYMBOLS[_name] = "tools.tieba_publish"
for _name in ("publish_sync", "answer_sync", "parse_qid", "comment_sync",
              "resume_draft", "ZSE93", "_dc0", "_xsrf", "sign"):
    _SYMBOLS[_name] = "tools.zhihu_draft"
for _name in ("OUT_FILE", "deploy", "generate"):
    _SYMBOLS[_name] = "tools.gen_nav_site"
#: 控制台扫码登录(2026-12-01):抓 cookie / 验活 / 写库全复用 CLI 实现,
#: 生产侧只经本桥引用,不在 app/ 里另写一份登录流程。
for _name in ("PLATFORMS", "capture", "capture_xunlei", "filter_cookies",
              "extract_value", "validate", "apply_to_db", "mask",
              "cookie_header"):
    _SYMBOLS[_name] = "tools.login_capture"
for _name in ("check_baidu", "check_quark", "check_xunlei"):
    _SYMBOLS[_name] = "tools.pan_check"

__all__ = sorted(_SYMBOLS)


def __getattr__(name: str) -> Any:
    mod_name = _SYMBOLS.get(name)
    if mod_name is None:
        raise AttributeError(f"tools_bridge 未登记符号: {name}（先加白名单）")
    mod = importlib.import_module(mod_name)
    value = getattr(mod, name)
    globals()[name] = value       # 只缓存一次，后续 `from ... import` 不再走这里
    return value
