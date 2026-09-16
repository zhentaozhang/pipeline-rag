"""对话 API — /api/chat/exchange/* (对话轮次)"""

import json
from typing import Any

import structlog
from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_identity
from app.api.schemas.chat_exchange import (
    EvaluationFeedbackRequest,
    ExchangeIdRequest,
    ExchangeRatingRequest,
)
from app.api.schemas.response import ApiEnvelope
from app.chat.access import assert_session_access
from app.common.enums import ChatTurnStatus
from app.common.tenant import Identity
from app.common.utils import camel_case_keys
from app.db.repositories import ConversationRepository, ObservabilityRepository
from app.db.session import get_db

logger = structlog.get_logger(__name__)

router = APIRouter()


# 递归 snake_case -> camelCase 的实现在 app/common/utils.py，这里保留旧名以
# 兼容既有调用与测试（历史上两个文件各有一份逐字节相同的副本）。
_camel_case_keys = camel_case_keys


@router.post(
    "/exchange/detail",
    summary="获取对话轮次详情",
    response_model=ApiEnvelope[Any],
)
async def get_exchange_detail(
    request: "ExchangeIdRequest",
    db: AsyncSession = Depends(get_db),
    identity: Identity = Depends(get_identity),
) -> dict[str, Any]:
    from app.api.schemas.chat_schema import ExchangeVO
    from app.api.schemas.response import ApiResponse

    await assert_session_access(db, request.conversation_id, identity)

    try:
        exchange = await ConversationRepository.get_exchange(
            db, request.exchange_id, request.conversation_id
        )

        if not exchange:
            return ApiResponse.fail("轮次不存在: " + str(request.exchange_id))

        try:
            references = json.loads(exchange.references) if exchange.references else []
        except (json.JSONDecodeError, TypeError):
            references = []
        try:
            recommendations = (
                json.loads(exchange.recommendations) if exchange.recommendations else []
            )
        except (json.JSONDecodeError, TypeError):
            recommendations = []
        try:
            used_tools = json.loads(exchange.used_tools) if exchange.used_tools else []
        except (json.JSONDecodeError, TypeError):
            used_tools = []
        try:
            debug_trace = (
                json.loads(exchange.debug_trace_json) if exchange.debug_trace_json else None
            )
        except (json.JSONDecodeError, TypeError):
            debug_trace = None
        try:
            thinking_steps = json.loads(exchange.thinking_steps) if exchange.thinking_steps else []
        except (json.JSONDecodeError, TypeError):
            thinking_steps = []

        VALID_TURN_STATUSES = (1, 2, 3, 4)
        turn_status_name = (
            ChatTurnStatus(exchange.turn_status).name
            if exchange.turn_status in VALID_TURN_STATUSES
            else None
        )

        exec_mode = exchange.execution_mode
        if not exec_mode and debug_trace:
            exec_mode = debug_trace.get("execution_mode") or debug_trace.get("executionMode") or ""

        exchange_data = ExchangeVO(
            id=str(exchange.id),
            conversation_id=exchange.conversation_id,
            question=exchange.question,
            answer=exchange.answer,
            tokens_used=exchange.tokens_used,
            created_at=exchange.created_at.isoformat() if exchange.created_at else None,
            execution_mode=exec_mode or "",
            turn_status=exchange.turn_status,
            first_response_time_ms=exchange.first_response_time_ms,
            thinking_steps=exchange.thinking_steps or "",
            references=references,
            recommendations=recommendations,
        ).model_dump(by_alias=True)

        exchange_data["exchangeId"] = str(exchange.id)
        exchange_data["status"] = turn_status_name
        exchange_data["editTime"] = exchange.updated_at.isoformat() if exchange.updated_at else None
        exchange_data["totalResponseTimeMs"] = exchange.total_response_time_ms
        exchange_data["errorMessage"] = exchange.error_message or ""
        exchange_data["usedTools"] = used_tools
        exchange_data["debugTrace"] = _camel_case_keys(debug_trace)
        exchange_data["thinkingSteps"] = thinking_steps

        stages = await ObservabilityRepository.get_trace_stages(
            db, request.conversation_id, request.exchange_id
        )
        stage_traces = [
            {
                "stageId": s.id,
                "stageCode": s.stage_code,
                "stageName": s.stage_name or s.stage_code,
                "stageState": (
                    ChatTurnStatus(s.stage_state).name
                    if s.stage_state in VALID_TURN_STATUSES
                    else None
                ),
                "stageOrder": s.stage_order,
                "stageLevel": s.stage_level,
                "parentStageId": s.parent_stage_id,
                "startTime": s.start_time.isoformat() if s.start_time else None,
                "endTime": s.end_time.isoformat() if s.end_time else None,
                "durationMs": s.duration_ms,
                "summaryText": s.summary_text or "",
                "errorMessage": s.error_message or "",
                "snapshotJson": s.snapshot_json or "",
            }
            for s in stages
        ]

        return ApiResponse.ok(
            data={
                "exchange": exchange_data,
                "stageTraces": stage_traces,
            }
        )
    except Exception:
        logger.error("failed to load conversation exchange detail", exc_info=True)
        return ApiResponse.fail("获取对话轮次详情失败，请稍后重试")


@router.post(
    "/exchange/feedback",
    summary="提交会话反馈 (Ground Truth)",
    response_model=ApiEnvelope[Any],
)
async def submit_exchange_feedback(
    request: EvaluationFeedbackRequest,
    fastapi_req: Request,
    db: AsyncSession = Depends(get_db),
    identity: Identity = Depends(get_identity),
) -> dict[str, Any]:
    from app.api.schemas.response import ApiResponse

    await assert_session_access(db, request.conversation_id, identity)
    exchange = await ConversationRepository.get_exchange(
        db, request.exchange_id, request.conversation_id
    )
    if not exchange:
        return ApiResponse.fail("对话轮次不存在")

    await ObservabilityRepository.create_evaluation_dataset(
        db,
        tenant_id=identity.tenant_id,
        question=exchange.question,
        ground_truth=request.ground_truth,
        contexts=exchange.references,
        exchange_id=request.exchange_id,
        conversation_id=request.conversation_id,
    )

    return ApiResponse.ok(data={"message": "感谢您的反馈，已加入评测库。"})


@router.post(
    "/rate",
    summary="点赞/踩反馈",
    response_model=ApiEnvelope[Any],
)
async def rate_exchange(
    request: ExchangeRatingRequest,
    fastapi_req: Request,
    db: AsyncSession = Depends(get_db),
    identity: Identity = Depends(get_identity),
) -> dict[str, Any]:
    from app.api.schemas.response import ApiResponse
    from app.observability.metrics import EXCHANGE_RATING_TOTAL

    await assert_session_access(db, request.conversation_id, identity)
    await ObservabilityRepository.create_exchange_feedback(
        db,
        conversation_id=request.conversation_id,
        exchange_id=request.exchange_id,
        tenant_id=identity.tenant_id,
        rating=request.rating,
        comment=request.comment,
    )

    label = "thumbs_up" if request.rating == 1 else "thumbs_down"
    EXCHANGE_RATING_TOTAL.labels(rating=label).inc()
    logger.info("exchange rated", rating=label, exchange_id=request.exchange_id)

    return ApiResponse.ok(data={"message": "感谢您的评价！"})
