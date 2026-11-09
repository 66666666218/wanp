"""客户端版本号（唯一来源）。

构建脚本、健康检查、云端请求都读这里，避免打包版本与服务端最低版本
校验各写一份而漂移。
"""
from __future__ import annotations

VERSION = "2.1.7"
