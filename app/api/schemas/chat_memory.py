"""对话记忆治理的 HTTP 请求体。"""

from pydantic import BaseModel, Field

__all__ = ["MemoryUpdateRequest"]


class MemoryUpdateRequest(BaseModel):
    """手工编辑长期摘要"""

    conversation_id: str = Field(..., alias="conversationId")
    summary: str = Field("", max_length=8000)
    model_config = {"populate_by_name": True}
