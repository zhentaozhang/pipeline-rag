"""对话 API — /api/chat/* (GAP 兼容、RAG 评估)"""

from typing import Any

import structlog
from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_identity
from app.api.schemas.chat_exchange import RAGEvaluationRequest, RetrievalObserveRequest
from app.api.schemas.chat_session import SessionIdRequest
from app.api.schemas.response import ApiEnvelope, ApiResponse
from app.chat.access import assert_session_access
from app.common.tenant import Identity, tenant_isolation_enabled
from app.db.repositories import ConversationRepository, DocumentRepository, ObservabilityRepository
from app.db.session import get_db

logger = structlog.get_logger(__name__)

router = APIRouter()


@router.post(
    "/document/options",
    summary="可选文档列表",
    response_model=ApiEnvelope[Any],
)
async def get_document_options(
    db: AsyncSession = Depends(get_db),
    identity: Identity = Depends(get_identity),
) -> dict[str, Any]:

    docs = await DocumentRepository.list_indexed(
        db, tenant_id=identity.tenant_id if tenant_isolation_enabled() else None
    )
    data = [
        {
            "docId": str(d.doc_id),
            "title": d.document_name or "",
            "knowledgeScopeName": d.knowledge_scope_name or "",
            "businessCategory": d.business_category or "",
            "documentTags": (d.document_tags or "").split(",") if d.document_tags else [],
        }
        for d in docs
    ]
    return ApiResponse.ok(data=data)


@router.post(
    "/session/summary/rebuild",
    summary="重新生成会话摘要",
    response_model=ApiEnvelope[Any],
)
async def rebuild_summary(
    request: SessionIdRequest,
    db: AsyncSession = Depends(get_db),
    identity: Identity = Depends(get_identity),
) -> dict[str, Any]:
    from app.chat.memory_service import PersistentConversationMemoryService

    await assert_session_access(db, request.conversation_id, identity)
    memory_service = PersistentConversationMemoryService(db)
    await memory_service.rebuild_summary(request.conversation_id)
    summary_text = await memory_service.get_summary(request.conversation_id)

    return ApiResponse.ok(
        data={
            "conversationId": request.conversation_id,
            "summary": summary_text,
        }
    )


@router.post(
    "/exchange/retrieval/results",
    summary="检索结果详情",
    response_model=ApiEnvelope[Any],
)
async def get_retrieval_results(
    request: RetrievalObserveRequest,
    db: AsyncSession = Depends(get_db),
    identity: Identity = Depends(get_identity),
) -> dict[str, Any]:

    await assert_session_access(db, request.conversation_id, identity)
    items = await ObservabilityRepository.get_retrieval_results(
        db, request.conversation_id, int(request.exchange_id)
    )

    data = []
    for r in items:
        phase = "RETRIEVAL"
        if r.gate_passed:
            phase = "FUSION"
            if (
                (r.rerank_score and float(r.rerank_score) > 0)
                or r.is_selected
                or (r.selection_reason and "finalTopK" in r.selection_reason)
            ):
                phase = "RERANK"

        data.append(
            {
                "sub_question": r.sub_question,
                "phase": phase,
                "chunk_id": str(r.chunk_id) if r.chunk_id else None,
                "score": float(r.rerank_score or r.rrf_score or r.original_score or 0.0),
                "rank": r.final_rank or r.rrf_rank or r.channel_rank or 999,
                "gate_passed": bool(r.gate_passed),
                "is_selected": bool(r.is_selected),
            }
        )
    return ApiResponse.ok(data=data)


@router.post(
    "/exchange/channel/executions",
    summary="检索通道执行详情",
    response_model=ApiEnvelope[Any],
)
async def get_channel_executions(
    request: RetrievalObserveRequest,
    db: AsyncSession = Depends(get_db),
    identity: Identity = Depends(get_identity),
) -> dict[str, Any]:

    await assert_session_access(db, request.conversation_id, identity)
    items = await ObservabilityRepository.get_channel_executions(
        db, request.conversation_id, int(request.exchange_id)
    )

    data = [
        {
            "sub_question": c.sub_question,
            "channel": str(c.channel_type).upper(),
            "recalled_count": c.recalled_count,
            "accepted_count": c.accepted_count,
        }
        for c in items
    ]
    return ApiResponse.ok(data=data)


@router.post(
    "/exchange/evaluation",
    summary="RAG 质量评估结果",
    response_model=ApiEnvelope[Any],
)
async def get_rag_evaluation(
    request: RAGEvaluationRequest,
    db: AsyncSession = Depends(get_db),
    identity: Identity = Depends(get_identity),
) -> dict[str, Any]:

    await assert_session_access(db, request.conversation_id, identity)
    record = await ObservabilityRepository.get_rag_evaluation(
        db, request.conversation_id, int(request.exchange_id)
    )

    if record is None:
        return ApiResponse.ok(
            data={
                "exchangeId": int(request.exchange_id),
                "evalStatus": "pending",
                "evalMessage": None,
            }
        )

    data = {
        "exchangeId": record.exchange_id,
        "faithfulnessScore": float(record.faithfulness_score)
        if record.faithfulness_score
        else None,
        "answerRelevancyScore": float(record.answer_relevancy_score)
        if record.answer_relevancy_score
        else None,
        "contextPrecisionScore": float(record.context_precision_score)
        if record.context_precision_score
        else None,
        "evalStatus": record.eval_status,
        "evalMessage": record.eval_message,
        "evaluatedAt": record.evaluated_at.isoformat() if record.evaluated_at else None,
    }
    return ApiResponse.ok(data=data)


@router.post(
    "/evaluation/summary",
    summary="RAG 评估全局汇总",
    response_model=ApiEnvelope[Any],
)
async def get_rag_evaluation_summary(
    db: AsyncSession = Depends(get_db),
    identity: Identity = Depends(get_identity),
) -> dict[str, Any]:

    owned_ids = (
        ConversationRepository.get_owned_conversation_ids(db, identity.tenant_id, identity.user_id)
        if tenant_isolation_enabled()
        else None
    )
    (
        total,
        avg_faithfulness,
        avg_relevancy,
        avg_precision,
    ) = await ObservabilityRepository.get_rag_evaluation_summary(
        db, owned_conversation_ids=owned_ids
    )

    data = {
        "totalCount": total,
        "avgFaithfulness": float(avg_faithfulness) if avg_faithfulness else None,
        "avgAnswerRelevancy": float(avg_relevancy) if avg_relevancy else None,
        "avgContextPrecision": float(avg_precision) if avg_precision else None,
    }
    return ApiResponse.ok(data=data)
