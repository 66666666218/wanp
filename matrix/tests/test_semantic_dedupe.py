# -*- coding: utf-8 -*-
"""语义向量去重（2026-11-27 用户"三项都做，先做语义向量去重"）。

钉的坑：
1. DeepSeek 官方 API **没有 /embeddings 端点** —— 不能假设 chat 的
   base_url 能直接拿来算向量。外部端点必须独立配置,失败自动降级。
2. 本地降级向量与主题指纹必须共用同一张停用表。不共用时实测
   假撞题相似度 0.514 > 真撞题 0.264,判据直接失效。
3. 向量必须 L2 归一化,否则余弦变成"比谁写得长"。
4. embedding 服务故障不许变成发布故障 —— 任何异常都吞掉降级。
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app.services.embedding as emb  # noqa: E402
from app.services.similarity import semantic_collision  # noqa: E402
from app.services.topic_stop import TOPIC_STOP  # noqa: E402

HIT = ("有人要考研资料吗 我攒了一堆", "有人要考研资料吗 我攒了一批")
MISS = ("考研全年时间线，我踩过的坑你别踩",
        "择校三个误区，我踩过的坑你别踩")


@pytest.fixture(autouse=True)
def _clean():
    for k in ("EMBEDDING_BASE_URL", "EMBEDDING_MODEL", "EMBEDDING_API_KEY"):
        from os import environ
        environ.pop(k, None)
    emb.clear_cache()
    yield
    for k in ("EMBEDDING_BASE_URL", "EMBEDDING_MODEL", "EMBEDDING_API_KEY"):
        from os import environ
        environ.pop(k, None)
    emb.clear_cache()


def test_local_vector_is_normalized_and_deterministic():
    v = emb.embed("考研网课老师怎么选")
    assert isinstance(v, np.ndarray)
    assert abs(float(np.linalg.norm(v)) - 1.0) < 1e-9
    assert np.allclose(v, emb.embed("考研网课老师怎么选"))


def test_stop_table_is_shared():
    """主题指纹剔掉的词,本地向量也必须剔掉。"""
    from app.services.similarity import _TOPIC_STOP

    assert _TOPIC_STOP is TOPIC_STOP
    assert "我踩" in TOPIC_STOP
    assert "资料" not in TOPIC_STOP, "资料是主题锚点,不能停"


def test_local_semantic_only_catches_near_identical():
    """本地降级区分度有限,0.75 只该抓整句换字,不能拿它当主判据。"""
    assert semantic_collision(HIT[0], [HIT[1]]) is not None
    assert semantic_collision(MISS[0], [MISS[1]]) is None


def test_empty_text_does_not_crash():
    assert np.allclose(emb.embed(""), np.zeros(emb._DIM))
    assert emb.cosine(np.array([]), np.array([1.0])) == 0.0


def test_external_endpoint_requires_all_three_configs(monkeypatch):
    monkeypatch.setenv("EMBEDDING_BASE_URL", "https://x/v1")
    monkeypatch.setenv("EMBEDDING_MODEL", "bge-small-zh")
    assert emb.external_config() is None, "缺 key 不能算配好"
    assert emb.backend_name() == "local:tfidf"


def test_external_success(monkeypatch):
    monkeypatch.setenv("EMBEDDING_BASE_URL", "https://x/v1")
    monkeypatch.setenv("EMBEDDING_MODEL", "bge-small-zh")
    monkeypatch.setenv("EMBEDDING_API_KEY", "k")

    class FakeResp:
        status_code = 200

        def json(self):
            return {"data": [{"embedding": [3.0, 4.0]}]}

    monkeypatch.setattr("requests.post", lambda *a, **kw: FakeResp())
    assert emb.backend_name() == "external:bge-small-zh"
    v = emb.embed("任意文本")
    assert abs(float(np.linalg.norm(v)) - 1.0) < 1e-9
    assert np.allclose(v, np.array([0.6, 0.8]))


def test_external_failure_degrades_without_raising(monkeypatch):
    monkeypatch.setenv("EMBEDDING_BASE_URL", "https://x/v1")
    monkeypatch.setenv("EMBEDDING_MODEL", "bge-small-zh")
    monkeypatch.setenv("EMBEDDING_API_KEY", "k")

    def boom(*_a, **_kw):
        raise RuntimeError("网络挂了")

    monkeypatch.setattr("requests.post", boom)
    v = emb.embed("考研资料")
    assert abs(float(np.linalg.norm(v)) - 1.0) < 1e-9
    assert emb.backend_name().startswith("external:")  # 配置在,只是这次失败降级


def test_external_http_error_degrades(monkeypatch):
    monkeypatch.setenv("EMBEDDING_BASE_URL", "https://x/v1")
    monkeypatch.setenv("EMBEDDING_MODEL", "bge-small-zh")
    monkeypatch.setenv("EMBEDDING_API_KEY", "k")

    class BadResp:
        status_code = 429

        def json(self):
            return {}

    monkeypatch.setattr("requests.post", lambda *a, **kw: BadResp())
    assert abs(float(np.linalg.norm(emb.embed("考研资料"))) - 1.0) < 1e-9
