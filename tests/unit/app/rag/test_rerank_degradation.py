"""B2-4：reranker 失败必须可见。

原状：app/rag/engine.py 的重排 except 只写一条 note + warning，
既没有 RERANK_TOTAL{outcome=unavailable} 也没有 DEGRADATION_TOTAL，
线上"重排从未生效"完全不可见（note 只进 debug trace）。
"""

from __future__ import annotations

import pytest

from app.contracts import Evidence
from app.rag import engine as engine_module


class _FakeCounter:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def labels(self, **kwargs):
        self.calls.append(dict(kwargs))
        return self

    def inc(self, _n: int = 1) -> None:
        return None


def _evidence(chunk_id: str, score: float) -> Evidence:
    return Evidence(
        chunk_id=chunk_id,
        doc_id="doc-1",
        title="t",
        content="c",
        score=score,
    )


@pytest.fixture
def counters(monkeypatch) -> dict[str, _FakeCounter]:
    rerank = _FakeCounter()
    degradation = _FakeCounter()
    monkeypatch.setattr("app.observability.metrics.RERANK_TOTAL", rerank)
    monkeypatch.setattr("app.observability.metrics.DEGRADATION_TOTAL", degradation)
    monkeypatch.setattr("app.rag.engine.settings", _settings())
    return {"rerank": rerank, "degradation": degradation}


def _settings():
    from types import SimpleNamespace

    return SimpleNamespace(
        rerank=SimpleNamespace(enabled=True),
        rag=SimpleNamespace(
            rerank_skip_min_similarity=0.0,
            rerank_rank1_guard_enabled=False,
            rerank_rank1_guard_margin=0.15,
            parent_children_keep=2,
        ),
    )


@pytest.mark.asyncio
async def test_rerank_failure_records_metrics_and_note(counters, monkeypatch) -> None:
    class _BoomReranker:
        async def rerank(self, query, candidates):
            raise RuntimeError("rerank service 502")

    monkeypatch.setattr("app.rag.reranker.Reranker", _BoomReranker)

    engine = engine_module.RagRetrievalEngine.__new__(engine_module.RagRetrievalEngine)
    notes: list[str] = []
    candidates = [_evidence("a", 0.9), _evidence("b", 0.8)]

    out = await engine._maybe_rerank("q", candidates, 0, notes, set())

    assert out == candidates
    assert {"outcome": "unavailable"} in counters["rerank"].calls
    assert {"reason": "rerank_unavailable"} in counters["degradation"].calls
    assert any("重排失败" in n for n in notes)
