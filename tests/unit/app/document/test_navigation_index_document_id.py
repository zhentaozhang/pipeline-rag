"""P0-1 回归测试：导航索引 documentId 必须是内部整数 document_id。

历史缺陷链：写入侧 safe_int(uuid) 静默落 0 → 读取侧 int(uuid) 抛 ValueError 被吞
→ reconcile 每天把 documentId=0 的条目判成孤儿删除 ⇒ 导航索引被删空。
契约：documentId == Document.id（内部整数），解析不出就抛错，绝不写 0。
"""

from __future__ import annotations

import contextlib
from types import SimpleNamespace
from typing import Any

import pytest

from app.document import navigation_indexer as nav
from app.document.navigation_indexer import (
    NavigationDocumentIdError,
    NavigationIndexer,
    require_internal_document_id,
)
from app.document.tasks.reconcile import _compute_orphans
from app.infra import es_services

DOC_UUID = "0192f0c8-7f0a-7d3b-9f39-5a1f0d5c1e77"
INTERNAL_ID = 20260101


class _FakeES:
    """最小 ES 客户端替身：记录 bulk / search / delete_by_query"""

    def __init__(self) -> None:
        self.bulk_calls: list[dict[str, Any]] = []
        self.search_calls: list[dict[str, Any]] = []
        self.delete_calls: list[dict[str, Any]] = []

    async def bulk(self, operations: list[dict], refresh: str | None = None) -> dict:
        self.bulk_calls.append({"operations": operations, "refresh": refresh})
        return {"items": [{"index": {"status": 201}} for _ in range(len(operations) // 2)]}

    async def search(self, index: str, body: dict) -> dict:
        self.search_calls.append({"index": index, "body": body})
        return {"hits": {"hits": [{"_score": 1.0, "_source": {"nodeId": 1}}]}}

    async def delete_by_query(self, index: str, body: dict, **kwargs: Any) -> dict:
        self.delete_calls.append({"index": index, "body": body, **kwargs})
        return {"deleted": 1}


@contextlib.asynccontextmanager
async def _noop_breaker():
    yield


def _make_node(node_id: int = 9001, node_type: int = 1) -> SimpleNamespace:
    return SimpleNamespace(
        id=node_id,
        node_type=node_type,
        node_code="1",
        node_no=1,
        depth=1,
        parent_node_id=None,
        prev_sibling_node_id=None,
        next_sibling_node_id=None,
        title="第一章",
        anchor_text="ch1",
        canonical_path="DOC#1",
        section_path="第一章",
        content_text="正文",
        item_index=None,
    )


def _payload_document_id(fake_es: _FakeES) -> Any:
    operations = fake_es.bulk_calls[0]["operations"]
    # bulk 请求是 [action, payload, action, payload, ...]
    return operations[1]["documentId"]


async def _resolve_to_internal(doc_id: str) -> int:
    assert doc_id == DOC_UUID, "只应对 uuid 走 DB 反查"
    return INTERNAL_ID


async def _resolve_nothing(doc_id: str) -> None:
    return None


@pytest.fixture
def fake_es(monkeypatch: pytest.MonkeyPatch) -> _FakeES:
    es = _FakeES()
    monkeypatch.setattr(nav, "get_es", lambda: es)
    return es


async def test_index_nodes_writes_internal_id_for_uuid_doc_id(
    fake_es: _FakeES, monkeypatch: pytest.MonkeyPatch
) -> None:
    """写入 payload 的 documentId 必须是内部整数 id，不能是 safe_int(uuid)=0"""
    monkeypatch.setattr(nav, "fetch_internal_document_id", _resolve_to_internal)

    count = await NavigationIndexer().index_nodes(DOC_UUID, "1001", [_make_node()])

    assert count == 1
    assert _payload_document_id(fake_es) == INTERNAL_ID


async def test_index_nodes_raises_instead_of_writing_zero(
    fake_es: _FakeES, monkeypatch: pytest.MonkeyPatch
) -> None:
    """解析不出内部 id 时必须抛错，绝不能写 documentId=0 的脏数据"""
    monkeypatch.setattr(nav, "fetch_internal_document_id", _resolve_nothing)

    with pytest.raises(NavigationDocumentIdError):
        await NavigationIndexer().index_nodes(DOC_UUID, "1001", [_make_node()])

    assert fake_es.bulk_calls == []


async def test_index_nodes_prefers_caller_supplied_internal_id(fake_es: _FakeES) -> None:
    """调用方已知内部 id 时直接使用，不再反查 DB"""
    count = await NavigationIndexer().index_nodes(
        DOC_UUID, "1001", [_make_node()], document_internal_id=INTERNAL_ID
    )

    assert count == 1
    assert _payload_document_id(fake_es) == INTERNAL_ID


def test_require_internal_document_id_rejects_non_numeric_values() -> None:
    """documentId 契约：正整数/internal id 字符串通过，其它一律抛错"""
    assert require_internal_document_id(INTERNAL_ID) == INTERNAL_ID
    assert require_internal_document_id(str(INTERNAL_ID)) == INTERNAL_ID
    for bad in (DOC_UUID, 0, "0", -3, None, "abc", True):
        with pytest.raises(NavigationDocumentIdError):
            require_internal_document_id(bad)


async def test_navigation_delete_doc_uses_internal_id(
    fake_es: _FakeES, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(nav, "fetch_internal_document_id", _resolve_to_internal)

    await NavigationIndexer().delete_doc(DOC_UUID)

    assert fake_es.delete_calls[0]["body"]["query"]["term"]["documentId"] == INTERNAL_ID


async def test_navigation_delete_doc_skips_when_unresolvable(
    fake_es: _FakeES, monkeypatch: pytest.MonkeyPatch
) -> None:
    """读路径解析失败只跳过（不写 0、不抛穿），避免误删 documentId=0 的条目"""
    monkeypatch.setattr(nav, "fetch_internal_document_id", _resolve_nothing)

    await NavigationIndexer().delete_doc(DOC_UUID)

    assert fake_es.delete_calls == []


async def test_es_service_search_sections_uses_internal_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """app/infra/es_services.py 读取侧不得再 int(uuid)（uuid → ValueError 被吞）"""
    monkeypatch.setattr(nav, "fetch_internal_document_id", _resolve_to_internal)
    fake_es = _FakeES()
    monkeypatch.setattr(es_services, "get_es", lambda: fake_es)
    monkeypatch.setattr(es_services, "get_es_breaker", _noop_breaker)

    hits = await es_services.ElasticsearchDocumentNavigationIndexService().search_sections(
        DOC_UUID, ["第一章"]
    )

    assert hits
    filters = fake_es.search_calls[0]["body"]["query"]["bool"]["filter"]
    assert {"term": {"documentId": INTERNAL_ID}} in filters


async def test_es_service_delete_document_uses_internal_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(nav, "fetch_internal_document_id", _resolve_to_internal)
    fake_es = _FakeES()
    monkeypatch.setattr(es_services, "get_es", lambda: fake_es)
    monkeypatch.setattr(es_services, "get_es_breaker", _noop_breaker)

    await es_services.ElasticsearchDocumentNavigationIndexService().delete_document(DOC_UUID)

    assert fake_es.delete_calls[0]["body"]["query"]["bool"]["filter"][0] == {
        "term": {"documentId": INTERNAL_ID}
    }


async def test_reconcile_keeps_document_indexed_with_internal_id(
    fake_es: _FakeES, monkeypatch: pytest.MonkeyPatch
) -> None:
    """reconcile 用 Document.id 做合法集合：写入的 documentId 不能被判成孤儿"""
    monkeypatch.setattr(nav, "fetch_internal_document_id", _resolve_to_internal)

    await NavigationIndexer().index_nodes(DOC_UUID, "1001", [_make_node(), _make_node(9002)])

    stored_ids = {_payload_document_id(fake_es)}  # ES terms agg 抽出的 documentId
    valid_ids = {INTERNAL_ID}  # MySQL Document.id

    assert _compute_orphans(stored_ids, valid_ids) == []
