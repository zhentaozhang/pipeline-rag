"""
向量化服务
将文档 Chunk 转为 Embedding 向量，写入 PGVector
"""

import asyncio
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.document.chunker import Chunk
from app.infra.embedding import EmbeddingProvider, get_embedding_provider

logger = structlog.get_logger(__name__)
settings = get_settings()


class VectorizerService:
    """
    批量向量化 Chunk，写入 PGVector。
    使用可配置的 EmbeddingProvider。
    """

    def __init__(self, provider: EmbeddingProvider | None = None) -> None:
        self._provider = provider or get_embedding_provider()
        self._batch_size = settings.rag.vectorize_batch_size

    async def vectorize(
        self,
        chunks: list[Chunk],
        task_id: str = "0",
        document_name: str = "",
        scope_code: str = "",
        business_category: str = "",
        document_tags: str = "",
    ) -> int:
        """
        批量向量化并写入 PGVector。
        - 所有的 Chunk（Parent + Child）全部存入 document_chunk（用于被 RAG 时通过 parent_chunk_id 反查大段文本）
        - Child 与 Parent 都提取 Embedding 存入 pipeline_rag_document_embedding，用 chunk_role 区分；
          Parent 向量是"小节级语义入口"，让概念型查询不必只靠碎块命中后再提升

        Returns:
            成功写入的 embedding 数量
        """
        logger.info(
            "vectorizing chunks", count=len(chunks), task_id=task_id, document_name=document_name
        )

        child_chunks = [
            c for c in chunks if c.chunk_type == "child" and c.content and c.content.strip()
        ]
        parent_chunks = [
            c for c in chunks if c.chunk_type == "parent" and c.content and c.content.strip()
        ]
        logger.info(
            "filtered chunks for embedding",
            total=len(chunks),
            child_count=len(child_chunks),
            parent_count=len(parent_chunks),
        )

        max_tokens = getattr(settings.rag, "max_embedding_tokens", 8191) or 8191
        from app.document.chunker.utils import truncate_text_to_tokens

        # P0-1 真 Contextual Retrieval（默认关）：为每个子块生成文档内上下文；失败自动回退。
        contextual_map: dict[str, str] = {}
        if settings.rag.contextual_chunking_enabled and getattr(
            settings.rag, "contextual_llm_enabled", False
        ):
            contextual_map = await self._generate_contextual_map(
                child_chunks, chunks, document_name
            )

        def _embed_text(chunk: Chunk) -> str:
            text = (
                self._build_contextual_text(
                    chunk, document_name, contextual_map.get(chunk.chunk_id, "")
                )
                if settings.rag.contextual_chunking_enabled
                else chunk.content
            )
            return truncate_text_to_tokens(text, max_tokens)

        async def _embed_all(source: list[Chunk]) -> list[list[float]]:
            # 批次失败直接抛出，由 Celery 任务层标记失败并重试；绝不写入零向量
            # （零向量会污染向量库并被检索命中，cosine 相似度对零向量无定义）。
            vectors: list[list[float]] = []
            for i in range(0, len(source), self._batch_size):
                batch = source[i : i + self._batch_size]
                vectors.extend(await self._embed_batch([_embed_text(c) for c in batch]))
            return vectors

        child_embeddings = await _embed_all(child_chunks)
        parent_embeddings = await _embed_all(parent_chunks)

        await self._write_to_pgvector(
            chunks,
            child_chunks,
            child_embeddings,
            task_id,
            getattr(chunks[0], "tenant_id", "default") if chunks else "default",
            document_name,
            scope_code=scope_code,
            business_category=business_category,
            document_tags=document_tags,
            parent_chunks=parent_chunks,
            parent_embeddings=parent_embeddings,
        )

        return len(child_chunks)

    @staticmethod
    def _compose_document_text(chunks: list[Chunk]) -> str:
        """用父块（无父块则全部块）拼出文档正文，作为生成 chunk 上下文的参考；带上限截断。"""
        parents = [c for c in chunks if c.chunk_type == "parent" and c.content]
        source = parents or [c for c in chunks if c.content]
        text = "\n\n".join(str(c.content) for c in source)
        max_chars = int(getattr(settings.rag, "contextual_llm_max_doc_chars", 24000) or 24000)
        return text[:max_chars]

    async def _generate_contextual_map(
        self,
        child_chunks: list[Chunk],
        all_chunks: list[Chunk],
        document_name: str,
    ) -> dict[str, str]:
        """P0-1: 为每个子块生成 50~100 token 的文档内上下文（Anthropic Contextual Retrieval）。

        任何异常（无 client / 超时 / 限流）都返回 {}，调用方自动回退到"文档名+章节路径"版本。
        """
        if not child_chunks:
            return {}
        try:
            from app.common.llm_client import get_chat_client

            client = get_chat_client()
        except Exception as e:
            logger.warning("contextual retrieval: chat client unavailable, fallback", error=str(e))
            return {}

        doc_text = self._compose_document_text(all_chunks)
        model = getattr(settings.rag, "contextual_llm_model", "") or settings.llm.model
        max_tokens = int(getattr(settings.rag, "contextual_max_tokens", 120) or 120)
        concurrency = max(1, int(getattr(settings.rag, "contextual_llm_concurrency", 4) or 4))
        sem = asyncio.Semaphore(concurrency)
        results: dict[str, str] = {}

        async def _one(chunk: Chunk) -> None:
            async with sem:
                prompt = (
                    f"<document>\n{doc_text}\n</document>\n\n"
                    f"这是文档《{document_name}》中的一个片段：\n<chunk>\n{chunk.content}\n</chunk>\n\n"
                    "请用 1~2 句中文简洁说明该片段在整篇文档中的主题与定位"
                    "（属于哪一制度/条款、讨论什么），用于改进检索。"
                    "只输出这段上下文说明，不要复述原文。"
                )
                try:
                    resp = await client.chat.completions.create(
                        model=model,
                        messages=[{"role": "user", "content": prompt}],
                        temperature=0.0,
                        max_tokens=max_tokens,
                    )
                    text = (resp.choices[0].message.content or "").strip()
                    if text:
                        results[chunk.chunk_id] = text
                        # 回写到 Chunk 对象，供下游 index 阶段做 Contextual BM25
                        chunk.contextual_context = text
                except Exception as e:  # 单块失败不阻断
                    logger.warning("contextual generation failed", error=str(e)[:120])

        await asyncio.gather(*[_one(c) for c in child_chunks], return_exceptions=True)
        logger.info("contextual map generated", total=len(child_chunks), generated=len(results))
        return results

    @staticmethod
    def _build_contextual_text(chunk: Chunk, document_name: str, llm_context: str = "") -> str:
        """P0-1/P0-2: 构造 embedding 输入文本。

        - 有 LLM 生成的 chunk 上下文（P0-1）时，优先置于最前（Anthropic Contextual Embeddings）；
        - 否则回退到"文档名 + 章节路径"（P0-2）。
        仅影响 embedding 输入，不改存储内容（document_chunk 仍存纯文本供 ParentBlock 反查）。
        已索引数据需重新向量化后生效（reindex）。
        """
        parts: list[str] = []
        if llm_context:
            parts.append(llm_context)
        if document_name:
            parts.append(f"文档：《{document_name}》")
        section = chunk.section_path or chunk.section_title or ""
        if section:
            parts.append(f"章节：{section}")
        parts.append(chunk.content)
        full_text = "\n".join(parts)

        # 防御性硬截断，防止拼接后超过 embedding 模型上下文上限抛 HTTP 400
        max_tokens = getattr(settings.rag, "max_embedding_tokens", 8191) or 8191
        from app.document.chunker.utils import truncate_text_to_tokens

        return truncate_text_to_tokens(full_text, max_tokens)

    async def _embed_batch(self, texts: list[str]) -> list[list[float]]:
        """批量调用嵌入提供者（支持 provider 切换）"""
        return await self._provider.embed_batch(texts)

    @staticmethod
    def _build_embed_row(
        chunk: Chunk,
        emb: list[float],
        *,
        role: str,
        parent_block_id: int,
        tenant_id: str,
        document_id: int,
        task_id_bigint: int,
        document_name: str,
        scope_code: str,
        business_category: str,
        document_tags: str,
        embedding_model_name: str,
    ) -> tuple:
        """构造一条 embedding 插入行。child 与 parent 只差 role 与 parent_block_id。"""
        import json

        from app.common.utils import safe_int, stable_id_to_int

        metadata_json = json.dumps(
            {
                "documentId": document_id,
                "documentName": document_name,
                "taskId": task_id_bigint,
                "planId": getattr(chunk, "plan_id", None),
                "parentBlockId": parent_block_id,
                "chunkNo": chunk.chunk_index,
                "chunkRole": role,
                "sourceType": getattr(chunk, "source_type", 0),
                "sectionPath": chunk.section_path,
                "structureNodeId": chunk.structure_node_id,
                "structureNodeType": chunk.structure_node_type,
                "canonicalPath": chunk.canonical_path,
                "itemIndex": chunk.item_index if chunk.item_index else 0,
                "charCount": len(chunk.content),
                "tokenCount": chunk.token_count or 0,
                "embeddingModel": embedding_model_name,
                "scope_code": getattr(chunk, "scope_code", None) or scope_code,
                "businessCategory": getattr(chunk, "business_category", None) or business_category,
                "documentTags": getattr(chunk, "document_tags", None) or document_tags,
                "status": getattr(chunk, "status", None)
                or (
                    "deprecated"
                    if "已作废" in document_name or "废止" in document_name
                    else "active"
                ),
                "doc_type": getattr(chunk, "doc_type", None)
                or (
                    "notice"
                    if "通知" in document_name
                    else (
                        "process"
                        if any(k in document_name for k in ("流程", "指引", "规程"))
                        else "policy"
                    )
                ),
            },
            ensure_ascii=False,
        )

        item_index = getattr(chunk, "item_index", 0) or 0
        plan_id_val = getattr(chunk, "plan_id", 0) or 0
        return (
            stable_id_to_int(chunk.chunk_id),
            tenant_id,
            document_id,
            task_id_bigint,
            plan_id_val,
            parent_block_id,
            chunk.chunk_index,
            0,
            chunk.section_path or "",
            safe_int(chunk.structure_node_id),
            chunk.structure_node_type if chunk.structure_node_type else 0,
            chunk.canonical_path or "",
            item_index,
            chunk.content,
            len(chunk.content),
            chunk.token_count or 0,
            embedding_model_name,
            metadata_json,
            json.dumps(emb),
            1,
            role,
        )

    async def _write_to_pgvector(
        self,
        all_chunks: list[Chunk],
        child_chunks: list[Chunk],
        embeddings: list[list[float]],
        task_id: str = "0",
        tenant_id: str = "default",
        document_name: str = "",
        scope_code: str = "",
        business_category: str = "",
        document_tags: str = "",
        parent_chunks: list[Chunk] | None = None,
        parent_embeddings: list[list[float]] | None = None,
    ) -> None:
        """写入 PGVector 表，使用 UPSERT 语义（ON CONFLICT DO UPDATE）。"""
        from app.infra.pg import transaction as _pg_transaction

        chunk_sql = """
        INSERT INTO document_chunk (
            chunk_id, tenant_id, doc_id, parent_chunk_id, chunk_index, content,
            chunk_type, token_count, section_title
        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
        ON CONFLICT (chunk_id) DO UPDATE SET
            content = EXCLUDED.content,
            token_count = EXCLUDED.token_count
        """

        embed_sql = """
        INSERT INTO pipeline_rag_document_embedding (
            id, tenant_id, document_id, task_id, plan_id, parent_block_id, chunk_no,
            source_type, section_path, structure_node_id, structure_node_type,
            canonical_path, item_index, chunk_text, char_count, token_count,
            embedding_model, metadata_json, embedding, create_time, edit_time, status,
            chunk_role
        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18::jsonb, $19::vector, NOW(), NOW(), $20, $21)
        ON CONFLICT (document_id, chunk_role, chunk_no) DO UPDATE SET
            id = EXCLUDED.id,
            task_id = EXCLUDED.task_id,
            plan_id = EXCLUDED.plan_id,
            parent_block_id = EXCLUDED.parent_block_id,
            source_type = EXCLUDED.source_type,
            section_path = EXCLUDED.section_path,
            structure_node_id = EXCLUDED.structure_node_id,
            structure_node_type = EXCLUDED.structure_node_type,
            canonical_path = EXCLUDED.canonical_path,
            item_index = EXCLUDED.item_index,
            chunk_text = EXCLUDED.chunk_text,
            char_count = EXCLUDED.char_count,
            token_count = EXCLUDED.token_count,
            embedding_model = EXCLUDED.embedding_model,
            metadata_json = EXCLUDED.metadata_json,
            embedding = EXCLUDED.embedding,
            edit_time = NOW(),
            status = EXCLUDED.status
        """

        embedding_model_name = settings.llm.embedding_model

        from app.common.utils import stable_id_to_int

        task_id_bigint = stable_id_to_int(task_id) if task_id != "0" else 0

        async with _pg_transaction() as conn:
            # 0. 清理该文档的旧 chunk 和旧向量（避免 pipeline 重跑或更新分块后残留幽灵向量）
            doc_id_to_clean = all_chunks[0].doc_id if all_chunks else None
            doc_internal_id_to_clean = None
            for c in all_chunks:
                if getattr(c, "document_id", None):
                    doc_internal_id_to_clean = c.document_id
                    break
            if not doc_internal_id_to_clean:
                for c in child_chunks:
                    if getattr(c, "document_id", None):
                        doc_internal_id_to_clean = c.document_id
                        break

            if doc_internal_id_to_clean:
                await conn.execute(
                    "DELETE FROM pipeline_rag_document_embedding WHERE document_id = $1",
                    doc_internal_id_to_clean,
                )
            if doc_id_to_clean:
                await conn.execute("DELETE FROM document_chunk WHERE doc_id = $1", doc_id_to_clean)

            # 1. 保存所有块（含 Parent）的元数据文本 (批量)
            chunk_values = [
                (
                    chunk.chunk_id,
                    tenant_id,
                    chunk.doc_id,
                    chunk.parent_chunk_id,
                    chunk.chunk_index,
                    chunk.content,
                    chunk.chunk_type,
                    chunk.token_count,
                    chunk.section_title,
                )
                for chunk in all_chunks
            ]
            if chunk_values:
                await conn.executemany(chunk_sql, chunk_values)

            # 2. 保存 Child + Parent 向量
            common: dict[str, Any] = dict(
                tenant_id=tenant_id,
                task_id_bigint=task_id_bigint,
                document_name=document_name,
                scope_code=scope_code,
                business_category=business_category,
                document_tags=document_tags,
                embedding_model_name=embedding_model_name,
            )
            embed_values = [
                self._build_embed_row(
                    chunk,
                    emb,
                    role="child",
                    parent_block_id=stable_id_to_int(chunk.parent_chunk_id),
                    document_id=chunk.document_id or 0,
                    **common,
                )
                for chunk, emb in zip(child_chunks, embeddings, strict=False)
            ]
            embed_values.extend(
                self._build_embed_row(
                    chunk,
                    emb,
                    role="parent",
                    # 父块以自己为父节点：下游提升/去重按 parent_block_id 归组。
                    parent_block_id=stable_id_to_int(chunk.chunk_id),
                    document_id=chunk.document_id or 0,
                    **common,
                )
                for chunk, emb in zip(parent_chunks or [], parent_embeddings or [], strict=False)
            )

            if embed_values:
                await conn.executemany(embed_sql, embed_values)

    async def delete_doc(self, db: AsyncSession, doc_id: str) -> None:
        """从 PGVector 中删除指定文档的所有块。"""
        from sqlalchemy import select

        from app.db.models.document import Document

        doc = (
            await db.execute(select(Document).where(Document.doc_id == doc_id))
        ).scalar_one_or_none()
        if not doc:
            return

        from app.infra.pg import transaction as _pg_transaction

        async with _pg_transaction() as conn:
            await conn.execute(
                "DELETE FROM pipeline_rag_document_embedding WHERE document_id = $1", doc.id
            )
            await conn.execute("DELETE FROM document_chunk WHERE doc_id = $1", doc_id)
            logger.info("pgvector doc deleted", doc_id=doc_id, document_id=doc.id)
