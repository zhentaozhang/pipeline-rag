"""对话会话相关的 HTTP 请求体。"""

from pydantic import BaseModel, Field

__all__ = ["PinRequest", "RenameRequest", "SessionIdRequest", "StopRequest"]


class SessionIdRequest(BaseModel):
    """按 conversationId 定位一个会话"""

    conversation_id: str = Field(..., alias="conversationId")
    user_id: str | None = Field(default=None, alias="userId")
    model_config = {"populate_by_name": True}


class StopRequest(SessionIdRequest):
    """停止当前回合"""


class RenameRequest(SessionIdRequest):
    """重命名会话"""

    title: str = Field(..., min_length=1, max_length=256)


class PinRequest(SessionIdRequest):
    """置顶 / 取消置顶"""

    pinned: bool = True
