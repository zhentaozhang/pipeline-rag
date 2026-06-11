"""图查询端口（GraphQueryPort）：只声明签名，复合服务只认端口，新增查询先改这里。

Neo4j 与 MySQL 两个适配器必须逐条实现；方法与降级口径见
docs/engineering-notes.md「app/rag/graph/port.py」。
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from app.rag.graph.models import GraphItem, GraphQueryResult, GraphSection


@runtime_checkable
class GraphQueryPort(Protocol):
    """文档结构图谱的只读查询能力。

    所有方法都以 `doc_id` 定位文档，找不到时返回 `None` / 空列表，不抛异常
    （图谱缺失是常态，不是错误）。
    """

    async def is_graph_available(self, doc_id: str) -> bool: ...

    async def get_document_tree(self, doc_id: str) -> GraphQueryResult | None: ...

    async def find_section_by_id(
        self, doc_id: str, section_node_id: str
    ) -> GraphSection | None: ...

    async def find_section_by_code(self, doc_id: str, node_code: str) -> GraphSection | None: ...

    async def find_section_by_title(self, doc_id: str, title: str) -> GraphSection | None: ...

    async def find_section_by_canonical_path(
        self, doc_id: str, canonical_path: str
    ) -> GraphSection | None: ...

    async def find_best_section(
        self, doc_id: str, topic: str, facet: str
    ) -> GraphSection | None: ...

    async def list_sections(self, doc_id: str) -> list[GraphSection]: ...

    async def list_children(self, doc_id: str, section_node_id: str) -> list[GraphSection]: ...

    async def parent_section(self, doc_id: str, section_node_id: str) -> GraphSection | None: ...

    async def previous_sibling(self, doc_id: str, section_node_id: str) -> GraphSection | None: ...

    async def next_sibling(self, doc_id: str, section_node_id: str) -> GraphSection | None: ...

    async def find_item_by_index(
        self, doc_id: str, section_node_id: str, item_index: int
    ) -> GraphItem | None: ...

    async def list_items(self, doc_id: str, section_node_id: str) -> list[GraphItem]: ...

    async def search_items_in_section(
        self, doc_id: str, section_node_id: str, keyword: str
    ) -> list[GraphItem]: ...


__all__ = ["GraphQueryPort"]
