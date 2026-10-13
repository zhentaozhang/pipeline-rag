"""知识路由的 Elasticsearch 检索实现。"""

from __future__ import annotations

import decimal
from typing import Any

import structlog

from app.infra.es import get_es, get_es_breaker
from app.orchestrator.models import DocumentRouteCandidate, RouteQueryContext

logger = structlog.get_logger(__name__)


class RouteESRepository:
    async def search_lexical_scores(
        self, routing_text: str, index_name: str, size: int, entity_type: str = ""
    ) -> list[dict[str, Any]]:
        if not routing_text:
            return []
        es = get_es()
        if not await es.indices.exists(index=index_name):
            return []

        bool_query: dict[str, Any] = {
            "should": [
                {"term": {"displayName": {"value": routing_text, "boost": 2.0}}},
                {"match_phrase_prefix": {"displayName": {"query": routing_text, "boost": 1.5}}},
                {"match": {"displayName": {"query": routing_text, "boost": 1.0}}},
                {"fuzzy": {"displayName": {"value": routing_text, "boost": 0.5}}},
                {"match_phrase_prefix": {"documentName": {"query": routing_text, "boost": 0.8}}},
                {"wildcard": {"displayName": {"value": f"*{routing_text}*", "boost": 0.3}}},
                {
                    "match": {
                        "routeText": {
                            "query": routing_text,
                            "boost": 0.2,
                            "minimum_should_match": "2<50%",
                        }
                    }
                },
                {"match": {"aliasesText": {"query": routing_text, "boost": 0.3}}},
                {"match": {"examplesText": {"query": routing_text, "boost": 0.3}}},
                {"match": {"descriptionText": {"query": routing_text, "boost": 0.1}}},
            ],
            "minimum_should_match": 1,
        }
        if entity_type:
            bool_query["filter"] = [{"term": {"entityType": entity_type}}]

        query = {"query": {"bool": bool_query}}
        try:
            resp = await es.search(index=index_name, body=query, size=size)
            hits = resp.get("hits", {}).get("hits", [])
            results = []
            for hit in hits:
                source = hit.get("_source", {})
                results.append(
                    {
                        "entityCode": source.get("entityCode"),
                        "documentId": source.get("documentId"),
                        "score": hit.get("_score"),
                    }
                )
            return results
        except Exception:
            logger.warning(
                "ES lexical search query failed",
                index=index_name,
                entity_type=entity_type,
                exc_info=True,
            )
            return []

    async def fallback_es_documents(
        self, ctx: RouteQueryContext, tenant_id: str = "default"
    ) -> list[DocumentRouteCandidate]:
        try:
            es_svc = ElasticsearchKnowledgeRouteIndexService()
            es_results = await es_svc.route_by_query(
                ctx.routing_text or ctx.question, tenant_id=tenant_id, top_k=5
            )
            if es_results:
                return [
                    DocumentRouteCandidate(
                        document_id=str(r.get("_source", {}).get("documentId", "")),
                        document_name=r.get("_source", {}).get("documentName", ""),
                        last_index_task_id=str(r.get("_source", {}).get("lastIndexTaskId", "")),
                        scope_code=r.get("_source", {}).get("scopeCode", ""),
                        scope_name=r.get("_source", {}).get("scopeName", ""),
                        business_category=r.get("_source", {}).get("businessCategory", ""),
                        document_tags=r.get("_source", {}).get("tags", ""),
                        score=decimal.Decimal(str(round(r.get("_score", 0), 4))),
                        reason="ES 路由命中",
                    )
                    for r in es_results
                ]
        except Exception:
            logger.warning("ES fallback document route failed", exc_info=True)
        return []


class ElasticsearchKnowledgeRouteIndexService:
    """知识路由索引的检索/删除服务（原 app/infra/es_services.py）。

    消费方只有 orchestrator（路由检索）与 manage（删文档时清路由快照）。它读的是
    ROUTE_INDEX / Document 表，本来就不是「外部依赖适配」，放在 infra 只是历史遗留。
    """

    _last_refresh_ts: float = 0.0
    _REFRESH_INTERVAL = 5.0

    async def route_by_query(
        self, query_text: str, top_k: int = 5, tenant_id: str = "default"
    ) -> list[dict[str, Any]]:
        """基于用户查询路由到对应的知识域/文档"""
        from app.infra.route_indexer import ROUTE_INDEX as _RI

        es = get_es()

        query = {
            "bool": {
                "must": [
                    {
                        "multi_match": {
                            "query": query_text,
                            "fields": [
                                "routeText^3.0",
                                "displayName^2.0",
                                "documentName^1.5",
                                "scopeName^1.5",
                                "topicName^1.5",
                                "summaryText^1.2",
                                "descriptionText",
                                "aliasesText",
                                "examplesText",
                            ],
                            "type": "best_fields",
                        }
                    }
                ],
                "filter": [{"term": {"tenantId": tenant_id}}],
            }
        }

        try:
            async with get_es_breaker():
                resp = await es.search(index=_RI, query=query, size=top_k)
            hits = resp.get("hits", {}).get("hits", [])

            results = []
            for hit in hits:
                results.append({"_source": hit["_source"], "_score": hit.get("_score", 0.0)})
            return results
        except Exception as e:
            logger.error("elasticsearch route search failed", error=str(e), exc_info=True)
            return []

    async def delete_document_route(self, doc_id: str) -> None:
        """
        删除指定文档的所有路由快照。
        删除知识路由索引：按 entityType=document + documentId 过滤。
        """
        from app.common.utils import safe_int
        from app.infra.route_indexer import ROUTE_INDEX as _RI

        doc_internal_id = safe_int(doc_id, default=0)
        if not doc_internal_id:
            from sqlalchemy import select

            from app.db.models.document import Document
            from app.db.session import get_session_factory

            sf = get_session_factory()
            if sf:
                async with sf() as session:
                    res = await session.execute(
                        select(Document.id).where(Document.doc_id == doc_id)
                    )
                    doc_internal_id = res.scalar_one_or_none() or 0

        es = get_es()
        try:
            async with get_es_breaker():
                await es.delete_by_query(
                    index=_RI,
                    body={
                        "query": {
                            "bool": {
                                "filter": [
                                    {"term": {"entityType": "DOCUMENT"}},
                                    {"term": {"documentId": doc_internal_id}},
                                ]
                            }
                        }
                    },
                    refresh=True,
                )
            logger.info("document route deleted", doc_id=doc_id)
        except Exception as e:
            logger.error("delete document route failed", doc_id=doc_id, error=str(e), exc_info=True)
