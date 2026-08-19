"""关键词检索通道（Elasticsearch + IK 分词）。

查询分两路：自然语言走 multi_match（or），编号类精确值走高 boost 子句。命名理由与实测
数据见 docs/engineering-notes.md「app/rag/channels/keyword.py」。"""

from typing import Any

import structlog

from app.common.text import normalize_step_numeral
from app.common.utils import safe_int
from app.config import get_settings
from app.config.access import cfg
from app.contracts import Evidence, SubQuestion
from app.infra.circuit_breaker import CircuitBreakerConfig, CircuitBreakerRegistry
from app.infra.es import CHUNK_INDEX, get_es
from app.rag.evidence_meta import leaf_section_title

logger = structlog.get_logger(__name__)
settings = get_settings()

# 关键词回落专用熔断器：**刻意不复用 `pg` 熔断器**。
# 回落 SQL 是无索引全表 LIKE，ES 抖动时它会把 asyncpg 连接池和 `pg` 熔断器一起打挂，
# 而向量通道共用同一个 `pg` 熔断器 → 关键词通道的降级路径会连带主检索不可用。
_pg_fallback_breaker = CircuitBreakerRegistry.get_or_register(
    "pg_keyword_fallback",
    CircuitBreakerConfig(
        name="pg_keyword_fallback",
        failure_threshold=settings.rag.keyword_pg_fallback_failure_threshold,
        recovery_timeout=settings.rag.keyword_pg_fallback_recovery_seconds,
        timeout=settings.rag.keyword_pg_fallback_timeout_ms / 1000.0,
    ),
)


