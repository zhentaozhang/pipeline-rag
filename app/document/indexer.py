"""
双引擎索引写入
同时将 Chunk 写入 PGVector（向量）+ ES（关键词），建立双通道检索基础
"""

from dataclasses import dataclass, field
from typing import Any

import structlog

from app.common.utils import safe_int
from app.document.chunker import Chunk
from app.infra.es import CHUNK_INDEX, get_es
from app.observability.metrics import ES_BULK_FAILED_TOTAL

logger = structlog.get_logger(__name__)


@dataclass
class BulkIndexResult:
    """ES bulk 写入结果（B0-2）。

    bulk 接口即使部分文档失败也会返回 HTTP 200，错误只出现在 items 里；
    旧实现返回 `len(chunks) - len(errors)`，非 0 即被上层判成功 => 缺失的 chunk
    永远不再补齐。这里把「成功条数 / 失败条数 / 失败明细」显式分开返回。
    """

    ok: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return self.ok + self.failed


def _bulk_item_error(item: dict[str, Any]) -> str | None:
    """从 bulk item 中提取失败描述（写入动作可能是 index/create/update，逐个尝试）"""
    for action in ("index", "create", "update"):
        result = item.get(action)
        if not isinstance(result, dict):
            continue
        error = result.get("error")
        if not error:
            continue
        if isinstance(error, dict):
            return str(error.get("type") or error.get("reason") or error)
        return str(error)
    return None


def enrich_chunk_document(doc: dict[str, Any]) -> dict[str, Any]:
    """把编号类 token 及元数据（生命周期状态、文档类型）写进派生 keyword 字段（供 term 查询精确定位）。

    放在这里而不是 ES 侧：写入与查询必须共用同一套解析，否则两边永远对不上。
    """
    from app.rag.query_tokens import derive_chunk_tokens

    derived = derive_chunk_tokens(doc.get("sectionPath"), doc.get("chunkText"))
    doc_name = (doc.get("documentName") or "").strip()
    status = doc.get("status") or (
        "deprecated" if "已作废" in doc_name or "废止" in doc_name else "active"
    )
    doc_type = doc.get("docType") or (
        "notice"
        if "通知" in doc_name
        else ("process" if any(k in doc_name for k in ("流程", "指引", "规程")) else "policy")
    )
    return doc | {
        "clauseNumber": derived["clauseNumber"],
        "subClauseNumbers": derived["subClauseNumbers"],
        "docNameKeyword": doc_name,
        "gradeCodes": derived["gradeCodes"],
        "cityClasses": derived["cityClasses"],
        "status": status,
        "docType": doc_type,
    }


