"""对话 API — /api/chat/* (会话管理、会话列表)"""

import uuid
from typing import Any

import structlog
from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_identity
from app.api.schemas.chat_session import (
    PinRequest,
    RenameRequest,
    SessionIdRequest,
    StopRequest,
)
from app.api.schemas.response import ApiEnvelope, ApiResponse
from app.chat import session_service as svc
from app.common.tenant import Identity
from app.contracts.conversation import SessionListRequest
from app.db.session import get_db

logger = structlog.get_logger(__name__)

router = APIRouter()


@router.post(
    "/session/create",
    summary="创建会话 ID",
    response_model=ApiEnvelope[Any],
)
async def create_session(identity: Identity = Depends(get_identity)) -> dict[str, Any]:
    """由服务端发号，避免客户端自生成 ID 被预占/猜测。"""
    return ApiResponse.ok(
        data={
            "conversationId": uuid.uuid4().hex,
            "tenantId": identity.tenant_id,
            "userId": identity.user_id,
        }
    )


@router.post(
    "/session/stop",
    summary="停止会话生成",
    response_model=ApiEnvelope[Any],
)
async def chat_stop(
    request: StopRequest,
    db: AsyncSession = Depends(get_db),
    identity: Identity = Depends(get_identity),
) -> dict[str, Any]:
    data = await svc.stop_session(db, request.conversation_id, identity=identity)
    return ApiResponse.ok(data=data)


@router.post(
    "/session/detail",
    summary="获取会话详情",
    response_model=ApiEnvelope[Any],
)
async def get_session_detail(
    request: SessionIdRequest,
    db: AsyncSession = Depends(get_db),
    identity: Identity = Depends(get_identity),
) -> dict[str, Any]:
    data = await svc.get_session_detail(
        db, request.conversation_id, user_id=request.user_id, identity=identity
    )
    if data is None:
        return ApiResponse.fail("会话不存在或无权访问: " + request.conversation_id)
    return ApiResponse.ok(data=data)


@router.post(
    "/session/reset",
    summary="删除会话",
    response_model=ApiEnvelope[Any],
)
async def reset_session(
    request: SessionIdRequest,
    db: AsyncSession = Depends(get_db),
    identity: Identity = Depends(get_identity),
) -> dict[str, Any]:
    data = await svc.reset_session(
        db, request.conversation_id, user_id=request.user_id, identity=identity
    )
    return ApiResponse.ok(data=data)


@router.post(
    "/session/rename",
    summary="重命名会话",
    response_model=ApiEnvelope[Any],
)
async def rename_session(
    request: RenameRequest,
    db: AsyncSession = Depends(get_db),
    identity: Identity = Depends(get_identity),
) -> dict[str, Any]:
    data = await svc.rename_session(
        db,
        request.conversation_id,
        request.title,
        user_id=request.user_id,
        identity=identity,
    )
    return ApiResponse.ok(data=data)


@router.post(
    "/session/recover",
    summary="恢复已删除会话",
    response_model=ApiEnvelope[Any],
)
async def recover_session(
    request: SessionIdRequest,
    db: AsyncSession = Depends(get_db),
    identity: Identity = Depends(get_identity),
) -> dict[str, Any]:
    data = await svc.recover_session(
        db, request.conversation_id, user_id=request.user_id, identity=identity
    )
    return ApiResponse.ok(data=data)


@router.post(
    "/session/pin",
    summary="置顶/取消置顶会话",
    response_model=ApiEnvelope[Any],
)
async def pin_session(
    request: PinRequest,
    db: AsyncSession = Depends(get_db),
    identity: Identity = Depends(get_identity),
) -> dict[str, Any]:
    data = await svc.pin_session(
        db,
        request.conversation_id,
        request.pinned,
        user_id=request.user_id,
        identity=identity,
    )
    return ApiResponse.ok(data=data)


@router.post(
    "/session/list",
    summary="会话列表",
    response_model=ApiEnvelope[Any],
)
async def list_sessions_post(
    body: SessionListRequest | None = None,
    db: AsyncSession = Depends(get_db),
    identity: Identity = Depends(get_identity),
) -> dict[str, Any]:
    req = body or SessionListRequest()
    data = await svc.list_sessions(db, req, identity=identity)
    return ApiResponse.ok(data=data)
