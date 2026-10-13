"""
ES Navigation Index 写入
将 DocumentStructureNode 同步到 ES 的 navigation_index 中，提供章节级的全文检索能力。
ES 导航索引服务。
"""

from typing import Any

import structlog

from app.common.utils import safe_int
from app.config import get_settings
from app.db.models.document import DocumentStructureNode
from app.infra.es import get_es

logger = structlog.get_logger(__name__)

# B1-4：与 app/infra/es.py 的 NAVIGATION_INDEX 同源（ES_NAVIGATION_INDEX_NAME）
NAVIGATION_INDEX = get_settings().es.navigation_index_name
DEFAULT_SEARCH_SIZE = 8
MAX_SEARCH_SIZE = 20
SECTION_NODE_TYPE = 0  # DocumentStructureNodeTypeEnum.SECTION


class NavigationDocumentIdError(ValueError):
    """导航索引 documentId 契约错误：必须是内部整数 document_id（Document.id）"""


def require_internal_document_id(value: object) -> int:
    """把 documentId 严格校验为内部整数 ID（> 0），非法值直接抛错。

    历史实现用 safe_int(uuid) == 0 静默兜底，导致写入 documentId=0 的条目每天被
    reconcile 判成孤儿删除、读取侧 int(uuid) 抛 ValueError 被吞掉。
    契约统一为"内部整数 document_id"，解析不出就报错，绝不写 0。
    """
    if isinstance(value, bool):
        raise NavigationDocumentIdError(f"invalid documentId: {value!r}")
    if isinstance(value, int):
        if value > 0:
            return value
        raise NavigationDocumentIdError(f"invalid documentId: {value!r}")
    if isinstance(value, str) and value.isascii() and value.isdigit() and int(value) > 0:
        return int(value)
    raise NavigationDocumentIdError(
        f"invalid documentId: {value!r} (expect internal integer document id)"
    )


async def fetch_internal_document_id(doc_id: str) -> int | None:
    """按外部 doc_id 反查内部整数 document_id；查不到返回 None"""
    from sqlalchemy import select

    from app.db.models.document import Document
    from app.db.session import get_session_factory

    sf = get_session_factory()
    if not sf:
        return None
    async with sf() as session:
        res = await session.execute(select(Document.id).where(Document.doc_id == doc_id))
        found = res.scalar_one_or_none()
    return int(found) if found else None


async def resolve_internal_document_id(doc_id: str, internal_id: int | None = None) -> int:
    """解析导航索引 documentId（统一契约：内部整数 Document.id）。

    优先级：调用方显式传入的内部 ID → doc_id 本身是数字 → 用 doc_id 反查数据库。
    全部失败时抛 NavigationDocumentIdError，绝不返回 0。
    """
    if internal_id is not None:
        return require_internal_document_id(internal_id)
    try:
        return require_internal_document_id(doc_id)
    except NavigationDocumentIdError:
        found = await fetch_internal_document_id(doc_id)
        if found is None:
            raise NavigationDocumentIdError(
                f"cannot resolve internal document id for doc_id={doc_id!r}"
            ) from None
        return found


