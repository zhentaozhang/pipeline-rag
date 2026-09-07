"""B0-2：ES bulk 部分失败必须被结构化暴露，不得被吞成"成功"。

历史缺陷：index_to_es 只 warning 后返回 `len(child_chunks) - len(errors)`，
非 0 即被 _index.py 判成功 => 缺失的 chunk 永远不再补齐，reconcile 也不校验条数。
"""

from __future__ import annotations

from typing import Any

from app.document.chunker.models import Chunk


class _FakeES:
    """假 ES client：bulk 返回预置的 items 结果"""

    def __init__(self, items: list[dict[str, Any]]) -> None:
        self._items = items
        self.bulk_calls: list[dict[str, Any]] = []

    async def delete_by_query(self, **kwargs: Any) -> dict[str, Any]:
        return {"deleted": 0}

    async def bulk(self, operations: list, refresh: str | None = None, **kwargs: Any) -> dict:
        self.bulk_calls.append({"operations": operations, "refresh": refresh})
        return {"items": self._items}


def _child(i: int) -> Chunk:
    return Chunk(
        chunk_id=f"c{i}",
        doc_id="uuid-1",
        content=f"正文{i}",
        chunk_index=i,
        chunk_type="child",
        document_id=42,
    )


def _failed_total() -> float:
    from app.observability.metrics import ES_BULK_FAILED_TOTAL

    return ES_BULK_FAILED_TOTAL.labels(stage="index")._value.get()


async def test_partial_bulk_failure_returns_structured_result(monkeypatch):
    """部分失败：返回 ok/failed/errors，且指标按失败条数 +1"""
    from app.document.indexer import BulkIndexResult, DocumentIndexer

    es = _FakeES([{"index": {"error": {"type": "x"}}}, {"index": {"_id": "1"}}])
    monkeypatch.setattr("app.document.indexer.get_es", lambda: es)

    before = _failed_total()
    result = await DocumentIndexer().index_to_es([_child(0), _child(1)], document_id=42)

    assert isinstance(result, BulkIndexResult)
    assert (result.ok, result.failed) == (1, 1)
    assert result.errors, "失败明细必须被保留，不能只留一个计数"
    assert "x" in result.errors[0]
    assert _failed_total() - before == 1


async def test_full_success_bulk_result_has_no_failed(monkeypatch):
    """全部成功：failed == 0 且不增加失败指标（既有成功路径语义不变）"""
    from app.document.indexer import DocumentIndexer

    es = _FakeES([{"index": {"_id": "c0"}}, {"index": {"_id": "c1"}}])
    monkeypatch.setattr("app.document.indexer.get_es", lambda: es)

    before = _failed_total()
    result = await DocumentIndexer().index_to_es([_child(0), _child(1)], document_id=42)

    assert (result.ok, result.failed, result.errors) == (2, 0, [])
    assert _failed_total() - before == 0
    assert len(es.bulk_calls) == 1


async def test_no_child_chunks_returns_empty_result(monkeypatch):
    """没有 child chunk 时不调用 bulk，返回空结果"""
    from app.document.indexer import BulkIndexResult, DocumentIndexer

    es = _FakeES([])
    monkeypatch.setattr("app.document.indexer.get_es", lambda: es)
    parent = Chunk(
        chunk_id="p0", doc_id="uuid-1", content="父块", chunk_index=0, chunk_type="parent"
    )

    result = await DocumentIndexer().index_to_es([parent], document_id=42)

    assert isinstance(result, BulkIndexResult)
    assert (result.ok, result.failed) == (0, 0)
    assert es.bulk_calls == []


def test_index_outcome_rejects_partial_failure():
    """判定纯函数：failed > 0 时绝不判成功（上层必须走失败/重试链）"""
    from app.document.tasks._index import _index_outcome

    outcome = _index_outcome(5, 2)
    assert outcome.ok is False
    assert outcome.failed == 2
    assert "2" in outcome.message


def test_index_outcome_accepts_full_success():
    from app.document.tasks._index import _index_outcome

    outcome = _index_outcome(5, 0)
    assert outcome.ok is True
    assert outcome.failed == 0


def test_index_outcome_rejects_zero_chunks():
    """既有语义：返回 0 chunk 也是失败"""
    from app.document.tasks._index import _index_outcome

    assert _index_outcome(0, 0).ok is False
