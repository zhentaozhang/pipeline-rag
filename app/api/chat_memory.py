"""对话 API — /api/chat/*（记忆治理：查看 / 编辑 / 清除）"""

from typing import Any

import structlog
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas.response import ApiResponse
from app.db.session import get_db

logger = structlog.get_logger(__name__)

router = APIRouter()


class SessionIdRequest(BaseModel):
    conversation_id: str = Field(..., alias="conversationId")
    model_config = {"populate_by_name": True}


class MemoryUpdateRequest(BaseModel):
    conversation_id: str = Field(..., alias="conversationId")
    summary: str = Field("", max_length=8000)
    model_config = {"populate_by_name": True}


def _snapshot_data(conversation_id: str, snapshot: dict[str, Any] | None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "conversationId": conversation_id,
        "hasMemory": snapshot is not None,
        "summary": "",
        "payload": None,
        "coveredExchangeId": None,
        "coveredExchangeCount": None,
        "compressionCount": None,
        "summaryVersion": None,
        "updatedAt": None,
    }
    if snapshot:
        data.update(snapshot)
    return data


@router.post(
    "/session/memory/snapshot",
    summary="查看会话记忆",
)
async def get_memory_snapshot(
    request: SessionIdRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    from app.chat.memory_service import PersistentConversationMemoryService

    memory_service = PersistentConversationMemoryService(db)
    snapshot = await memory_service.get_snapshot(request.conversation_id)
    return ApiResponse.ok(data=_snapshot_data(request.conversation_id, snapshot))


@router.post(
    "/session/memory/update",
    summary="手工编辑长期摘要",
)
async def update_memory(
    request: MemoryUpdateRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    from app.chat.memory_service import PersistentConversationMemoryService

    text = request.summary.strip()
    if not text:
        return ApiResponse.fail("摘要内容不能为空")

    memory_service = PersistentConversationMemoryService(db)
    snapshot = await memory_service.update_summary_text(request.conversation_id, text)
    if snapshot is None:
        return ApiResponse.fail("该会话尚无摘要记忆，无法编辑")
    return ApiResponse.ok(data=_snapshot_data(request.conversation_id, snapshot))


@router.post(
    "/session/memory/delete",
    summary="清除会话记忆（摘要 + 事实）",
)
async def delete_memory(
    request: SessionIdRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    from app.chat.memory_service import PersistentConversationMemoryService

    memory_service = PersistentConversationMemoryService(db)
    counts = await memory_service.delete_all(request.conversation_id)
    return ApiResponse.ok(
        data={
            "conversationId": request.conversation_id,
            "summaryDeleted": counts["summary_deleted"],
            "factsDeleted": counts["facts_deleted"],
        }
    )
