"""B4-5 回归测试：导航索引重建必须先清旧节点，否则重复章节累积。

历史缺陷：index_nodes 用 _id=str(node.id) 直接 bulk；重解析会重新生成
DocumentStructureNode 主键 ⇒ 上一轮节点永远留在 ES，同一文档的章节被检索两次。

方案：按 documentId 先 delete_by_query 再写（而非"确定性 _id + 覆盖"），
因为重解析后 node.id 全变，确定性 _id 覆盖不到上一轮条目。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.document import navigation_indexer as nav
from app.document.navigation_indexer import (
    NavigationDocumentIdError,
    NavigationIndexer,
)

DOC_UUID = "0192f0c8-7f0a-7d3b-9f39-5a1f0d5c1e77"
INTERNAL_ID = 20260101


class _OrderedFakeES:
    """记录调用顺序的 ES 替身：验证先删后写"""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.delete_calls: list[dict[str, Any]] = []
        self.bulk_calls: list[dict[str, Any]] = []

    async def delete_by_query(self, index: str, body: dict, **kwargs: Any) -> dict:
        self.events.append("delete_by_query")
        self.delete_calls.append({"index": index, "body": body, **kwargs})
        return {"deleted": 2}

    async def bulk(self, operations: list[dict], refresh: str | None = None) -> dict:
        self.events.append("bulk")
        self.bulk_calls.append({"operations": operations, "refresh": refresh})
        return {"items": [{"index": {"status": 201}} for _ in range(len(operations) // 2)]}


def _make_node(node_id: int) -> SimpleNamespace:
    return SimpleNamespace(
        id=node_id,
        node_type=1,
        node_code="1",
        node_no=1,
        depth=1,
        parent_node_id=None,
        title="第一章",
        anchor_text="ch1",
        canonical_path="DOC#1",
        section_path="第一章",
        content_text="正文",
        item_index=None,
    )


async def _resolve_nothing(_doc_id: str) -> None:
    return None


@pytest.fixture
def fake_es(monkeypatch: pytest.MonkeyPatch) -> _OrderedFakeES:
    es = _OrderedFakeES()
    monkeypatch.setattr(nav, "get_es", lambda: es)
    return es


async def test_index_nodes_purges_old_nodes_before_bulk(
    fake_es: _OrderedFakeES,
) -> None:
    count = await NavigationIndexer().index_nodes(
        DOC_UUID, "1001", [_make_node(1), _make_node(2)], document_internal_id=INTERNAL_ID
    )

    assert fake_es.events == ["delete_by_query", "bulk"]
    assert fake_es.delete_calls[0]["index"] == nav.NAVIGATION_INDEX
    assert fake_es.delete_calls[0]["body"]["query"]["term"]["documentId"] == INTERNAL_ID
    assert count == 2


async def test_index_nodes_resolves_internal_id_before_purge(
    fake_es: _OrderedFakeES, monkeypatch: pytest.MonkeyPatch
) -> None:
    """uuid 场景：先解析出内部 id 再按该 id 清理，不能拿 uuid/0 去删"""

    async def _resolve(_doc_id: str) -> int:
        return INTERNAL_ID

    monkeypatch.setattr(nav, "fetch_internal_document_id", _resolve)

    await NavigationIndexer().index_nodes(DOC_UUID, "1001", [_make_node(1)])

    assert fake_es.delete_calls[0]["body"]["query"]["term"]["documentId"] == INTERNAL_ID
    assert fake_es.delete_calls[0]["body"]["query"]["term"]["documentId"] != 0


async def test_index_nodes_neither_deletes_nor_writes_when_id_unresolvable(
    fake_es: _OrderedFakeES, monkeypatch: pytest.MonkeyPatch
) -> None:
    """documentId 解析失败：既不删（避免误删别的文档）也不写（避免脏 documentId）"""
    monkeypatch.setattr(nav, "fetch_internal_document_id", _resolve_nothing)

    with pytest.raises(NavigationDocumentIdError):
        await NavigationIndexer().index_nodes(DOC_UUID, "1001", [_make_node(1)])

    assert fake_es.delete_calls == []
    assert fake_es.bulk_calls == []


async def test_purge_failure_does_not_block_write(
    fake_es: _OrderedFakeES, monkeypatch: pytest.MonkeyPatch
) -> None:
    """清理失败只记 error：丢掉整篇导航索引比留下（下次重建会被再清的）重复条目更糟"""

    async def _boom(*_args: Any, **_kwargs: Any) -> dict:
        raise RuntimeError("es delete timeout")

    monkeypatch.setattr(fake_es, "delete_by_query", _boom)

    count = await NavigationIndexer().index_nodes(
        DOC_UUID, "1001", [_make_node(1)], document_internal_id=INTERNAL_ID
    )

    assert count == 1
    assert len(fake_es.bulk_calls) == 1
