# -*- coding: utf-8 -*-
"""官方开放接口通道包。

★ 这里**不做**顶层 import 子模块:各通道自己带 `@register`,
  由 `base.get_channel()` 按需 import —— 和 `app.adapters` 同一条约定,
  避免"没装某个 SDK 就整个包 import 失败"。
"""
from app.channels.base import CHANNELS, Channel, PublishResult, get_channel, register

__all__ = ["CHANNELS", "Channel", "PublishResult", "get_channel", "register"]
