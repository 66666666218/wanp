# -*- coding: utf-8 -*-
"""从 `D:\\code\\redian` 搬运过来的可复用模块。

★ 使用纪律(见 `README.md`):
1. 本目录的文件**只做去耦改动,不写业务逻辑**。要写业务就写进 `app/services/`。
2. 上游 redian 修了 bug 时,**重新跑 `python tools/_extract_vendor.py`** 覆盖,
   再 diff 看差异 —— 不要把修复手抄进来,那样会丢失上游后续的所有改动。
3. 本目录的文件**不允许** import `app.*`,保持可独立运行。
"""
