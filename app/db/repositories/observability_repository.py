"""可观测数据（链路、评测、反馈）读写的仓储。"""

from __future__ import annotations

from typing import Any

from sqlalchemy import delete as sql_delete
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.rag_observability import (
    ChatExchangeFeedback,
    ConversationChannelExecution,
    ConversationRAGEvaluation,
    ConversationRetrievalRecord,
    ConversationTraceStage,
    RagEvaluationDataset,
)


class ObservabilityRepository:
    @staticmethod
    async def get_channel_executions(
        db: AsyncSession, conversation_id: str, exchange_id: int
    ) -> list:
        stmt = select(ConversationChannelExecution).where(
            ConversationChannelExecution.conversation_id == conversation_id,
            ConversationChannelExecution.exchange_id == exchange_id,
        )
        return list((await db.execute(stmt)).scalars().all())

    @staticmethod
    async def get_retrieval_results(
        db: AsyncSession, conversation_id: str, exchange_id: int
    ) -> list:
        # 注意：该表没有名为 rank 的列，展示用排名由 final_rank → rrf_rank → channel_rank
        # 逐级回退得出（与 app/api/manage_observability.py 的 VO 组装逻辑保持一致）。
        # 早前直接 order_by(ConversationRetrievalRecord.rank) 会抛 AttributeError。
        display_rank = func.coalesce(
            ConversationRetrievalRecord.final_rank,
            ConversationRetrievalRecord.rrf_rank,
            ConversationRetrievalRecord.channel_rank,
            999,
        )
        stmt = (
            select(ConversationRetrievalRecord)
            .where(
                ConversationRetrievalRecord.conversation_id == conversation_id,
                ConversationRetrievalRecord.exchange_id == exchange_id,
            )
            .order_by(display_rank)
        )
        return list((await db.execute(stmt)).scalars().all())

    @staticmethod
    async def get_evaluation_page(
        db: AsyncSession, page_no: int, page_size: int
    ) -> tuple[list, int]:
        total = await db.scalar(select(func.count()).select_from(RagEvaluationDataset))
        stmt = (
            select(RagEvaluationDataset)
            .order_by(RagEvaluationDataset.id.desc())
            .offset((page_no - 1) * page_size)
            .limit(page_size)
        )
        return list((await db.execute(stmt)).scalars().all()), total or 0

    @staticmethod
    async def run_evaluation(db: AsyncSession, dataset_ids: list[int] | None = None) -> list:
        stmt = select(RagEvaluationDataset)
        if dataset_ids:
            stmt = stmt.where(RagEvaluationDataset.id.in_(dataset_ids))
        else:
            stmt = stmt.where(RagEvaluationDataset.status == 1)

        records = list((await db.execute(stmt)).scalars().all())
        for r in records:
            r.status = 3
        await db.commit()
        return records

    @staticmethod
    async def delete_evaluation(db: AsyncSession, dataset_id: int) -> None:
        stmt = sql_delete(RagEvaluationDataset).where(RagEvaluationDataset.id == dataset_id)
        await db.execute(stmt)
        await db.commit()

    # ── 对话可观测性查询（原 app/api/chat_session_gap.py 内联 SQL） ─────────────

    @staticmethod
    async def get_trace_stages(
        db: AsyncSession, conversation_id: str, exchange_id: int
    ) -> list[ConversationTraceStage]:
        stmt = (
            select(ConversationTraceStage)
            .where(
                ConversationTraceStage.conversation_id == conversation_id,
                ConversationTraceStage.exchange_id == exchange_id,
            )
            .order_by(ConversationTraceStage.id)
        )
        return list((await db.execute(stmt)).scalars().all())

    @staticmethod
    async def get_rag_evaluation(
        db: AsyncSession, conversation_id: str, exchange_id: int
    ) -> ConversationRAGEvaluation | None:
        stmt = select(ConversationRAGEvaluation).where(
            ConversationRAGEvaluation.conversation_id == conversation_id,
            ConversationRAGEvaluation.exchange_id == exchange_id,
        )
        return (await db.execute(stmt)).scalar_one_or_none()

    @staticmethod
    async def get_rag_evaluation_summary(
        db: AsyncSession, *, owned_conversation_ids: Any | None = None
    ) -> tuple[int, Any, Any, Any]:
        """聚合已完成的评估分数。

        owned_conversation_ids 为 None 表示不做租户过滤（多租户关闭时）；
        否则传入一个子查询/可迭代的 conversation_id 集合。
        """
        stmt = select(
            func.count(ConversationRAGEvaluation.id),
            func.avg(ConversationRAGEvaluation.faithfulness_score),
            func.avg(ConversationRAGEvaluation.answer_relevancy_score),
            func.avg(ConversationRAGEvaluation.context_precision_score),
        ).where(ConversationRAGEvaluation.eval_status == "completed")
        if owned_conversation_ids is not None:
            stmt = stmt.where(ConversationRAGEvaluation.conversation_id.in_(owned_conversation_ids))
        row = (await db.execute(stmt)).one()
        return row[0] or 0, row[1], row[2], row[3]

    @staticmethod
    async def create_exchange_feedback(
        db: AsyncSession,
        *,
        conversation_id: str,
        exchange_id: int,
        tenant_id: str,
        rating: int,
        comment: str | None,
    ) -> None:
        db.add(
            ChatExchangeFeedback(
                conversation_id=conversation_id,
                exchange_id=exchange_id,
                tenant_id=tenant_id,
                rating=rating,
                comment=comment,
            )
        )
        await db.commit()

    @staticmethod
    async def create_evaluation_dataset(
        db: AsyncSession,
        *,
        tenant_id: str,
        question: str,
        ground_truth: str,
        contexts: str | None,
        exchange_id: int,
        conversation_id: str,
        source_type: str = "user_feedback",
    ) -> None:
        db.add(
            RagEvaluationDataset(
                tenant_id=tenant_id,
                question=question,
                ground_truth=ground_truth,
                contexts=contexts,
                exchange_id=exchange_id,
                conversation_id=conversation_id,
                source_type=source_type,
            )
        )
        await db.commit()
