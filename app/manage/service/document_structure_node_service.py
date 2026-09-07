"""
文档结构节点持久化服务
负责将内存中的 StructureNodeCandidate 落盘到 MySQL 和 Neo4j 图数据库中
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.text import normalize_entity_name
from app.common.utils import safe_int
from app.config import get_settings
from app.document.structure.models import DocumentStructureNodeCandidate as StructureNodeCandidate

if TYPE_CHECKING:
    from app.db.models.document import DocumentStructureNode
from app.infra.id_generator import next_id
from app.infra.neo4j import get_neo4j

logger = structlog.get_logger(__name__)

_NODE_TYPE_MAP = {
    "document": 0,
    "section": 1,
    "list_item": 2,
    "step": 3,
}


# 与 app/rag/graph/*_graph_service.py 共用同一份归一化实现
_normalize = normalize_entity_name


def _safe_text(text: str | None) -> str:
    return text.strip() if text else ""


async def save_nodes(
    db: AsyncSession, doc_id: str, parse_task_id: str, nodes: list[StructureNodeCandidate]
) -> None:
    """
    保存结构节点到数据库，并同步到 Neo4j 建立图谱拓扑
    """
    if not nodes:
        return

    logger.info("saving structure nodes", doc_id=doc_id, count=len(nodes))

    from sqlalchemy import delete

    from app.db.models.document import Document as Doc
    from app.db.models.document import DocumentStructureNode as Node

    doc_stmt = select(Doc.id).where(Doc.doc_id == doc_id)
    doc_res = await db.execute(doc_stmt)
    doc_internal_id = doc_res.scalar_one_or_none()
    if doc_internal_id is None:
        logger.error("document not found for saving structure nodes", doc_id=doc_id)
        return

    # 先清理该文档原有的旧结构树节点，确保幂等，杜绝重试导致节点累加
    await db.execute(delete(Node).where(Node.document_id == doc_internal_id))

    id_map: dict[int, int] = {}
    for node in nodes:
        db_id = next_id()
        id_map[node.node_no] = db_id
        node.node_id = str(db_id)

    db_entities = []
    for node in nodes:
        db_id = id_map[node.node_no]
        parent_id = id_map.get(node.parent_node_no) if node.parent_node_no else None
        prev_id = id_map.get(node.prev_sibling_node_no) if node.prev_sibling_node_no else None
        next_id_val = id_map.get(node.next_sibling_node_no) if node.next_sibling_node_no else None

        node_type_val = _NODE_TYPE_MAP.get(node.node_type, 0)

        entity = Node(
            id=db_id,
            document_id=doc_internal_id,
            parse_task_id=parse_task_id,
            node_no=node.node_no,
            node_type=node_type_val,
            parent_node_id=parent_id,
            prev_sibling_node_id=prev_id,
            next_sibling_node_id=next_id_val,
            depth=node.depth,
            node_code=node.node_code,
            title=node.title,
            anchor_text=node.anchor_text,
            canonical_path=node.canonical_path,
            section_path=node.section_path,
            content_text=node.content_text,
            item_index=node.item_index,
            status=1,
        )
        db_entities.append(entity)

    db.add_all(db_entities)
    try:
        await db.flush()
        logger.info("mysql save nodes success", doc_id=doc_id, count=len(db_entities))
    except Exception as e:
        logger.error("failed to save nodes to mysql", error=str(e), exc_info=True)
        raise

    if get_settings().neo4j.enabled:
        await _sync_to_neo4j(doc_id, db_entities, doc_internal_id=doc_internal_id)
    else:
        logger.info("neo4j sync skipped (disabled by config)", doc_id=doc_id)

    from app.document.navigation_indexer import NavigationIndexer

    nav_indexer = NavigationIndexer()
    try:
        await nav_indexer.index_nodes(
            doc_id, parse_task_id, db_entities, document_internal_id=doc_internal_id
        )
    except Exception as e:
        logger.error("failed to sync nodes to navigation index", error=str(e))


async def _fetch_document_name(doc_id: str) -> str:
    """读取文档名用于 Neo4j 展示属性；失败返回空串。"""
    try:
        from app.db.models.document import Document as DocModel
        from app.db.session import get_session_factory

        sf = get_session_factory()
        if sf is None:
            return ""
        async with sf() as db:
            res = await db.execute(select(DocModel.document_name).where(DocModel.doc_id == doc_id))
            row = res.scalar_one_or_none()
            return _safe_text(row) if row else ""
    except Exception as e:
        logger.warning("failed to fetch document name", doc_id=doc_id, error=str(e))
        return ""


def _parse_task_value(db_nodes: list[DocumentStructureNode]) -> int:
    """取解析任务 ID（Neo4j 里是整型属性），取不到记 0。"""
    if not db_nodes or not db_nodes[0].parse_task_id:
        return 0
    raw_task_id = db_nodes[0].parse_task_id
    parsed = safe_int(raw_task_id, default=None) if raw_task_id is not None else None
    return parsed if parsed is not None else 0


async def _delete_document_graph(session: Any, db_doc_id: Any, doc_id: str) -> None:
    """清掉该文档已有的 Document / Section / Item 节点（幂等重建）。"""
    await session.run(
        """
            MATCH (n)
            WHERE (n:Document OR n:Section OR n:Item) AND (n.documentId = $documentId OR n.docId = $docId)
            DETACH DELETE n
        """,
        documentId=db_doc_id,
        docId=doc_id,
    )


async def _create_document_node(
    session: Any, db_doc_id: Any, doc_id: str, document_name: str, parse_task_val: int
) -> None:
    """创建 Document 节点（含 parseTaskId + currentVersion + docId）。"""
    await session.run(
        """
            CREATE (d:Document {
              documentId: $documentId,
              docId: $docId,
              documentName: $documentName,
              parseTaskId: $parseTaskId,
              currentVersion: $parseTaskId
            })
        """,
        documentId=db_doc_id,
        docId=doc_id,
        documentName=document_name,
        parseTaskId=parse_task_val,
    )


async def _create_section_node(
    session: Any, n: DocumentStructureNode, db_doc_id: Any, doc_id: str, parse_task_val: int
) -> None:
    """创建 Section 节点（node_type=1）。"""
    await session.run(
        """
            CREATE (s:Section {
              nodeId: $nodeId,
              documentId: $documentId,
              docId: $docId,
              parseTaskId: $parseTaskId,
              nodeNo: $nodeNo,
              depth: $depth,
              parentNodeId: $parentNodeId,
              prevSiblingNodeId: $prevSiblingNodeId,
              nextSiblingNodeId: $nextSiblingNodeId,
              nodeCode: $nodeCode,
              title: $title,
              anchorText: $anchorText,
              sectionPath: $sectionPath,
              canonicalPath: $canonicalPath,
              contentText: $contentText,
              normalizedTitle: $normalizedTitle,
              normalizedPath: $normalizedPath
            })
        """,
        {
            "nodeId": n.id,
            "documentId": db_doc_id,
            "docId": doc_id,
            "parseTaskId": parse_task_val,
            "nodeNo": n.node_no or 0,
            "depth": n.depth or 0,
            "parentNodeId": n.parent_node_id,
            "prevSiblingNodeId": n.prev_sibling_node_id,
            "nextSiblingNodeId": n.next_sibling_node_id,
            "nodeCode": _safe_text(n.node_code),
            "title": _safe_text(n.title),
            "anchorText": _safe_text(n.anchor_text),
            "sectionPath": _safe_text(n.section_path),
            "canonicalPath": _safe_text(n.canonical_path),
            "contentText": _safe_text(n.content_text),
            "normalizedTitle": _normalize(n.title),
            "normalizedPath": _normalize(n.section_path),
        },
    )


async def _create_item_node(
    session: Any, n: DocumentStructureNode, db_doc_id: Any, doc_id: str, parse_task_val: int
) -> None:
    """创建 Item 节点（STEP / LIST_ITEM）。"""
    item_node_type = "STEP" if n.node_type == 3 else "LIST_ITEM"
    await session.run(
        """
            CREATE (i:Item {
              nodeId: $nodeId,
              documentId: $documentId,
              docId: $docId,
              parseTaskId: $parseTaskId,
              nodeNo: $nodeNo,
              nodeType: $nodeType,
              depth: $depth,
              sectionNodeId: $sectionNodeId,
              prevSiblingNodeId: $prevSiblingNodeId,
              nextSiblingNodeId: $nextSiblingNodeId,
              title: $title,
              anchorText: $anchorText,
              sectionPath: $sectionPath,
              canonicalPath: $canonicalPath,
              contentText: $contentText,
              itemIndex: $itemIndex,
              normalizedTitle: $normalizedTitle
            })
        """,
        {
            "nodeId": n.id,
            "documentId": db_doc_id,
            "docId": doc_id,
            "parseTaskId": parse_task_val,
            "nodeNo": n.node_no or 0,
            "nodeType": item_node_type,
            "depth": n.depth or 0,
            "sectionNodeId": n.parent_node_id,
            "prevSiblingNodeId": n.prev_sibling_node_id,
            "nextSiblingNodeId": n.next_sibling_node_id,
            "title": _safe_text(n.title),
            "anchorText": _safe_text(n.anchor_text),
            "sectionPath": _safe_text(n.section_path),
            "canonicalPath": _safe_text(n.canonical_path),
            "contentText": _safe_text(n.content_text),
            "itemIndex": n.item_index,
            "normalizedTitle": _normalize(n.title),
        },
    )


async def _create_structure_nodes(
    session: Any,
    db_nodes: list[DocumentStructureNode],
    db_doc_id: Any,
    doc_id: str,
    parse_task_val: int,
) -> None:
    """按 node_type 逐个投影 Section / Item 节点（DOCUMENT 类型已在步骤 2 建好）。"""
    for n in db_nodes:
        if n.id is None or n.node_type == 0:
            continue
        if n.node_type == 1:
            await _create_section_node(session, n, db_doc_id, doc_id, parse_task_val)
        else:
            await _create_item_node(session, n, db_doc_id, doc_id, parse_task_val)


async def _create_section_relations(session: Any, n: DocumentStructureNode, db_doc_id: Any) -> None:
    """Section 的父子边与兄弟边。"""
    if n.parent_node_id is None:
        await session.run(
            """
                MATCH (d:Document {documentId: $documentId}),
                      (s:Section {documentId: $documentId, nodeId: $nodeId})
                MERGE (d)-[:HAS_SECTION]->(s)
                MERGE (s)-[:BELONGS_TO_DOCUMENT]->(d)
            """,
            documentId=db_doc_id,
            nodeId=n.id,
        )
    else:
        await session.run(
            """
                MATCH (p:Section {documentId: $documentId, nodeId: $parentNodeId}),
                      (s:Section {documentId: $documentId, nodeId: $nodeId})
                MERGE (p)-[:HAS_CHILD]->(s)
            """,
            documentId=db_doc_id,
            parentNodeId=n.parent_node_id,
            nodeId=n.id,
        )

    if n.next_sibling_node_id is not None:
        await session.run(
            """
                MATCH (a:Section {documentId: $documentId, nodeId: $nodeId}),
                      (b:Section {documentId: $documentId, nodeId: $nextNodeId})
                MERGE (a)-[:NEXT_SIBLING]->(b)
                MERGE (b)-[:PREV_SIBLING]->(a)
            """,
            documentId=db_doc_id,
            nodeId=n.id,
            nextNodeId=n.next_sibling_node_id,
        )
    elif n.prev_sibling_node_id is not None:
        await session.run(
            """
                MATCH (a:Section {documentId: $documentId, nodeId: $prevNodeId}),
                      (b:Section {documentId: $documentId, nodeId: $nodeId})
                MERGE (a)-[:NEXT_SIBLING]->(b)
                MERGE (b)-[:PREV_SIBLING]->(a)
            """,
            documentId=db_doc_id,
            prevNodeId=n.prev_sibling_node_id,
            nodeId=n.id,
        )


async def _create_item_relations(session: Any, n: DocumentStructureNode, db_doc_id: Any) -> None:
    """Item 的所属边与兄弟边。"""
    await session.run(
        """
            MATCH (s:Section {documentId: $documentId, nodeId: $sectionNodeId}),
                  (i:Item {documentId: $documentId, nodeId: $nodeId})
            MERGE (s)-[:HAS_ITEM]->(i)
            MERGE (i)-[:BELONGS_TO_SECTION]->(s)
        """,
        documentId=db_doc_id,
        sectionNodeId=n.parent_node_id,
        nodeId=n.id,
    )

    if n.next_sibling_node_id is not None:
        await session.run(
            """
                MATCH (a:Item {documentId: $documentId, nodeId: $nodeId}),
                      (b:Item {documentId: $documentId, nodeId: $nextNodeId})
                MERGE (a)-[:NEXT_ITEM]->(b)
                MERGE (b)-[:PREV_ITEM]->(a)
            """,
            documentId=db_doc_id,
            nodeId=n.id,
            nextNodeId=n.next_sibling_node_id,
        )
    elif n.prev_sibling_node_id is not None:
        await session.run(
            """
                MATCH (a:Item {documentId: $documentId, nodeId: $prevNodeId}),
                      (b:Item {documentId: $documentId, nodeId: $nodeId})
                MERGE (a)-[:NEXT_ITEM]->(b)
                MERGE (b)-[:PREV_ITEM]->(a)
            """,
            documentId=db_doc_id,
            prevNodeId=n.prev_sibling_node_id,
            nodeId=n.id,
        )


async def _create_relations(
    session: Any, db_nodes: list[DocumentStructureNode], db_doc_id: Any
) -> None:
    """建 Document→Section、Section→Section、Section→Item 及各层兄弟边。"""
    for n in db_nodes:
        if n.id is None or n.node_type == 0:
            continue
        if n.node_type == 1:
            await _create_section_relations(session, n, db_doc_id)
        else:
            await _create_item_relations(session, n, db_doc_id)


_NEO4J_INDEX_CQL = (
    "CREATE INDEX document_document_id IF NOT EXISTS FOR (d:Document) ON (d.documentId)",
    "CREATE INDEX section_node_id IF NOT EXISTS FOR (s:Section) ON (s.nodeId)",
    "CREATE INDEX section_document_id IF NOT EXISTS FOR (s:Section) ON (s.documentId)",
    "CREATE INDEX section_document_node_id"
    " IF NOT EXISTS FOR (s:Section) ON (s.documentId, s.nodeId)",
    "CREATE INDEX section_node_code IF NOT EXISTS FOR (s:Section) ON (s.documentId, s.nodeCode)",
    "CREATE INDEX section_title IF NOT EXISTS FOR (s:Section) ON (s.documentId, s.normalizedTitle)",
    "CREATE INDEX item_node_id IF NOT EXISTS FOR (i:Item) ON (i.nodeId)",
    "CREATE INDEX item_document_node_id IF NOT EXISTS FOR (i:Item) ON (i.documentId, i.nodeId)",
    "CREATE INDEX item_index IF NOT EXISTS FOR (i:Item) ON (i.documentId, i.sectionPath, i.itemIndex)",
)


async def _create_indexes(session: Any) -> None:
    """建查询用的索引；失败只告警，不影响节点同步。"""
    try:
        for cql in _NEO4J_INDEX_CQL:
            await session.run(cql)
    except Exception as index_err:
        logger.warning("neo4j index creation failed", error=str(index_err))


async def _sync_to_neo4j(
    doc_id: str,
    db_nodes: list[DocumentStructureNode],
    doc_internal_id: int | None = None,
) -> None:
    """同步节点和关系到 Neo4j（Document / Section / Item 及其层级与兄弟边）。"""
    driver = get_neo4j()
    document_name = await _fetch_document_name(doc_id)

    # 优先使用真实内部整数 ID，绝不能对 UUID doc_id 执行 safe_int 导致归零
    db_doc_id = (
        doc_internal_id
        or (db_nodes[0].document_id if db_nodes and db_nodes[0].document_id else None)
        or safe_int(doc_id, default=0)
    )
    parse_task_val = _parse_task_value(db_nodes)

    try:
        async with driver.session() as session:
            await _delete_document_graph(session, db_doc_id, doc_id)
            await _create_document_node(session, db_doc_id, doc_id, document_name, parse_task_val)
            await _create_structure_nodes(session, db_nodes, db_doc_id, doc_id, parse_task_val)
            await _create_relations(session, db_nodes, db_doc_id)

        logger.info("neo4j sync nodes success", doc_id=doc_id)
        async with driver.session() as session:
            await _create_indexes(session)
    except Exception as e:
        logger.error("failed to sync nodes to neo4j", error=str(e))


async def list_structure_nodes(db: AsyncSession, doc_id: str) -> list[dict]:
    from app.db.models.document import Document as Doc
    from app.db.models.document import DocumentStructureNode as Node

    stmt = (
        select(Node)
        .join(Doc, Doc.id == Node.document_id)
        .where(Doc.doc_id == doc_id)
        .order_by(Node.node_no)
    )
    result = await db.execute(stmt)
    nodes = result.scalars().all()
    return [
        {
            "id": n.id,
            "node_no": n.node_no,
            "node_type": n.node_type,
            "parent_node_id": n.parent_node_id,
            "depth": n.depth,
            "node_code": n.node_code,
            "title": n.title,
            "anchor_text": n.anchor_text,
            "canonical_path": n.canonical_path,
            "section_path": n.section_path,
            "item_index": n.item_index,
            "status": n.status,
        }
        for n in nodes
    ]


async def get_structure_graph(db: AsyncSession, doc_id: str) -> tuple[list[dict], list[dict]]:
    from app.db.models.document import Document as Doc
    from app.db.models.document import DocumentStructureNode as Node

    stmt = (
        select(Node)
        .join(Doc, Doc.id == Node.document_id)
        .where(Doc.doc_id == doc_id)
        .order_by(Node.node_no)
    )
    result = await db.execute(stmt)
    nodes = result.scalars().all()

    node_list = []
    edge_list = []
    for n in nodes:
        node_list.append(
            {
                "id": n.id,
                "node_no": n.node_no,
                "node_type": n.node_type,
                "parent_node_id": n.parent_node_id,
                "depth": n.depth,
                "node_code": n.node_code,
                "title": n.title,
                "anchor_text": n.anchor_text,
                "canonical_path": n.canonical_path,
                "section_path": n.section_path,
                "item_index": n.item_index,
                "status": n.status,
            }
        )
        if n.parent_node_id:
            rel_type = "HAS_ITEM" if n.node_type == 1 else "HAS_SECTION"
            edge_list.append(
                {
                    "parent_id": n.parent_node_id,
                    "child_id": n.id,
                    "rel_type": rel_type,
                }
            )
    return node_list, edge_list
