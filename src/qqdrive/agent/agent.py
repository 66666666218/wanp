"""频道分析 Agent。

两种运行模式：

    pipeline    —— 确定性流程（默认）。把目标解析成固定计划并执行，
                   结果可复现、成本可预测。
    autonomous  —— LLM 驱动循环。自己决定调哪个工具、迭代几轮。
                   需要注入 `LLMProvider`，否则自动退回 pipeline。

**护栏**（对照 CLAUDE.md 与 redian 的教训）：
    * 只读：工具层只注册 read 类，写操作调不到；
    * 预算：工具调用次数有上限，超了立即停；
    * 审计：每一步都记进 `ctx.trace`（工具、参数、结果摘要、耗时）；
    * 失败不静默：工具异常转成 `ToolResult.ok=False` 并写进轨迹，
      绝不把"调用失败"伪装成"没有数据"。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any

from qqdrive.agent.builtin_tools import build_registry
from qqdrive.agent.context import AgentContext
from qqdrive.agent.llm import LLMProvider, NullLLM
from qqdrive.agent.tools import ToolRegistry

#: 从目标里抠频道 ID（纯数字，长度 >= 6）
_GUILD_ID_RE = re.compile(r"\b(\d{6,})\b")
#: 目标里的频道名（《…》 或 "频道 XXX"）
_GUILD_NAME_RE = re.compile(r"《([^》]{2,30})》")


@dataclass(slots=True)
class AgentResult:
    """一次 Agent 运行的结果。"""

    goal: str
    mode: str
    ok: bool = True
    steps: list[dict[str, Any]] = field(default_factory=list)
    report: str = ""
    profile: dict[str, Any] | None = None
    error: str = ""

    def summary(self) -> dict[str, Any]:
        return {
            "goal": self.goal, "mode": self.mode, "ok": self.ok,
            "steps": len(self.steps),
            "tools_used": [s.get("tool") for s in self.steps],
            "error": self.error,
        }


class ChannelAgent:
    """腾讯频道分析智能体。"""

    def __init__(self, ctx: AgentContext, *,
                 registry: ToolRegistry | None = None,
                 llm: LLMProvider | None = None) -> None:
        self.ctx = ctx
        self.registry = registry or build_registry()
        self.llm = llm or NullLLM()

    # --- 入口 ---

    async def run(self, goal: str, *, mode: str = "pipeline") -> AgentResult:
        if mode == "autonomous" and not isinstance(self.llm, NullLLM):
            return await self._run_autonomous(goal)
        return await self._run_pipeline(goal)

    # --- 工具调用（统一入口，负责记账与审计）---

    async def _call(self, tool: str, **kwargs: Any) -> Any:
        spec = self.registry.get(tool)
        if spec is None:
            raise KeyError(f"未注册的工具: {tool}")
        if self.ctx.budget < spec.cost:
            raise RuntimeError(f"预算不足（剩余 {self.ctx.budget}，需要 {spec.cost}）")

        t0 = time.time()
        result = await self.registry.call(tool, self.ctx, **kwargs)
        self.ctx.spend(spec.cost)
        self.ctx.record({
            "tool": tool, "arguments": kwargs, "ok": result.ok,
            "elapsed_ms": int((time.time() - t0) * 1000),
            "error": result.error,
            "summary": _summarize(result.data),
        })
        if not result.ok:
            # 失败**不吞**：抛给上层，让流程显式失败
            raise RuntimeError(f"{tool} 失败: {result.error}")
        return result.data

    # --- pipeline 模式 ---

    async def _run_pipeline(self, goal: str) -> AgentResult:
        res = AgentResult(goal=goal, mode="pipeline")
        try:
            guild_id = await self._resolve_target(goal)
            if not guild_id:
                res.ok = False
                res.error = ("无法从目标里确定频道。"
                             "请在目标里带上频道 ID，或用《频道名》的形式。")
                return res

            await self._call("collect_feeds", guild_id=guild_id, pages=3)
            await self._call("resolve_links", guild_id=guild_id, limit=200)
            res.profile = await self._call("analyze_channel", guild_id=guild_id)
            res.report = await self._call("build_report", guild_id=guild_id)
        except Exception as exc:  # noqa: BLE001 —— 顶层收敛，返回结构化失败
            res.ok = False
            res.error = f"{type(exc).__name__}: {exc}"
        finally:
            res.steps = list(self.ctx.trace)
        return res

    async def _resolve_target(self, goal: str) -> str:
        """把自然语言目标解析成频道 ID。

        优先取显式 ID；没有就按《频道名》搜索并取成员数最多的一个。
        """
        m = _GUILD_ID_RE.search(goal)
        if m:
            return m.group(1)

        m = _GUILD_NAME_RE.search(goal)
        if not m:
            return ""
        keyword = m.group(1)
        candidates = await self._call("search_channels", keyword=keyword)
        if not candidates:
            return ""
        best = max(candidates, key=lambda c: c.get("member_count", 0))
        self.ctx.record({"tool": "_resolve_target", "arguments": {"keyword": keyword},
                         "ok": True, "summary": f"选中 {best.get('name')}"})
        return str(best.get("guild_id") or "")

    # --- autonomous 模式 ---

    async def _run_autonomous(self, goal: str, *, max_steps: int = 12) -> AgentResult:
        res = AgentResult(goal=goal, mode="autonomous")
        history: list[dict[str, Any]] = []
        try:
            for _ in range(max_steps):
                if self.ctx.budget <= 0:
                    res.error = "预算耗尽"
                    break
                decision = await self.llm.decide(goal=goal, history=history,
                                                 tools=self.registry.schemas())
                if decision.final is not None:
                    res.report = decision.final
                    break
                if not decision.tool:
                    break
                try:
                    data = await self._call(decision.tool, **decision.arguments)
                    history.append({"tool": decision.tool, "ok": True,
                                    "summary": _summarize(data)})
                except Exception as exc:  # noqa: BLE001
                    history.append({"tool": decision.tool, "ok": False,
                                    "error": str(exc)[:200]})
            else:
                res.error = f"达到最大步数 {max_steps}"
        finally:
            res.steps = list(self.ctx.trace)
        return res


def _summarize(data: Any, limit: int = 120) -> str:
    if isinstance(data, list):
        return f"list({len(data)})"
    if isinstance(data, dict):
        return str({k: data[k] for k in list(data)[:6]})[:limit]
    return str(data)[:limit]
