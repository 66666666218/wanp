# -*- coding: utf-8 -*-
"""★ 这是个**护栏**,不是工具包 —— 本目录不应该有任何可用内容。

## 为什么留一个会抛错的文件,而不是直接删掉目录
redian 的代码习惯写 `from app.utils import get_logger` 和
`__import__("app.utils", fromlist=["get_logger"])`。vendor 已经全部去耦,
本项目**没有** `app.utils` 这套东西。

如果这里什么都不写,`import app.utils` 会作为**命名空间包**"成功"导入,
然后在真正用到的时候才炸:
```
module 'app.utils' has no attribute 'get_logger'
```
错误信息指向"属性缺失",而真相是"这个包从来就不存在" —— 排查方向会被带偏。
(本项目真实踩过:抽取 `baidupan_transfer.py` 时,静态正则漏了运行时导入,
实跑才暴露,报的就是上面这句。)

所以这里 **import 即抛**,第一眼就看到真相。

## 正确的替代
- vendor 模块 → `from ._compat import get_logger / run_async / aiotieba_proxy`
- 业务代码  → `app.services.*`
详见 `vendor/README.md`。
"""
raise ImportError(
    "app.utils 已废弃且不存在。vendor 的代码请改用 vendor._compat"
    "(get_logger / run_async / aiotieba_proxy);业务代码请用 app.services.*。"
    "详见 vendor/README.md。"
)