class NavigationIndexer:
    """文档大纲（Navigation）全文索引器"""

    async def index_nodes(
        self,
        doc_id: str,
        parse_task_id: str | None,
        nodes: list[DocumentStructureNode],
        document_internal_id: int | None = None,
    ) -> int:
        """
        批量写入 Elasticsearch。

        documentId 统一写内部整数 Document.id（document_internal_id 已知时直接传入，
        避免多一次反查）；解析不出内部 ID 时抛 NavigationDocumentIdError，绝不写 0。
        """
        es = get_es()

        # 索引标题节点（node_type == 1 表示 Heading）和章节节点（node_type == 0）
        target_nodes = [
            n
            for n in nodes
            if n.node_type in (0, 1) and (n.content_text or n.title or n.section_path)
        ]
        if not target_nodes:
            return 0

        internal_id = await resolve_internal_document_id(doc_id, document_internal_id)

        # B4-5：整篇重建前先清掉该文档的旧节点。重解析会重新生成
        # DocumentStructureNode.id，所以 _id=str(node.id) 每次都是新 _id，
        # 仅靠确定性 _id + bulk overwrite 挡不住累积 —— 必须按 documentId purge。
        await self._purge_document_nodes(es, internal_id, doc_id)

        docs: list[dict[str, Any]] = []
        for node in target_nodes:
            docs.append({"index": {"_index": NAVIGATION_INDEX, "_id": str(node.id)}})
            docs.append(
                {
                    "nodeId": safe_int(node.id),
                    "documentId": internal_id,
                    "parseTaskId": safe_int(parse_task_id),
                    "nodeType": str(node.node_type) if node.node_type is not None else "",
                    "nodeCode": node.node_code or "",
                    "nodeNo": node.node_no or 0,
                    "depth": node.depth or 0,
                    "parentNodeId": node.parent_node_id or 0,
                    "title": node.title or "",
                    "anchorText": node.anchor_text or "",
                    "sectionPath": node.section_path or "",
                    "canonicalPath": node.canonical_path or "",
                    "contentText": node.content_text or "",
                    "itemIndex": node.item_index or 0,
                }
            )

        if docs:
            resp = await es.bulk(operations=docs, refresh="wait_for")
            errors = [item for item in resp["items"] if "error" in item.get("index", {})]
            if errors:
                logger.warning("es navigation index errors", count=len(errors))
            logger.info(
                "es navigation index done", doc_id=doc_id, count=len(target_nodes) - len(errors)
            )
            return len(target_nodes) - len(errors)
        return 0

    async def _purge_document_nodes(self, es: Any, internal_id: int, doc_id: str) -> None:
        """按 documentId 清空该文档的旧导航节点（重解析/重复上传防膨胀）。

        失败只告警不抛：删除失败最坏是本章节多出重复条目，而中断写入会让整篇
        章节索引缺失（更糟）；下一次重建会再清一次。
        """
        try:
            await es.delete_by_query(
                index=NAVIGATION_INDEX,
                body={"query": {"term": {"documentId": internal_id}}},
                refresh=True,
                conflicts="proceed",
            )
        except Exception as e:
            logger.error(
                "es navigation purge failed",
                doc_id=doc_id,
                internal_id=internal_id,
                error=str(e),
            )
            return
        logger.info("es navigation purged", doc_id=doc_id, internal_id=internal_id)

    async def delete_doc(self, doc_id: str) -> None:
        """删除该文档所有的 Navigation 索引（documentId 与写入侧同一契约）"""
        try:
            internal_id = await resolve_internal_document_id(doc_id)
        except NavigationDocumentIdError as e:
            # 解析不出内部 ID 时只能跳过：写 0 会误删 documentId=0 的历史脏数据
            logger.warning("es navigation delete skipped", doc_id=doc_id, error=str(e))
            return
        es = get_es()
        await es.delete_by_query(
            index=NAVIGATION_INDEX,
            body={"query": {"term": {"documentId": internal_id}}},
        )
        logger.info("es navigation doc deleted", doc_id=doc_id, internal_id=internal_id)

    async def search_sections(self, doc_id: str, query_text: str, top_k: int = 5) -> list[dict]:
        """
        全文本查询相关章节。
        模拟 ES 文档导航章节搜索
        加权：title^20, sectionPath^15, canonicalPath^5, contentText
        """
        try:
            internal_id = await resolve_internal_document_id(doc_id)
        except NavigationDocumentIdError as e:
            logger.warning("es navigation search skipped", doc_id=doc_id, error=str(e))
            return []
        es = get_es()
        body = {
            "query": {
                "bool": {
                    "must": [
                        {"term": {"documentId": internal_id}},
                        {
                            "multi_match": {
                                "query": query_text,
                                "fields": [
                                    "title^20",
                                    "sectionPath^15",
                                    "canonicalPath^5",
                                    "contentText",
                                ],
                            }
                        },
                    ]
                }
            },
            "size": top_k,
        }

        try:
            res = await es.search(index=NAVIGATION_INDEX, body=body)
            hits = res.get("hits", {}).get("hits", [])
            return [hit["_source"] for hit in hits]
        except Exception as e:
            logger.error(
                "es navigation search failed",
                error=str(e),
                doc_id=doc_id,
                query=query_text,
                exc_info=True,
            )
            return []


class ElasticsearchDocumentNavigationIndexService:
    """导航索引的读/删服务（原 app/infra/es_services.py）。

    消费方只有 orchestrator/navigation_analyzer（按章节名找锚点）。放在 infra 时
    它必须懒导入 app.document.* 来解析内部 documentId —— 那是用技巧掩盖错位：
    领域服务不该住在基础设施层。
    """

    async def delete_document(self, doc_id: str) -> None:
        """删除指定文档的所有章节索引（documentId 与写入侧同一契约：内部整数 ID）"""
        from app.infra.es import NAVIGATION_INDEX, get_es, get_es_breaker

        try:
            internal_id = await resolve_internal_document_id(doc_id)
        except NavigationDocumentIdError as e:
            logger.warning("es navigation delete skipped", doc_id=doc_id, error=str(e))
            return
        es = get_es()
        try:
            async with get_es_breaker():
                await es.delete_by_query(
                    index=NAVIGATION_INDEX,
                    body={"query": {"bool": {"filter": [{"term": {"documentId": internal_id}}]}}},
                )
        except Exception as e:
            logger.error(
                "elasticsearch delete navigation index failed", error=str(e), exc_info=True
            )

    async def search_sections(
        self,
        doc_id: str,
        query_texts: list[str],
        size: int = 8,
    ) -> list[dict[str, Any]]:
        """
        多字段加权章节搜索。
        搜索章节：matchPhrase(20x) + multiMatch multi-field。
        """
        from app.infra.es import NAVIGATION_INDEX, get_es, get_es_breaker

        if not query_texts:
            return []

        try:
            internal_id = await resolve_internal_document_id(doc_id)
        except NavigationDocumentIdError as e:
            logger.warning("es navigation search skipped", doc_id=doc_id, error=str(e))
            return []
        es = get_es()
        should_clauses: list[dict[str, Any]] = []
        for qt in query_texts:
            should_clauses.append({"match_phrase": {"title": {"query": qt, "boost": 20.0}}})
            should_clauses.append({"match_phrase": {"sectionPath": {"query": qt, "boost": 15.0}}})
            should_clauses.append(
                {
                    "multi_match": {
                        "query": qt,
                        "fields": [
                            "title^10",
                            "sectionPath^8",
                            "anchorText^5",
                            "contentText",
                        ],
                        "type": "best_fields",
                    }
                }
            )
        body: dict[str, Any] = {
            "query": {
                "bool": {
                    "filter": [
                        {"term": {"documentId": internal_id}},
                        {"term": {"nodeType": "1"}},
                    ],
                    "should": should_clauses,
                    "minimum_should_match": 1,
                }
            },
            "size": min(size, 20),
        }
        try:
            async with get_es_breaker():
                res = await es.search(index=NAVIGATION_INDEX, body=body)
            hits = res.get("hits", {}).get("hits", [])
            return [{"_score": h["_score"], **h["_source"]} for h in hits]
        except Exception as e:
            logger.error("es search_sections failed", doc_id=doc_id, error=str(e), exc_info=True)
            return []
