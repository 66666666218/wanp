"""云端只读数据层：redian 需求索引、热度窗口、数据记忆。"""
from __future__ import annotations

from . import candidates as _candidates
from . import demand as _demand
from . import heat as _heat
from . import memory as _memory
from .candidates import list_candidates
from .db import data_age_hours, health, memory_path, redian_path
from .demand import demand_score
from .heat import TOPIC_FACTOR_MIN_AUTHORS
from .heat import measure as heat_measure
from .heat import measure_topic as heat_topic
from .heat import topic_over as heat_topic_over
from .memory import score as memory_score


def reload() -> None:
    """快照替换后清缓存（下一次请求重新读库）。"""
    _demand._INDEX = None
    _heat.clear_cache()
    _memory._STATS_CACHE = ((None, 0), 0.0, {})
    _candidates.reload()


__all__ = ["health", "reload", "redian_path", "memory_path", "list_candidates",
           "data_age_hours", "demand_score", "heat_measure", "heat_topic",
           "heat_topic_over", "TOPIC_FACTOR_MIN_AUTHORS", "memory_score"]
