"""执行结果 DTO — Worker 结果、Prompt 组装结果与管理端返回体。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from app.common.enums import ExecutionMode


class WorkerResult(BaseModel):
    """单个 Worker 执行结果"""

    sub_plan_id: str
    mode: ExecutionMode
    text: str = ""
    references: list[dict[str, Any]] = Field(default_factory=list)
    thinking_steps: list[str] = Field(default_factory=list)
    error: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class PromptAssemblyResult(BaseModel):
    """Prompt 组装结果"""

    system_prompt: str
    user_prompt: str
    total_budget: int = 0  # totalEvidenceMaxChars
    per_sub_question_budget: int = 0  # perSubQuestionEvidenceMaxChars
    rendered_reference_count: int = 0
    omitted_reference_count: int = 0
    rendered_reference_details: list[str] = Field(default_factory=list)
    omitted_reference_details: list[str] = Field(default_factory=list)


class ConversationSessionListVo(BaseModel):
    id: int
    conversation_id: str
    title: str
    updated_at: str | None = None


class ConversationStopVo(BaseModel):
    conversation_id: str
    stopped: bool


class DocumentUploadVo(BaseModel):
    doc_id: str
    task_id: str
    document_name: str
    parse_status: str | None = None
    strategy_status: str | None = None
    index_status: str | None = None
    content: Any = None
