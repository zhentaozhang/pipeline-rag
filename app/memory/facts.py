"""用户事实记忆存储：只追加、只作废，不覆盖（pgvector 账本）。

写入只有两种动作：追加一行新事实；把被新事实取代的旧行 invalid_at 置为现在。
检索只读 valid_at <= now() 且 invalid_at 为空或未到期的行 —— 旧结论不会随类别折叠重新出现。
默认关闭（RAG_USER_MEMORY_ENABLED）；模型与纯函数在 app/memory/models.py；
为什么不做 UPDATE、时态列怎么用，见 docs/engineering-notes.md「app/memory/facts.py」。
"""

from __future__ import annotations

import structlog

from app.config import get_settings
from app.infra.id_generator import next_id
from app.memory.models import (
    FactWriteResult,
    UserFact,
    _affected_rows,
    parse_extraction_response,
)

logger = structlog.get_logger(__name__)
settings = get_settings()

__all__ = [
    "FactMemoryStore",
    "FactWriteResult",
    "UserFact",
    "parse_extraction_response",
]


def _vector_literal(vector: list[float]) -> str:
    """pgvector 文本字面量：[0.1,0.2,...]。"""
    return f"[{','.join(str(v) for v in vector)}]"


class FactMemoryStore:
    """事实记忆账本（pgvector + embedding API）；只追加与作废，不 UPDATE 既有行。"""

    def __init__(self) -> None:
        from app.infra.embedding import get_embedding_provider

        self._embedder = get_embedding_provider()

    async def _embed(self, texts: list[str]) -> list[list[float]]:
        return await self._embedder.embed_batch(texts)

    async def retrieve(
        self,
        conversation_id: str,
        query_embedding: list[float],
        top_k: int,
        user_key: str | None = None,
        distance_threshold: float | None = None,
    ) -> list[str]:
        """检索当前仍然成立的相关事实（余弦距离升序，只读有效行）。

        user_key 提供时检索「用户级 + 会话级」并集（跨会话画像），否则仅会话级。
        """
        from app.infra.pg import fetch

        threshold = (
            distance_threshold
            if distance_threshold is not None
            else getattr(settings.fact_memory, "retrieval_distance_threshold", 0.70)
        )
        embedding_str = _vector_literal(query_embedding)
        limit = max(top_k * 10, 50)
        if user_key:
            rows = await fetch(
                """
                SELECT content, (embedding <=> $3::vector) AS dist
                FROM public.user_fact_memory
                WHERE (user_key = $1 OR conversation_id = $2)
                  AND valid_at <= NOW()
                  AND (invalid_at IS NULL OR invalid_at > NOW())
                  AND (embedding <=> $3::vector) <= $5
                ORDER BY embedding <=> $3::vector
                LIMIT $4
                """,
                user_key,
                conversation_id,
                embedding_str,
                limit,
                threshold,
            )
        else:
            rows = await fetch(
                """
                SELECT content, (embedding <=> $2::vector) AS dist
                FROM public.user_fact_memory
                WHERE conversation_id = $1
                  AND valid_at <= NOW()
                  AND (invalid_at IS NULL OR invalid_at > NOW())
                  AND (embedding <=> $2::vector) <= $4
                ORDER BY embedding <=> $2::vector
                LIMIT $3
                """,
                conversation_id,
                embedding_str,
                limit,
                threshold,
            )
        return [str(r["content"]) for r in rows[:top_k]]

    async def index_summary(self, conversation_id: str, user_key: str | None = None) -> str:
        """账本索引行：条数与类目，不含事实正文。

        作用是把「有多少可查」与「具体是什么」分开：索引无条件进 prompt，
        正文只在预算内按距离取。类目名对用户是安全的（不含私密内容）。
        """
        from app.infra.pg import fetch

        if user_key:
            rows = await fetch(
                """
                SELECT category, COUNT(*) AS n FROM public.user_fact_memory
                WHERE (user_key = $1 OR conversation_id = $2)
                  AND valid_at <= NOW()
                  AND (invalid_at IS NULL OR invalid_at > NOW())
                GROUP BY category
                """,
                user_key,
                conversation_id,
            )
        else:
            rows = await fetch(
                """
                SELECT category, COUNT(*) AS n FROM public.user_fact_memory
                WHERE conversation_id = $1
                  AND valid_at <= NOW()
                  AND (invalid_at IS NULL OR invalid_at > NOW())
                GROUP BY category
                """,
                conversation_id,
            )
        total = sum(int(r["n"]) for r in rows)
        if total <= 0:
            return ""
        parts = "、".join(f"{r['category']}×{int(r['n'])}" for r in rows)
        return f"长期记忆账上有 {total} 条（{parts}），本轮按需取用；需要更早的细节可以直接问用户。"

    async def delete_by_conversation(
        self, conversation_id: str, user_key: str | None = None
    ) -> int:
        """删除会话事实记忆。仅在显式传入有效 user_key 时才附带清除该用户跨会话记忆。"""
        if not conversation_id or not conversation_id.strip():
            return 0
        from app.infra.pg import execute

        cid = conversation_id.strip()
        uk = user_key.strip() if user_key and user_key.strip() else None
        if uk:
            result = await execute(
                "DELETE FROM public.user_fact_memory WHERE conversation_id = $1 OR user_key = $2",
                cid,
                uk,
            )
        else:
            result = await execute(
                "DELETE FROM public.user_fact_memory WHERE conversation_id = $1",
                cid,
            )
        return _affected_rows(result)

    async def delete_by_user(self, user_key: str) -> int:
        """按用户标识彻底清除该用户的所有事实记忆（用户注销/隐私擦除）。"""
        if not user_key or not user_key.strip():
            return 0
        from app.infra.pg import execute

        result = await execute(
            "DELETE FROM public.user_fact_memory WHERE user_key = $1",
            user_key.strip(),
        )
        return _affected_rows(result)

    async def enforce_capacity(self, conversation_id: str, max_facts: int) -> int:
        """容量上限：超出 max_facts 时先淘汰已作废的行、再按 edit_time 最旧淘汰，返回淘汰数"""
        if max_facts <= 0:
            return 0
        from app.infra.pg import execute

        try:
            result = await execute(
                """
                DELETE FROM public.user_fact_memory
                WHERE id IN (
                    SELECT id FROM public.user_fact_memory
                    WHERE conversation_id = $1
                    ORDER BY (invalid_at IS NULL) ASC, edit_time ASC
                    OFFSET $2
                )
                """,
                conversation_id,
                max_facts,
            )
            return _affected_rows(result)
        except Exception as e:  # 容量裁剪失败不影响本次写入
            logger.warning("fact memory capacity prune failed", error=str(e), exc_info=True)
            return 0

    async def prune_expired(self, retention_days: int) -> int:
        """全局保留期清理：edit_time 早于 retention_days 的事实删除（0 或负数表示不限）"""
        if retention_days <= 0:
            return 0
        from app.infra.pg import execute

        try:
            result = await execute(
                """
                DELETE FROM public.user_fact_memory
                WHERE edit_time < NOW() - ($1 * INTERVAL '1 day')
                """,
                retention_days,
            )
            return _affected_rows(result)
        except Exception as e:  # 保留期清理失败不影响主流程（下一轮 beat 会再来）
            logger.warning("fact memory retention prune failed", error=str(e), exc_info=True)
            return 0

    async def insert_many(
        self,
        conversation_id: str,
        facts: list[UserFact],
        source_exchange_id: int | None,
        user_key: str | None = None,
    ) -> FactWriteResult:
        """追加新事实，并把被它取代的旧行作废。

        逐条判定：已有同 category 的有效行距离 <= duplicate_distance 视为完全重复，跳过；
        否则同 category 且距离 <= supersede_distance 的有效行置 invalid_at=now()，再追加新行。
        """
        result = FactWriteResult()
        if not facts:
            return result
        cfg = get_settings().fact_memory
        duplicate_distance = 1.0 - cfg.update_threshold
        supersede_distance = 1.0 - cfg.retrieval_distance_threshold
        for fact in facts:
            try:
                emb = (await self._embed([fact.content]))[0]
            except Exception as e:  # 单条 embedding 失败只丢这一条
                logger.warning("fact memory embed failed", error=str(e), exc_info=True)
                continue
            embedding_str = _vector_literal(emb)
            try:
                duplicate = await self._count_near(
                    conversation_id, user_key, embedding_str, duplicate_distance
                )
                if duplicate > 0:
                    result.duplicates += 1
                    continue
                result.superseded += await self._invalidate_near(
                    conversation_id,
                    user_key,
                    fact.category,
                    embedding_str,
                    supersede_distance,
                )
                await self._insert_row(
                    conversation_id, fact, source_exchange_id, user_key, embedding=emb
                )
                result.inserted += 1
            except Exception as e:  # 单条写入失败不中断整批抽取
                logger.warning("fact memory insert failed", error=str(e), exc_info=True)
        self._record_write(result)
        if result.inserted > 0:
            await self.enforce_capacity(conversation_id, cfg.max_facts)
        return result

    @staticmethod
    def _record_write(result: FactWriteResult) -> None:
        """写入结果计数；指标不可用不影响记忆写入。"""
        try:
            from app.observability.metrics import FACT_MEMORY_WRITE_TOTAL

            FACT_MEMORY_WRITE_TOTAL.labels(outcome="inserted").inc(result.inserted)
            FACT_MEMORY_WRITE_TOTAL.labels(outcome="superseded").inc(result.superseded)
            FACT_MEMORY_WRITE_TOTAL.labels(outcome="duplicates").inc(result.duplicates)
        except Exception:  # 指标后端不可用时静默跳过
            pass

    async def _count_near(
        self,
        conversation_id: str,
        user_key: str | None,
        embedding_str: str,
        max_distance: float,
    ) -> int:
        """统计当前有效行里与待写入事实几乎重复的条数。"""
        from app.infra.pg import fetchval

        if user_key:
            count = await fetchval(
                """
                SELECT COUNT(*) FROM public.user_fact_memory
                WHERE (user_key = $1 OR conversation_id = $2)
                  AND valid_at <= NOW()
                  AND (invalid_at IS NULL OR invalid_at > NOW())
                  AND embedding <=> $3::vector < $4
                """,
                user_key,
                conversation_id,
                embedding_str,
                max_distance,
            )
        else:
            count = await fetchval(
                """
                SELECT COUNT(*) FROM public.user_fact_memory
                WHERE conversation_id = $1
                  AND valid_at <= NOW()
                  AND (invalid_at IS NULL OR invalid_at > NOW())
                  AND embedding <=> $2::vector < $3
                """,
                conversation_id,
                embedding_str,
                max_distance,
            )
        return int(str(count)) if count is not None else 0

    async def _invalidate_near(
        self,
        conversation_id: str,
        user_key: str | None,
        category: str,
        embedding_str: str,
        max_distance: float,
    ) -> int:
        """把同 category 里被新事实取代的有效行标记为作废，返回作废条数。"""
        from app.infra.pg import execute

        if user_key:
            result = await execute(
                """
                UPDATE public.user_fact_memory
                SET invalid_at = NOW()
                WHERE id IN (
                    SELECT id FROM public.user_fact_memory
                    WHERE (user_key = $1 OR conversation_id = $2)
                      AND category = $4
                      AND valid_at <= NOW()
                      AND (invalid_at IS NULL OR invalid_at > NOW())
                      AND embedding <=> $3::vector <= $5
                )
                """,
                user_key,
                conversation_id,
                embedding_str,
                category,
                max_distance,
            )
        else:
            result = await execute(
                """
                UPDATE public.user_fact_memory
                SET invalid_at = NOW()
                WHERE id IN (
                    SELECT id FROM public.user_fact_memory
                    WHERE conversation_id = $1
                      AND category = $3
                      AND valid_at <= NOW()
                      AND (invalid_at IS NULL OR invalid_at > NOW())
                      AND embedding <=> $2::vector <= $4
                )
                """,
                conversation_id,
                embedding_str,
                category,
                max_distance,
            )
        return _affected_rows(result)

    async def _insert_row(
        self,
        conversation_id: str,
        fact: UserFact,
        source_exchange_id: int | None,
        user_key: str | None,
        embedding: list[float] | None = None,
    ) -> None:
        from app.infra.pg import execute

        emb = embedding if embedding is not None else (await self._embed([fact.content]))[0]
        await execute(
            """
            INSERT INTO public.user_fact_memory
                (id, conversation_id, user_key, content, category, embedding,
                 source_exchange_id, valid_at, source)
            VALUES ($1, $2, $3, $4, $5, $6::vector, $7, NOW(), $8)
            """,
            next_id(),
            conversation_id,
            user_key,
            fact.content,
            fact.category,
            _vector_literal(emb),
            source_exchange_id,
            fact.source,
        )