class KeywordRetrievalChannel:
    """
    基于 Elasticsearch 的全文关键词匹配。
      - multi_match (operator=or): sectionPath^3, documentName^2, knowledgeScopeName^1, chunkText
      - 结构化子句: 第N条 / N.M / 《文档名》 / 职级 / 城市类别（由 query_tokens 抽取）
      - 可选 filter 子句：文档路由、章节路径、结构化导航
      - 最低 should 匹配: minimum_should_match=1
    """

    @staticmethod
    def _build_es_query(query_text: str, sub_q: SubQuestion, limit: int) -> dict:
        from app.rag.query_tokens import extract_query_tokens

        tokens = extract_query_tokens(query_text)
        should_clauses: list[dict[str, Any]] = [
            {
                "multi_match": {
                    "query": query_text,
                    "fields": [
                        "sectionPath^3",
                        "documentName^2",
                        "knowledgeScopeName^1",
                        "chunkText",
                    ],
                    "type": "best_fields",
                    # operator=or：中文整句 phrase 几乎不可能命中（实测 78/78 零命中），
                    # 改成"部分词命中即可"，再用 minimum_should_match 控制下限。
                    "operator": "or",
                    "minimum_should_match": getattr(
                        settings.rag, "keyword_minimum_should_match", "2<60%"
                    ),
                }
            }
        ]
        # 结构化精确值：编号/子条款/文档名/职级/城市类别，各自独立加权
        for clause in tokens.clauses:
            should_clauses.append(
                {"match_phrase": {"sectionPath": {"query": f"第{clause}条", "boost": 8.0}}}
            )
            should_clauses.append(
                {"match_phrase": {"chunkText": {"query": f"第{clause}条", "boost": 4.0}}}
            )
        for subclause in tokens.subclauses:
            should_clauses.append(
                {"match_phrase": {"chunkText": {"query": subclause, "boost": 6.0}}}
            )
        for doc_name in tokens.doc_names:
            should_clauses.append(
                {"match_phrase": {"documentName": {"query": doc_name, "boost": 5.0}}}
            )
        for grade in tokens.grades:
            should_clauses.append({"match": {"chunkText": {"query": grade, "boost": 3.0}}})
        for city_class in tokens.city_classes:
            should_clauses.append(
                {"match": {"chunkText": {"query": f"{city_class}类城市", "boost": 2.0}}}
            )
        # 派生 keyword 字段的精确 term：编号在语料里是闭集，term 命中比 phrase 更可靠
        for clause in tokens.clauses:
            should_clauses.append({"term": {"clauseNumber": {"value": clause, "boost": 10.0}}})
        for subclause in tokens.subclauses:
            should_clauses.append(
                {"term": {"subClauseNumbers": {"value": subclause, "boost": 8.0}}}
            )
        for doc_name in tokens.doc_names:
            should_clauses.append(
                {"term": {"docNameKeyword": {"value": doc_name.lower(), "boost": 6.0}}}
            )
        for grade in tokens.grades:
            should_clauses.append({"term": {"gradeCodes": {"value": grade, "boost": 4.0}}})
        for city_class in tokens.city_classes:
            should_clauses.append({"term": {"cityClasses": {"value": city_class, "boost": 3.0}}})

        # 针对改写提取的关键词单独注入 should 加权匹配，避免污染主查询语法
        if getattr(sub_q, "query_context_hints", None):
            for kw in sub_q.query_context_hints[:5]:
                if kw and kw != query_text:
                    should_clauses.append({"match": {"chunkText": {"query": kw, "boost": 2.0}}})

        # 业务同义词扩展注入：将员工口语俗称与规章对齐词项作为 should 加权匹配 (助推召回率)
        try:
            from app.rag.synonym_expander import SynonymExpander

            syn_terms = SynonymExpander.get_instance().expand_query_terms(query_text)
            for syn in syn_terms:
                should_clauses.append({"match": {"chunkText": {"query": syn, "boost": 1.8}}})
        except Exception as e:
            # 同义词扩展是纯增强路径：失败只降级为"不加权"，绝不能拖垮检索主链路。
            logger.warning("synonym expansion failed, continuing without expansion", error=str(e))

        # 过滤条件值类型混杂（str / int / list），显式标注避免被首个子句收敛成 str
        filter_clauses: list[dict[str, Any]] = []
        # 租户过滤必须 fail-closed：缺失/空白时收敛到 default，避免跨租户检索。
        filter_clauses.append({"term": {"tenantId": (sub_q.tenant_id or "").strip() or "default"}})
        if sub_q.doc_ids:
            filter_clauses.append(
                {
                    "terms": {
                        "documentId": [d for d in (safe_int(x) for x in sub_q.doc_ids) if d != 0]
                    }
                }
            )
        if sub_q.structure_node_id is not None:
            filter_clauses.append({"term": {"structureNodeId": sub_q.structure_node_id}})
        if sub_q.section_path:
            filter_clauses.append({"match_phrase": {"sectionPath": sub_q.section_path}})
        if sub_q.canonical_path:
            filter_clauses.append({"prefix": {"canonicalPath": sub_q.canonical_path}})
        if sub_q.item_index is not None:
            filter_clauses.append({"term": {"itemIndex": sub_q.item_index}})
        if sub_q.document_name_hints:
            name_should = []
            for hint in sub_q.document_name_hints:
                name_should.append({"match_phrase": {"documentName": hint}})
            filter_clauses.append({"bool": {"should": name_should, "minimum_should_match": 1}})
        if sub_q.business_category_hints:
            filter_clauses.append({"terms": {"businessCategory": sub_q.business_category_hints}})
        if sub_q.document_tag_hints:
            filter_clauses.append({"terms": {"documentTags": sub_q.document_tag_hints}})

        # 文档生命周期与类型下推过滤：status_filter 显式指定时优先；
        # 否则 include_deprecated is not True（None/False）时只看现行有效文档。
        # 统一判据与向量通道一致：None 与 False 等价（默认仅召回 active），仅 True 放行作废文档。
        if getattr(sub_q, "status_filter", None):
            filter_clauses.append({"term": {"status": sub_q.status_filter}})
        elif getattr(sub_q, "include_deprecated", None) is not True:
            filter_clauses.append(
                {
                    "bool": {
                        "should": [
                            {"term": {"status": "active"}},
                            {"bool": {"must_not": {"exists": {"field": "status"}}}},
                        ],
                        "minimum_should_match": 1,
                    }
                }
            )
        if getattr(sub_q, "doc_type", None):
            filter_clauses.append({"term": {"docType": sub_q.doc_type}})

        return {
            "query": {
                "bool": {
                    "filter": filter_clauses,
                    "should": should_clauses,
                    "minimum_should_match": 1,
                }
            },
            "size": limit,
        }

    async def retrieve(self, sub_q: SubQuestion) -> list[Evidence]:
        self.last_error = ""
        if not sub_q.text or not sub_q.text.strip():
            return []

        # 查询文本选源：默认用干净问句；retrieval_query 是"问题+jieba 关键词长串"，
        # 整串进检索只会稀释信号（留成配置项便于回滚/对照）。
        source = cfg(settings, "rag", "keyword_query_source")
        query_text = (
            (getattr(sub_q, "retrieval_query", None) or sub_q.text)
            if source == "retrieval_query"
            else sub_q.text
        ) or ""
        query_text = query_text.strip()
        query_text = normalize_step_numeral(query_text)
        logger.debug("keyword channel query", query=query_text[:50])

        es = get_es()
        top_k = settings.rag.keyword_top_k
        max_k = cfg(settings, "rag", "max_channel_top_k") or 50
        limit = 10 if top_k <= 0 else min(top_k, max_k)

        query_body = self._build_es_query(query_text, sub_q, limit)

        try:
            res = await es.search(index=CHUNK_INDEX, body=query_body)
            hits = res.get("hits", {}).get("hits", [])

            if not hits:
                if not cfg(settings, "rag", "keyword_pg_fallback_enabled"):
                    logger.info("keyword_zero_hit_fallback_disabled", query=query_text[:50])
                    return []
                return await self._fallback_pgvector(query_text, sub_q, limit)

            evidences: list[Evidence] = []
            for hit in hits:
                score = hit["_score"] or 0.0
                source = hit.get("_source", {})
                section_path = source.get("sectionPath") or ""
                document_name = source.get("documentName") or ""
                evidences.append(
                    Evidence(
                        chunk_id=source.get("chunkId", ""),
                        content=source.get("chunkText", ""),
                        title=section_path or document_name or "未知文档片段",
                        source_type="document",
                        score=score,
                        original_score=score,
                        channel="keyword",
                        doc_id=str(source.get("documentId", "")),
                        document_name=document_name,
                        section_path=section_path,
                        section_title=leaf_section_title(section_path),
                    )
                )

            return evidences

        except Exception as e:
            self.last_error = f"elasticsearch query failed: {e}"
            logger.error(
                "elasticsearch query failed, falling back to pgvector", error=str(e), exc_info=True
            )
            return await self._fallback_pgvector(query_text, sub_q, limit)

    @staticmethod
    def _build_fallback_sql(terms: list[str], sub_q: SubQuestion, limit: int) -> tuple[str, list]:
        sql = "SELECT id as chunk_id, document_id, section_path, chunk_text, metadata_json->>'documentName' AS document_name, ("
        score_parts = []
        # args 混装 str / int / list，显式标注为 list[Any]
        args: list[Any] = []
        idx = 1
        for i, term in enumerate(terms):
            weight = max(1.0, 6.0 - i)
            score_parts.append(
                f"((CASE WHEN chunk_text LIKE ${idx} THEN 1.0 ELSE 0.0 END) + "
                f"(CASE WHEN section_path LIKE ${idx} THEN 1.5 ELSE 0.0 END)) * {weight}"
            )
            args.append(f"%{term}%")
            idx += 1

        sql += (
            " + ".join(score_parts)
            + ") AS similarity FROM pipeline_rag_document_embedding WHERE 1=1"
        )

        # 与 ES 主路径一致：租户 fail-closed 到 default。
        sql += f" AND tenant_id = ${idx}"
        args.append((sub_q.tenant_id or "").strip() or "default")
        idx += 1
        if sub_q.scope_code:
            sql += f" AND metadata_json->>'scope_code' = ${idx}"
            args.append(sub_q.scope_code)
            idx += 1
        if sub_q.doc_ids:
            doc_id_ints = [d for d in (safe_int(x) for x in sub_q.doc_ids) if d != 0]
            if doc_id_ints:
                sql += f" AND document_id = ANY(${idx}::bigint[])"
                args.append(doc_id_ints)
                idx += 1
        if sub_q.structure_node_id is not None:
            sql += f" AND structure_node_id = ${idx}"
            args.append(sub_q.structure_node_id)
            idx += 1
        if sub_q.section_path:
            sql += f" AND section_path LIKE ${idx}"
            args.append(sub_q.section_path + "%")
            idx += 1
        if sub_q.canonical_path:
            sql += f" AND canonical_path LIKE ${idx}"
            args.append(sub_q.canonical_path + "%")
            idx += 1
        if sub_q.item_index is not None:
            sql += f" AND item_index = ${idx}"
            args.append(sub_q.item_index)
            idx += 1
        if sub_q.business_category_hints:
            placeholders = ", ".join(
                f"${idx + i}" for i in range(len(sub_q.business_category_hints))
            )
            sql += f" AND metadata_json->>'businessCategory' = ANY(ARRAY[{placeholders}])"
            args.extend(sub_q.business_category_hints)
            idx += len(sub_q.business_category_hints)

        # 与 ES 主路径对齐的文档级过滤（修复前缺失 → 同一份数据两条通道可见集合不一致：
        # 已被 ES 过滤掉的作废文档会从这个回落路径漏出来）。
        # 注意 PG 侧字段名是 `doc_type`，ES 侧是 `docType`，不能照抄。
        if getattr(sub_q, "status_filter", None):
            sql += f" AND metadata_json->>'status' = ${idx}"
            args.append(sub_q.status_filter)
            idx += 1
        elif getattr(sub_q, "include_deprecated", None) is not True:
            sql += " AND (metadata_json->>'status' = 'active' OR metadata_json->>'status' IS NULL)"
        if getattr(sub_q, "doc_type", None):
            sql += f" AND metadata_json->>'doc_type' = ${idx}"
            args.append(sub_q.doc_type)
            idx += 1
        if sub_q.document_name_hints:
            placeholders = ", ".join(f"${idx + i}" for i in range(len(sub_q.document_name_hints)))
            sql += f" AND metadata_json->>'documentName' ILIKE ANY(ARRAY[{placeholders}])"
            args.extend(f"%{hint}%" for hint in sub_q.document_name_hints)
            idx += len(sub_q.document_name_hints)
        if sub_q.document_tag_hints:
            placeholders = ", ".join(f"${idx + i}" for i in range(len(sub_q.document_tag_hints)))
            sql += f" AND metadata_json->'documentTags' ?| ARRAY[{placeholders}]"
            args.extend(sub_q.document_tag_hints)
            idx += len(sub_q.document_tag_hints)

        sql += f" AND (chunk_text LIKE ${1} "
        for i in range(2, len(terms) + 1):
            sql += f" OR chunk_text LIKE ${i} OR section_path LIKE ${i}"
        sql += ") "

        sql += f" ORDER BY similarity DESC LIMIT ${idx}"
        args.append(limit)

        return sql, args

    @staticmethod
    def _record_fallback(state: str, reason: str = "") -> None:
        """回落状态进指标。修复前回落只写 last_error，运维看不到"正在全表扫"。"""
        from app.observability.metrics import DEGRADATION_TOTAL, RETRIEVAL_CHANNEL_TOTAL

        RETRIEVAL_CHANNEL_TOTAL.labels(channel="keyword", state=state).inc()
        if reason:
            DEGRADATION_TOTAL.labels(reason=reason).inc()

    async def _fallback_pgvector(
        self, query_text: str, sub_q: SubQuestion, limit: int
    ) -> list[Evidence]:
        """PGVector SQL 回退方案 — Elasticsearch 不可用/零命中时的关键词模糊匹配。

        约束（缺任何一条都会在 ES 抖动时把检索整条链路一起拖垮）：
        1. 语句级超时：前导通配符 LIKE 无法走索引，没有超时就会占满连接池；
        2. 独立熔断器：连续失败后直接跳过，不再为降级路径打库；
        3. 指标：breaker_open / timeout / error / ok 都可见。
        """
        from app.infra.pg import fetch as _pg_fetch
        from app.rag.keyword_extractor import extract_keyword_terms

        keyword_str = extract_keyword_terms(query_text)
        if not keyword_str:
            return []

        terms = keyword_str.split()
        if not terms:
            return []

        if not await _pg_fallback_breaker.is_available():
            self.last_error = "keyword pg fallback skipped: circuit breaker open"
            self._record_fallback("fallback_skipped", reason="keyword_fallback_breaker_open")
            logger.warning("keyword pg fallback skipped: breaker open", query=query_text[:50])
            return []

        timeout_ms = int(cfg(settings, "rag", "keyword_pg_fallback_timeout_ms") or 0)
        timeout_s = timeout_ms / 1000.0 if timeout_ms > 0 else None

        sql, args = self._build_fallback_sql(terms, sub_q, limit)

        evidences: list[Evidence] = []
        try:
            # 只有显式配置了超时才传参：保持与既有 monkeypatch/替身 fetch(sql, *args) 的兼容
            if timeout_s is None:
                rows = await _pg_fetch(sql, *args)
            else:
                rows = await _pg_fetch(sql, *args, timeout=timeout_s)
        except TimeoutError as e:
            await _pg_fallback_breaker.record_failure()
            self.last_error = (
                f"pgvector keyword fallback timeout after {timeout_s}s: {e or 'statement timeout'}"
            )
            self._record_fallback("fallback_timeout", reason="keyword_fallback_timeout")
            logger.warning(
                "pgvector keyword fallback timeout",
                timeout_seconds=timeout_s,
                query=query_text[:50],
            )
            return evidences
        except Exception as e:
            await _pg_fallback_breaker.record_failure()
            self.last_error = f"pgvector keyword fallback failed: {e}"
            self._record_fallback("fallback_error", reason="keyword_fallback_error")
            logger.error("pgvector keyword fallback failed", error=str(e))
            return evidences

        await _pg_fallback_breaker.record_success()
        self._record_fallback("fallback_ok" if rows else "fallback_empty")

        for row in rows:
            if float(row["similarity"]) > 0:
                section_path = row["section_path"] or ""
                document_name = row.get("document_name") or ""
                evidences.append(
                    Evidence(
                        chunk_id=str(row["chunk_id"]),
                        content=row["chunk_text"],
                        title=section_path or document_name or "未知文档片段",
                        source_type="document",
                        score=float(row["similarity"]),
                        original_score=float(row["similarity"]),
                        channel="keyword",
                        doc_id=str(row["document_id"]),
                        document_name=document_name,
                        section_path=section_path,
                        section_title=leaf_section_title(section_path),
                    )
                )

        return evidences
