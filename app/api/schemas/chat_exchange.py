"""对话轮次（exchange）相关的 HTTP 请求体。

只在 `app/api` 内使用，不外流到 service：它们描述的是 HTTP 报文形状，
不是业务契约，因此不进 `app/contracts`。
"""

from typing import Any

from pydantic import BaseModel, Field, field_validator

__all__ = [
    "EvaluationFeedbackRequest",
    "ExchangeIdRequest",
    "ExchangeRatingRequest",
    "RAGEvaluationRequest",
    "RetrievalObserveRequest",
]


class ExchangeIdRequest(BaseModel):
    """只按 conversationId + exchangeId 定位一轮对话"""

    conversation_id: str = Field(..., alias="conversationId")
    exchange_id: int = Field(..., alias="exchangeId")
    model_config = {"populate_by_name": True}

    @field_validator("exchange_id", mode="before")
    @classmethod
    def coerce_exchange_id(cls, v: Any) -> int:
        # 前端历史上有传字符串的；这里统一强转，避免 422 打断既有调用方
        return int(v)


class EvaluationFeedbackRequest(ExchangeIdRequest):
    """提交 ground truth"""

    ground_truth: str = Field(..., alias="groundTruth", min_length=1)


class ExchangeRatingRequest(ExchangeIdRequest):
    """点赞 / 踩"""

    rating: int = Field(..., ge=-1, le=1, description="1=点赞, -1=踩")
    comment: str | None = Field(None, max_length=500)


class RetrievalObserveRequest(BaseModel):
    """查看某轮的检索结果"""

    conversation_id: str = Field(..., alias="conversationId")
    exchange_id: str = Field(..., alias="exchangeId")
    model_config = {"populate_by_name": True}


class RAGEvaluationRequest(BaseModel):
    """对某轮对话触发 RAG 评估"""

    conversation_id: str = Field(..., alias="conversationId")
    exchange_id: str = Field(..., alias="exchangeId")
    model_config = {"populate_by_name": True}
