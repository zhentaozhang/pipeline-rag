"""对话 DTO — 澄清、历史上下文、启动计划与执行计划。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from app.common.enums import ChatQueryMode, ExecutionMode
from app.contracts.base import CamelModel
from app.contracts.navigation import DocumentNavigationDecision
from app.contracts.retrieval import SubQuestion


class ClarificationQuestion(BaseModel):
    """单个追问问题"""

    question: str
    options: list[str] = Field(default_factory=list)
    user_name: str | None = None


class ClarificationQA(BaseModel):
    """追问 Q&A 对"""

    question: str
    answer: str


class AnswerHistoryContext(BaseModel):
    """回答历史上下文：历史对话中的问答对，用于减少重复检索和保持话题连贯性"""

    rendered_text: str = ""
    structured_context: str = ""
    recent_context: str = ""
    follow_up_question: bool = False
    total_budget: int = 0
    recent_budget: int = 0
    structured_budget: int = 0

    @property
    def is_empty(self) -> bool:
        return not self.rendered_text.strip()


class HistoryPlanningContext(BaseModel):
    """检索历史规划上下文：摘要、目标、已确认事实、用户偏好、已解决问题、待跟进问题、检索提示"""

    summary: str = ""
    goals: list[str] = Field(default_factory=list)
    facts: list[str] = Field(default_factory=list)
    user_preferences: list[str] = Field(default_factory=list)
    resolved_points: list[str] = Field(default_factory=list)
    pending_questions: list[str] = Field(default_factory=list)
    retrieval_hints: list[str] = Field(default_factory=list)


class StreamLaunchPlan(BaseModel):
    """启动计划"""

    question: str
    conversation_id: str
    chat_mode: ChatQueryMode
    # 本次请求选定的文档范围（与 ChatRequest.doc_ids 一致，供启动链路自描述）
    doc_ids: list[str] = Field(default_factory=list)
    selected_document_id: int | None = None
    selected_document_name: str | None = None
    selected_task_id: int | None = None
    lease_key: str | None = None
    lease_owner_token: str | None = None
    current_date: str = ""
    current_date_text: str = ""


class SubPlan(BaseModel):
    """子执行计划（多 Agent 场景下的单个 Worker 计划）"""

    id: str
    mode: ExecutionMode
    question: str
    sub_questions: list[SubQuestion] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list)  # 依赖的 SubPlan id
    doc_ids: list[str] = Field(default_factory=list)
    context: dict[str, Any] = Field(default_factory=dict)
    navigation_decision: DocumentNavigationDecision | None = None

    # ── 审核追踪 ────────────────────────────────────────
    review_status: str | None = None  # "approved"|"rejected"
    review_feedback: str | None = None


class ExecutionPlan(BaseModel):
    """
    Pre-Orchestrator 输出的执行计划
    执行计划
    """

    mode: ExecutionMode
    tenant_id: str = "default"
    original_question: str
    rewritten_question: str  # 意图补全后的完整问题
    sub_questions: list[SubQuestion] = Field(default_factory=list)
    clarification_hint: str | None = None  # 歧义时的追问内容
    is_time_sensitive: bool = False  # 是否包含时间敏感查询
    context_summary: str = ""  # 当前轮记忆上下文摘要
    clarification_reply: str = ""
    refusal_reply: str | None = None
    # REFUSAL 执行器的思考提示语；None 时用安全拦截默认文案。
    # 区分"安全拦截"与"能力不可用"两类终止，避免后者显示误导性提示。
    refusal_thinking: str | None = None
    clarification_options: list[str] = Field(default_factory=list)
    selected_document_id: str | None = None  # 选中的主文档（路由结果）
    navigation_decision: DocumentNavigationDecision | None = None  # 导航决策（对应图谱模式）

    # ── 补齐字段 ──────────────────────────────────────────────────────────
    chat_mode: ChatQueryMode | None = None
    agent_question: str | None = None
    enriched_question: str = ""
    rewrite_sub_questions: list[str] = Field(default_factory=list)
    retrieval_question: str | None = None
    retrieval_sub_questions: list[str] = Field(default_factory=list)
    history_summary: str = ""
    long_term_summary: str = ""
    history_planning_context: HistoryPlanningContext | None = None
    answer_history_context: AnswerHistoryContext | None = None
    current_date: str = ""
    current_date_text: str = ""
    requires_fresh_search: bool = False
    requires_current_date_anchoring: bool = False
    keywords: list[str] = Field(default_factory=list)

    # ── 用户事实记忆（P3 · 账本式，跨轮个性化）──────────────────────
    user_memory_context: list[str] = Field(default_factory=list)
    # 索引行：只说"账上有多少条"，不把全部事实塞进 prompt
    user_memory_index: str = ""
    # 用户在追问自己的信息、但账上为空时为真：回答要显式说明「未记录」，不许编
    user_memory_abstention: bool = False

    # ── 多 Agent 并行执行 ────────────────────────────────────────────
    supervisor_mode: bool = False
    sub_plans: list[SubPlan] = Field(default_factory=list)
    selected_document_name: str | None = None
    selected_task_id: str | None = None
    retrieval_document_ids: list[str] = Field(default_factory=list)
    retrieval_task_ids: list[str] = Field(default_factory=list)
    clarification_reason: str | None = None
    no_evidence_reply: str | None = None
    recent_history_transcript: str = ""
    answer_recent_transcript: str = ""

    # ── 回答质量审核 ─────────────────────────────────────────────────
    review_round: int = 0

    # ── 压缩字段 ───────────────────────────────────────────────────
    history_compression_applied: bool = False
    history_covered_exchange_id: int | None = None
    history_covered_exchange_count: int | None = None
    history_compression_count: int | None = None


class ConversationSessionVO(CamelModel):
    """会话列表项。

    放在 contracts 而不是 api 层：由 `app/chat/session_service` 构造并序列化，
    service 不能反向依赖 api（否则 chat 域无法脱层测试）。
    """

    id: int = 0
    conversation_id: str = ""
    title: str = ""
    created_at: str | None = None
    chat_mode: str = "auto"
    exchange_count: int = 0
    memory_summary: str = ""
    running: bool = False
    message_count: int = 0
    latest_user_message: str = ""
    latest_assistant_message: str = ""
    latest_exchange_id: str | None = None
    latest_turn_status: str = ""
    latest_turn_error_message: str = ""
    selected_document_id: str = ""
    selected_document_name: str = ""
    updated_at: str | None = None


class SessionPageResponse(CamelModel):
    """会话列表分页响应"""

    records: list[ConversationSessionVO] = Field(default_factory=list, alias="sessions")
    total: int = 0
    page_no: int = 1
    page_size: int = 20
    total_pages: int = 0


class SessionDetailVO(CamelModel):
    """会话详情"""

    id: int = 0
    conversation_id: str = ""
    title: str = ""
    memory_summary: str = ""
    created_at: str | None = None
    chat_mode: str = "auto"
    exchange_count: int = 0
    running: bool = False
    message_count: int = 0
    latest_user_message: str = ""
    latest_assistant_message: str = ""
    latest_exchange_id: str | None = None
    latest_turn_status: str = ""
    latest_turn_error_message: str = ""
    selected_document_id: str = ""
    selected_document_name: str = ""
    updated_at: str | None = None
    exchanges: list[dict] = Field(default_factory=list)


class ChatRequest(BaseModel):
    """流式对话请求体（与前端 React 约定格式完全一致）

    放在 contracts 而不是 api：`BusinessChatService.stream` 需要它的类型，
    而 chat 域不能反向依赖 api；飞书渠道用 `SimpleNamespace` 构造同形状对象，
    因此读取方只能按属性名访问这些字段。
    """

    question: str = Field(..., min_length=1, max_length=4000)
    conversation_id: str | None = Field(default=None, alias="conversationId")
    chat_mode: str = Field(default="auto", alias="chatMode")
    doc_ids: list[str] = Field(default_factory=list, alias="docIds")
    selected_document_id: str | None = Field(default=None, alias="selectedDocumentId")
    user_key: str | None = Field(default=None, alias="userKey")  # 用户级事实记忆维度
    model_config = {"populate_by_name": True}


class SessionListRequest(BaseModel):
    """会话列表查询参数（由 chat/session_service 直接消费，故放在 contracts）"""

    keyword: str | None = None
    chat_mode: str | None = Field(default=None, alias="chatMode")
    turn_status: str | None = Field(default=None, alias="turnStatus")
    user_id: str | None = Field(default=None, alias="userId")
    tenant_id: str | None = Field(default=None, alias="tenantId")
    page_no: int = Field(default=1, alias="pageNo")
    page_size: int = Field(default=20, alias="pageSize")
    model_config = {"populate_by_name": True}
