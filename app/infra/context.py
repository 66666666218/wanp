# -*- coding: utf-8 -*-
"""请求上下文：一次请求所需的"我是谁 + 我从哪出去"。

★ 2026-10-22 从 `app/services/egress.py` 拆出来：它是个**纯数据类 + 两个
工具方法**，却同时被 `egress`(生产者)和 `http`(消费者)依赖 —— 住在任何
一侧都会让那一对模块互相 import(以前就是靠延迟 import 藏着的环)。
放到 infra 层,两边都向下依赖它,依赖图就干净了。

★ 全部字段来自**存档**(账号的 UA/头/代理),不许在这里硬编码任何指纹。
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class RequestContext:
    """★ 一次请求所需的"我是谁 + 我从哪出去"。全部来自存档。"""
    ua: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    #: requests 形状的代理字典;None = 走本机出口
    proxies: dict[str, str] | None = None
    proxy_url: str = ""
    impersonate: str = "chrome"
    mobile: bool = False
    #: True = 这套头是给 AJAX/接口请求用的(不是打开页面)
    xhr: bool = False

    @property
    def via_proxy(self) -> bool:
        return bool(self.proxy_url)

    def request_kwargs(self, headers: dict[str, str] | None = None,
                       timeout: int = 15) -> dict:
        """给 `requests.*` 用的 kwargs。**唯一入口**,别再手写 headers/proxies。"""
        h = dict(self.headers)
        if headers:
            h.update(headers)
        out: dict = {"headers": h, "timeout": timeout}
        if self.proxies:
            out["proxies"] = self.proxies
        return out
