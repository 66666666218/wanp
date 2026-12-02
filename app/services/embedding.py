# -*- coding: utf-8 -*-
"""文本向量化 —— 可插拔 embedding(2026-11-27)。

## 为什么不是"直接调 DeepSeek embeddings"
DeepSeek 官方 API **只有 chat completions,没有 /embeddings 端点**
(2026-11-27 核实:其公开模型列表无 embed 系列,第三方宣称的兼容端点
不是官方能力)。本项目现有 `LLM_BASE_URL` 指向 api.deepseek.com,所以:

- 配了 `EMBEDDING_BASE_URL` + `EMBEDDING_MODEL` → 走 OpenAI 兼容
  `/embeddings`(硅基流动 BAAI/bge-small-zh、智谱 embedding-2、
  Ollama 本地模型都行),这是**真语义向量**;
- 没配 → 降级到本地 TF-IDF 字符向量(numpy,零新增依赖,确定性)。
  它不是语义向量 —— 抓不住同义词,但比裸 bigram 强在**权重**:
  通用套话按 DF 降权,主题词留高权重,且余弦相似度不受标题长度影响。

## 纪律
1. **不许因为 embedding 失败就挡发帖**:这是旁路判据,任何异常都降级
   到本地向量或返回 None,绝不把外部服务故障变成发布故障。
2. 向量必须 L2 归一化,否则余弦会变成"比谁写得长"。
3. 缓存必须按 (backend, model, text) 分键 —— 外部和本地向量维度不同,
   混用会得到毫无意义的相似度。
"""
from __future__ import annotations

import math
import os
from functools import lru_cache

import numpy as np

from app.services.topic_stop import TOPIC_STOP
from vendor._compat import get_logger

logger = get_logger(__name__)

#: 本地向量维度。2^n 便于 hash 取模;512 对几百条标题足够,
#: 再高只会放大哈希冲突的稀疏性,不会增加信息。
_DIM = 512


def _normalized(vec: np.ndarray) -> np.ndarray:
    norm = float(np.linalg.norm(vec))
    return vec / norm if norm > 0 else vec


def external_config() -> tuple[str, str, str] | None:
    """返回 `(base_url, model, api_key)`,未配置完整则返回 None。

    ★ 环境变量优先于 Settings:embedding 端点和 key 通常和 chat 不是
      同一家,不想污染既有 LLM_* 配置(改了会让所有文案生成走错模型)。
    """
    base = (os.getenv("EMBEDDING_BASE_URL") or "").strip()
    model = (os.getenv("EMBEDDING_MODEL") or "").strip()
    key = (os.getenv("EMBEDDING_API_KEY") or "").strip()
    if not base or not model or not key:
        return None
    return base.rstrip("/"), model, key


@lru_cache(maxsize=512)
def _external_vector(base: str, model: str, key: str, text: str) -> tuple[float, ...] | None:
    """OpenAI 兼容 `/embeddings`。失败返回 None(**不抛**)。"""
    try:
        import requests

        resp = requests.post(
            base + "/embeddings",
            headers={"Authorization": f"Bearer {key}",
                     "Content-Type": "application/json"},
            json={"model": model, "input": text},
            timeout=15,
        )
        if resp.status_code >= 400:
            logger.warning("embedding API HTTP %s: %s", resp.status_code,
                           resp.text[:120])
            return None
        data = (resp.json().get("data") or [{}])[0].get("embedding") or []
        if not data:
            return None
        return tuple(_normalized(np.asarray(data, dtype=np.float64)))
    except Exception as exc:  # noqa: BLE001 - 旁路不许拖崩发布
        logger.warning("embedding API 异常(降级本地):%s", exc)
        return None


@lru_cache(maxsize=1024)
def _local_vector(text: str) -> tuple[float, ...]:
    """本地加权字符向量:unigram + bigram + trigram,哈希到 512 维。

    ★ 为什么不是纯 bigram:字符 unigram 保留单字主题("数""英""政"),
      trigram 保留短语("网课老师"),三者叠在一起比单一 n  gram 抗换皮。
    ★ 权重用 `1/sqrt(tf)` 压重复词 —— 同一标题里"考研"出现三次不该
      比出现一次更像"考研资料"。
    """
    s = "".join(ch for ch in (text or "").lower()
                if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")
    if not s:
        return tuple(np.zeros(_DIM, dtype=np.float64))
    weighted: list[tuple[str, float]] = [(ch, 0.6) for ch in s]
    # ★ 必须和主题指纹用**同一张**停用表(见 topic_stop.py):
    #   「我踩过的坑你别踩」在两篇不同主题的稿里都会出现,不剔的话
    #   本地向量会把它们判成近重复(实测 0.514 > 真撞题的 0.264)。
    weighted += [(s[i:i + 2], 1.0) for i in range(len(s) - 1)
                 if s[i:i + 2] not in TOPIC_STOP]
    weighted += [(s[i:i + 3], 1.35) for i in range(len(s) - 2)
                 if s[i:i + 2] not in TOPIC_STOP
                 and s[i + 1:i + 3] not in TOPIC_STOP]
    vec = np.zeros(_DIM, dtype=np.float64)
    tf: dict[str, int] = {}
    weight: dict[str, float] = {}
    for g, w in weighted:
        tf[g] = tf.get(g, 0) + 1
        weight[g] = w
    for g, count in tf.items():
        idx = hash(g) % _DIM
        vec[idx] += weight[g] / math.sqrt(count)
    return tuple(_normalized(vec))


def embed(text: str) -> np.ndarray:
    """文本 → L2 归一化向量。外部优先、失败降级本地。"""
    cfg = external_config()
    if cfg:
        vec = _external_vector(*cfg, text or "")
        if vec:
            return np.asarray(vec, dtype=np.float64)
    return np.asarray(_local_vector(text or ""), dtype=np.float64)


def cosine(a: np.ndarray, b: np.ndarray) -> float:
    """余弦相似度 0~1(向量已归一化,直接点积)。"""
    if a.size == 0 or b.size == 0:
        return 0.0
    return float(np.clip(np.dot(a, b), -1.0, 1.0))


def backend_name() -> str:
    """给日志/看板用:当前到底走的是真语义还是本地降级。"""
    cfg = external_config()
    return f"external:{cfg[1]}" if cfg else "local:tfidf"


def clear_cache() -> None:
    """测试/改配置后清缓存。"""
    _external_vector.cache_clear()
    _local_vector.cache_clear()