class DocumentIndexer:
    """
    双引擎索引器：ES 关键词索引 + PGVector 向量索引。
    将文档切片写入 Elasticsearch (全文索引) 和 Neo4j (知识图谱)。
    """

    @staticmethod
    def _compose_index_text(chunk: Chunk) -> str:
        """P0-1 Contextual BM25：有 LLM 生成上下文时前置到索引文本（Anthropic 做法）。

        仅影响 ES 检索匹配；无上下文（默认关闭）时等价于原 `chunk.content`，零行为变化。
        """
        ctx = getattr(chunk, "contextual_context", "") or ""
        return f"{ctx}\n{chunk.content}" if ctx else chunk.content

    async def index_to_es(
        self,
        chunks: list[Chunk],
        doc_title: str = "",
        scope_code: str = "",
        scope_name: str = "",
        business_category: str = "",
        document_tags: str = "",
        tenant_id: str = "default",
        task_id: str = "",
        document_id: int | None = None,
        stage: str = "index",
    ) -> BulkIndexResult:
        """批量写入 Elasticsearch（IK 分词索引）

        返回结构化的 BulkIndexResult：failed > 0 表示有 chunk 没写进去，调用方必须
        让任务失败并重试（ES 写入按 _id 幂等，重试安全），不能吞成"成功"。
        """
        es = get_es()

        # 清理该文档的旧 ES 索引，避免 pipeline 重跑后累积重复
        doc_id = (
            document_id
            or (getattr(chunks[0], "document_id", None) or safe_int(chunks[0].doc_id, default=None))
            if chunks
            else document_id
        )
        if doc_id:
            try:
                await es.delete_by_query(
                    index=CHUNK_INDEX,
                    body={"query": {"term": {"documentId": doc_id}}},
                    refresh=True,
                    ignore_unavailable=True,
                )
            except Exception as e:
                logger.warning(
                    "es delete_by_query failed or index missing", error=str(e), doc_id=doc_id
                )

        child_chunks = [c for c in chunks if c.chunk_type == "child"]
        docs: list[dict[str, Any]] = []

        for chunk in child_chunks:
            docs.append({"index": {"_index": CHUNK_INDEX, "_id": chunk.chunk_id}})
            docs.append(
                enrich_chunk_document(
                    {
                        "chunkId": chunk.chunk_id,
                        "tenantId": tenant_id,
                        "documentId": getattr(chunk, "document_id", None)
                        or document_id
                        or safe_int(chunk.doc_id, default=0),
                        "taskId": safe_int(task_id),
                        "chunkNo": chunk.chunk_index,
                        "documentName": doc_title,
                        "sectionPath": chunk.section_path,
                        "structureNodeId": safe_int(chunk.structure_node_id),
                        "structureNodeType": chunk.structure_node_type
                        if chunk.structure_node_type
                        else 0,
                        "canonicalPath": chunk.canonical_path,
                        "itemIndex": chunk.item_index if chunk.item_index else 0,
                        "knowledgeScopeCode": scope_code,
                        "knowledgeScopeName": scope_name,
                        "businessCategory": business_category,
                        "documentTags": (document_tags or "").split(",") if document_tags else [],
                        "chunkText": self._compose_index_text(chunk),
                    }
                )
            )

        if docs:
            resp = await es.bulk(operations=docs, refresh="wait_for")
            errors: list[str] = []
            for item in resp.get("items") or []:
                detail = _bulk_item_error(item)
                if detail:
                    errors.append(detail)
            if errors:
                ES_BULK_FAILED_TOTAL.labels(stage=stage).inc(len(errors))
                logger.warning(
                    "es index errors",
                    count=len(errors),
                    stage=stage,
                    sample=errors[:3],
                    doc_id=doc_id,
                )
            ok = max(len(child_chunks) - len(errors), 0)
            logger.info("es index done", count=ok, failed=len(errors), stage=stage)
            return BulkIndexResult(ok=ok, failed=len(errors), errors=errors)
        return BulkIndexResult()

    async def index_nodes_to_neo4j(self, doc_id: str) -> int:
        """从 MySQL 读取解析好的层级节点，写入 Neo4j 构建图谱"""
        from app.config import get_settings

        if not get_settings().neo4j.enabled:
            logger.info("Neo4j is disabled, skipping graph injection")
            return 0

        import re

        from sqlalchemy import select

        from app.db.models.document import Document, DocumentStructureNode
        from app.db.session import get_session_factory
        from app.infra.neo4j import get_neo4j

        sf = get_session_factory()
        if sf is None:
            logger.warning("DB factory not initialized")
            return 0

        async with sf() as session:
            doc_stmt = select(Document).where(Document.doc_id == doc_id)
            doc_res = await session.execute(doc_stmt)
            doc_obj = doc_res.scalar_one_or_none()
            if doc_obj is None:
                int_id = safe_int(doc_id, default=0)
                if int_id:
                    doc_res = await session.execute(select(Document).where(Document.id == int_id))
                    doc_obj = doc_res.scalar_one_or_none()
            if doc_obj is None:
                logger.warning("Document not found for neo4j index", doc_id=doc_id)
                return 0
            doc_internal_id = doc_obj.id
            doc_uuid = doc_obj.doc_id
            doc_title = doc_obj.document_name or doc_obj.original_file_name or ""
            stmt = (
                select(DocumentStructureNode)
                .where(DocumentStructureNode.document_id == doc_internal_id)
                .order_by(DocumentStructureNode.node_no)
            )
            res = await session.execute(stmt)
            nodes = res.scalars().all()

        if not nodes:
            logger.info("No structure nodes found for neo4j index", doc_id=doc_id)
            return 0

        driver = get_neo4j()

        def _normalize(text: str | None) -> str:
            if not text:
                return ""
            return re.sub(r"[\s>`*#_\-]+", "", text).lower()

        # 1. 准备节点数据
        node_dicts = []
        for n in nodes:
            node_dicts.append(
                {
                    "nodeId": n.id,
                    "documentId": n.document_id,
                    "docId": doc_uuid,
                    "parseTaskId": safe_int(n.parse_task_id, default=0) if n.parse_task_id else 0,
                    "nodeNo": n.node_no or 0,
                    "nodeType": str(n.node_type) if n.node_type is not None else "",
                    "parentNodeId": n.parent_node_id,
                    "prevSiblingNodeId": n.prev_sibling_node_id,
                    "nextSiblingNodeId": n.next_sibling_node_id,
                    "depth": n.depth or 0,
                    "nodeCode": n.node_code or "",
                    "title": n.title or "",
                    "anchorText": n.anchor_text or "",
                    "sectionPath": n.section_path or "",
                    "canonicalPath": n.canonical_path or "",
                    "contentText": n.content_text or "",
                    "normalizedTitle": _normalize(n.title),
                    "normalizedPath": _normalize(n.section_path),
                }
            )

        async with driver.session() as n_session:
            # 1. 删除旧节点
            await n_session.run(
                "MATCH (n) WHERE n.documentId = $doc_id OR n.docId = $doc_uuid DETACH DELETE n",
                doc_id=doc_internal_id,
                doc_uuid=doc_uuid,
            )

            # 2. 创建 Document 根节点
            await n_session.run(
                """
                MERGE (d:Document {documentId: $doc_id})
                SET d.docId = $doc_uuid, d.title = $doc_title
                """,
                doc_id=doc_internal_id,
                doc_uuid=doc_uuid,
                doc_title=doc_title,
            )

            # 3. 批量创建 Section 节点
            await n_session.run(
                """
                UNWIND $nodes AS n
                CREATE (node:Section {
                    nodeId: n.nodeId,
                    documentId: n.documentId,
                    docId: n.docId,
                    parseTaskId: n.parseTaskId,
                    nodeNo: n.nodeNo,
                    nodeType: n.nodeType,
                    parentNodeId: n.parentNodeId,
                    prevSiblingNodeId: n.prevSiblingNodeId,
                    nextSiblingNodeId: n.nextSiblingNodeId,
                    depth: n.depth,
                    nodeCode: n.nodeCode,
                    title: n.title,
                    anchorText: n.anchorText,
                    sectionPath: n.sectionPath,
                    canonicalPath: n.canonicalPath,
                    contentText: n.contentText,
                    normalizedTitle: n.normalizedTitle,
                    normalizedPath: n.normalizedPath
                })
                """,
                nodes=node_dicts,
            )

            # 4. 建立 Document -> Section 的 HAS_SECTION 关系
            await n_session.run(
                """
                MATCH (d:Document {documentId: $doc_id}), (s:Section {documentId: $doc_id})
                MERGE (d)-[:HAS_SECTION]->(s)
                """,
                doc_id=doc_internal_id,
            )

            # 5. 建立 Section 之间的树形层级关系 HAS_CHILD
            await n_session.run(
                """
                MATCH (child:Section {documentId: $doc_id})
                WHERE child.parentNodeId IS NOT NULL
                MATCH (parent:Section {documentId: $doc_id, nodeId: child.parentNodeId})
                MERGE (parent)-[:HAS_CHILD]->(child)
                """,
                doc_id=doc_internal_id,
            )

            # 6. 建立兄弟节之间的 NEXT_SIBLING 关系
            await n_session.run(
                """
                MATCH (prev:Section {documentId: $doc_id})
                WHERE prev.nextSiblingNodeId IS NOT NULL
                MATCH (nxt:Section {documentId: $doc_id, nodeId: prev.nextSiblingNodeId})
                MERGE (prev)-[:NEXT_SIBLING]->(nxt)
                """,
                doc_id=doc_internal_id,
            )

        logger.info("neo4j index done", doc_id=doc_id, nodes_count=len(nodes))
        return len(nodes)

    async def delete_doc(self, doc_id: str) -> None:
        """删除文档的所有 ES 索引和 Neo4j 图谱节点"""
        from sqlalchemy import select

        from app.db.models.document import Document
        from app.db.session import get_session_factory

        sf = get_session_factory()
        doc_internal_id = safe_int(doc_id, default=None)
        if not doc_internal_id and sf:
            async with sf() as session:
                doc_res = await session.execute(
                    select(Document.id).where(Document.doc_id == doc_id)
                )
                doc_internal_id = doc_res.scalar_one_or_none()

        es = get_es()
        if doc_internal_id:
            try:
                await es.delete_by_query(
                    index=CHUNK_INDEX,
                    body={"query": {"term": {"documentId": doc_internal_id}}},
                    refresh=True,
                    ignore_unavailable=True,
                )
            except Exception as e:
                logger.warning(
                    "es delete_by_query in delete_doc failed", error=str(e), doc_id=doc_id
                )

        from app.config import get_settings

        if get_settings().neo4j.enabled and doc_internal_id:
            from app.infra.neo4j import get_neo4j

            driver = get_neo4j()
            if driver:
                async with driver.session() as session:
                    await session.run(
                        """
                        MATCH (n)
                        WHERE n.documentId = $doc_id OR n.docId = $doc_uuid
                        DETACH DELETE n
                        """,
                        doc_id=doc_internal_id,
                        doc_uuid=doc_id,
                    )

        logger.info("es and neo4j doc deleted", doc_id=doc_id, internal_id=doc_internal_id)
