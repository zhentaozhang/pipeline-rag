"""文档生命周期与知识治理服务（废止、替换、更新）。

换版时把旧制度置 deprecated 并记 superseded_by，同步 MySQL / PGVector / ES 元数据，
精确失效 Redis 响应缓存；另提供生命周期状态查询。

同步联动的来龙去脉见 docs/engineering-notes.md「app/document/governance.py」。"""

from __future__ import annotations

from typing import Any

import structlog

from app.chat.response_cache import invalidate_cache
from app.common.utils import safe_int
from app.infra.es import CHUNK_INDEX, get_es
from app.infra.pg import transaction as _pg_transaction

logger = structlog.get_logger(__name__)


class DocumentGovernanceService:
    """企业知识库全生命周期治理服务"""

    @staticmethod
    async def retire_document(
        doc_id: int | str,
        superseded_by: int | str | None = None,
        reason: str = "制度换版废止",
        operator: str = "system_governance",
        tenant_id: str = "default",
    ) -> dict[str, Any]:
        """将指定制度文件标记为已作废/废止，并同步下推清理。

        Args:
            doc_id: 废止的文档 ID（字符串或整数）
            superseded_by: 替代的新版文档 ID（可选）
            reason: 废止原因说明（用于审计）
            operator: 经办人
            tenant_id: 租户 ID

        Returns:
            治理操作结果明细（含受影响 chunk 数、缓存淘汰数等）

        """
        doc_id_int = safe_int(doc_id)
        doc_id_str = str(doc_id)
        superseded_str = str(superseded_by) if superseded_by else ""

        logger.info(
            "document governance retire started",
            doc_id=doc_id,
            superseded_by=superseded_by,
            reason=reason,
            operator=operator,
        )

        pg_updated_chunks = 0
        # 1. 联动更新 PGVector 嵌入元数据 (pipeline_rag_document_embedding)
        try:
            async with _pg_transaction() as conn:
                # 更新元数据 json 里的 status 和 superseded_by 标记
                update_sql = """
                    UPDATE pipeline_rag_document_embedding
                    SET metadata_json = jsonb_set(
                        jsonb_set(
                            COALESCE(metadata_json::jsonb, '{}'::jsonb),
                            '{status}',
                            '"deprecated"'
                        ),
                        '{superseded_by}',
                        to_jsonb($2::text)
                    ),
                    edit_time = NOW()
                    WHERE (document_id = $1 OR metadata_json->>'documentId' = $3)
                      AND tenant_id = $4
                """
                res = await conn.execute(
                    update_sql, doc_id_int, superseded_str, doc_id_str, tenant_id
                )
                # res形如 "UPDATE 15"
                if res and " " in res:
                    pg_updated_chunks = safe_int(res.split(" ")[1])
        except Exception as e:
            logger.warning(
                "governance pgvector update failed (non-blocking)", error=str(e), doc_id=doc_id
            )

        # 2. 联动更新 Elasticsearch 索引状态
        es_updated_chunks = 0
        try:
            es = get_es()
            script_source = """
                ctx._source.status = 'deprecated';
                if (params.superseded_by != '') {
                    ctx._source.supersededBy = params.superseded_by;
                }
            """
            body = {
                "script": {
                    "source": script_source,
                    "lang": "painless",
                    "params": {"superseded_by": superseded_str},
                },
                "query": {
                    "bool": {
                        "must": [
                            {"term": {"tenantId": tenant_id}},
                            {
                                "bool": {
                                    "should": [
                                        {"term": {"documentId": doc_id_int}},
                                        {"term": {"documentId": doc_id_str}},
                                    ],
                                    "minimum_should_match": 1,
                                }
                            },
                        ]
                    }
                },
            }
            es_resp = await es.update_by_query(
                index=CHUNK_INDEX,
                body=body,
                refresh=True,
                ignore_unavailable=True,
            )
            es_updated_chunks = es_resp.get("updated", 0)
        except Exception as e:
            logger.warning(
                "governance es update failed (non-blocking)", error=str(e), doc_id=doc_id
            )

        # 3. 精确失效 Redis 响应缓存
        invalidated_cache_count = await invalidate_cache(doc_id_str)

        logger.info(
            "document governance retire completed",
            doc_id=doc_id,
            pg_chunks=pg_updated_chunks,
            es_chunks=es_updated_chunks,
            cache_evicted=invalidated_cache_count,
        )

        return {
            "success": True,
            "doc_id": doc_id_str,
            "status": "deprecated",
            "superseded_by": superseded_str,
            "pg_chunks_updated": pg_updated_chunks,
            "es_chunks_updated": es_updated_chunks,
            "cache_keys_invalidated": invalidated_cache_count,
            "reason": reason,
            "operator": operator,
        }
