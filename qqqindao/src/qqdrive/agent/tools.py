"""Agent 工具层。

每个工具是**一件原子事**，带 LLM 可读的描述与参数 schema。
Agent 通过注册表发现工具，不硬编码调用顺序。

⚠️ **Phase 1 只注册只读工具**。
采集与解析对平台而言也是只读（只调 read 类命令），因此允许；
任何 `publish-feed` / `do-comment` 之类的写操作**不注册** ——
即使 LLM 想调也调不到（配置层 `AGENT_READ_ONLY` 是第二道保险）。
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """一个工具的元数据。"""

    name: str
    description: str
    #: 参数 schema：{参数名: {"type": ..., "required": bool, "desc": str}}
    parameters: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: 是否只读（Phase 1 必须全为 True）
    read_only: bool = True
    #: 调用预算权重（采集类较贵，便于 Agent 控制成本）
    cost: int = 1

    def to_schema(self) -> dict[str, Any]:
        """转成 LLM function-calling 的 schema 形状。"""
        return {
            "name": self.name,
            "description": self.description,
            "parameters": {
                "type": "object",
                "properties": {
                    k: {"type": v.get("type", "string"),
                        "description": v.get("desc", "")}
                    for k, v in self.parameters.items()
                },
                "required": [k for k, v in self.parameters.items() if v.get("required")],
            },
        }


@dataclass(slots=True)
class ToolResult:
    """一次工具调用的结果。"""

    ok: bool
    data: Any = None
    error: str = ""


class ToolRegistry:
    """工具注册表。

    用法：
        registry = ToolRegistry()
        @registry.tool("list_channels", "列出本地已登记的频道")
        async def list_channels(ctx) -> list[dict]: ...
    """

    def __init__(self) -> None:
        self._specs: dict[str, ToolSpec] = {}
        self._impls: dict[str, Callable[..., Awaitable[Any]]] = {}

    def tool(self, name: str, description: str,
             parameters: dict[str, dict[str, Any]] | None = None,
             *, read_only: bool = True, cost: int = 1) -> Callable:
        def deco(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
            self.register(ToolSpec(name=name, description=description,
                                   parameters=parameters or {},
                                   read_only=read_only, cost=cost), fn)
            return fn
        return deco

    def register(self, spec: ToolSpec,
                 fn: Callable[..., Awaitable[Any]]) -> None:
        self._specs[spec.name] = spec
        self._impls[spec.name] = fn

    def get(self, name: str) -> ToolSpec | None:
        return self._specs.get(name)

    def schemas(self) -> list[dict[str, Any]]:
        return [s.to_schema() for s in self._specs.values()]

    def names(self) -> list[str]:
        return list(self._specs)

    def describe(self) -> list[dict[str, Any]]:
        """给人和 Agent 看的工具清单。"""
        return [
            {"name": s.name, "description": s.description,
             "read_only": s.read_only, "cost": s.cost,
             "parameters": list(s.parameters)}
            for s in self._specs.values()
        ]

    async def call(self, name: str, ctx: Any, **kwargs: Any) -> ToolResult:
        """调用一个工具。**不抛异常**，全部转成 ToolResult。"""
        spec = self._specs.get(name)
        if spec is None:
            return ToolResult(ok=False, error=f"未注册的工具: {name}")
        if not spec.read_only:
            return ToolResult(ok=False, error=f"工具 {name} 不是只读，Phase 1 禁用")
        fn = self._impls[name]
        try:
            # 只传函数签名里声明过的参数，多余的忽略（LLM 常会多给）
            sig = inspect.signature(fn)
            accepted = {k: v for k, v in kwargs.items()
                        if k in sig.parameters and k != "ctx"}
            return ToolResult(ok=True, data=await fn(ctx, **accepted))
        except Exception as exc:  # noqa: BLE001 —— 工具失败不应炸掉整个 Agent
            return ToolResult(ok=False, error=f"{type(exc).__name__}: {exc}")
