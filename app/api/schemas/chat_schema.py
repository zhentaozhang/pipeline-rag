"""对话轮次（Exchange）出参模型。"""

from pydantic import Field

from app.contracts.base import CamelModel


class ExchangeVO(CamelModel):
    id: str = ""
    conversation_id: str = ""
    question: str = ""
    answer: str = ""
    tokens_used: int | None = None
    created_at: str | None = None
    execution_mode: str = ""
    turn_status: int | None = None
    first_response_time_ms: int | None = None
    thinking_steps: str = ""
    references: list[dict] = Field(default_factory=list)
    recommendations: list[str] = Field(default_factory=list)
