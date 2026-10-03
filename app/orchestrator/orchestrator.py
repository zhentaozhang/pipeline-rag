"""Pre-Orchestrator 主编排器：按声明式 Pipeline 串联九个阶段，输出 ExecutionPlan。

阶段顺序与短路点见 docs/engineering-notes.md「app/orchestrator/orchestrator.py」。
"""

from dataclasses import dataclass, field

import structlog

from app.common.enums import ChatQueryMode
from app.contracts import ExecutionPlan
from app.contracts.history import MemoryContext
from app.orchestrator.context import PrepareContext
from app.orchestrator.intent_detector import normalize_chat_mode_or_default
from app.orchestrator.pipeline import ParallelGroup, Pipeline, PipelineStage
from app.orchestrator.stages import (
    FinalPlanBuildingStage,
    GuardrailStage,
    HistoryBuildingStage,
    KnowledgeRoutingStage,
    NavigationAnalysisStage,
    OpenChatShortcutStage,
    QueryRewriteStage,
    TimeSensitivityStage,
    ValidationStage,
)
from app.orchestrator.supervisor import SupervisorService

logger = structlog.get_logger(__name__)


@dataclass
class PrepareRequest:
    """编排器输入 DTO（保持向后兼容）"""

    question: str
    conversation_id: str
    memory_ctx: MemoryContext
    doc_ids: list[str] = field(default_factory=list)
    chat_mode: str = "auto"
    selected_task_id: str | None = None
    selected_document_id: str | None = None
    selected_document_name: str | None = None
    exchange_id: int = 0
    tenant_id: str = "default"


async def prepare(
    question: str,
    conversation_id: str,
    memory_ctx: MemoryContext,
    doc_ids: list[str] | None = None,
    chat_mode: str = "auto",
    selected_task_id: str | None = None,
    selected_document_id: str | None = None,
    selected_document_name: str | None = None,
    exchange_id: int = 0,
    tenant_id: str = "default",
) -> ExecutionPlan:
    """编排器入口：将输入参数打包为 PrepareRequest 并执行管道"""
    req = PrepareRequest(
        question=question,
        conversation_id=conversation_id,
        memory_ctx=memory_ctx,
        doc_ids=doc_ids or [],
        chat_mode=chat_mode,
        selected_task_id=selected_task_id,
        selected_document_id=selected_document_id,
        selected_document_name=selected_document_name,
        exchange_id=exchange_id,
        tenant_id=tenant_id,
    )
    return await _prepare_impl(req)


async def _prepare_impl(req: PrepareRequest) -> ExecutionPlan:
    """编排器实现：构建 PrepareContext → 执行 Pipeline → Supervisor 后处理"""
    # ── chatMode 规范化 ────────────────────────────────────────────
    chat_mode: ChatQueryMode
    if req.chat_mode is None:
        raise ValueError("chatMode 不能为空")
    if isinstance(req.chat_mode, str):
        chat_mode = normalize_chat_mode_or_default(req.chat_mode)
    else:
        chat_mode = req.chat_mode

    # ── 构建统一上下文 ──────────────────────────────────────────────
    ctx = PrepareContext(
        question=req.question,
        original_question=req.question,
        conversation_id=req.conversation_id,
        memory_ctx=req.memory_ctx,
        chat_mode=chat_mode,
        tenant_id=req.tenant_id,
        exchange_id=req.exchange_id,
        original_doc_ids=req.doc_ids,
        original_selected_document_id=req.selected_document_id,
        original_selected_document_name=req.selected_document_name,
        original_selected_task_id=req.selected_task_id,
    )

    # ── 执行管道 ───────────────────────────────────────────────────
    pipeline = _build_orchestrator_pipeline()
    plan = await pipeline.run(ctx)

    # ── Post-pipeline: Supervisor 任务分解（可选）───────────────────
    supervisor = SupervisorService()
    plan = await supervisor.decompose(plan)
    return plan


def _build_orchestrator_pipeline() -> Pipeline[PrepareContext, ExecutionPlan]:
    """编排器管道声明：stage 按序执行，条件跳转由 .when() 声明式控制"""
    return Pipeline(
        stages=[
            PipelineStage(GuardrailStage()),
            # 配置/参数校验不依赖历史与时间：提前失败，避免为必然终止的请求做后续计算。
            # OPEN_CHAT 不依赖 RAG，必须先排除；否则 RAG_ENABLED=false 时闲聊请求会被
            # "文档问答未启用"拦下并抛异常。
            PipelineStage(ValidationStage()).when(
                lambda ctx: ctx.chat_mode != ChatQueryMode.OPEN_CHAT
            ),
            # 历史与时间感知互不依赖，写集合不相交。当前两者都是纯计算，
            # 分组的价值在于把依赖关系写进结构，而不是指望现在的并行收益。
            ParallelGroup(
                name="history+time",
                stages=[
                    PipelineStage(
                        HistoryBuildingStage(),
                        writes=frozenset(
                            {"history_planning_ctx", "history_summary", "answer_history_ctx"}
                        ),
                    ),
                    PipelineStage(
                        TimeSensitivityStage(),
                        writes=frozenset(
                            {
                                "requires_current_date_anchoring",
                                "requires_fresh_search",
                                "enriched_question",
                                "current_date",
                                "current_date_text",
                                "is_time_sensitive",
                            }
                        ),
                    ),
                ],
            ),
            PipelineStage(OpenChatShortcutStage()).when(
                lambda ctx: ctx.chat_mode == ChatQueryMode.OPEN_CHAT
            ),
            PipelineStage(QueryRewriteStage()),
            PipelineStage(KnowledgeRoutingStage()).when(
                lambda ctx: ctx.chat_mode in (ChatQueryMode.AUTO_DOCUMENT, ChatQueryMode.DOCUMENT)
            ),
            PipelineStage(NavigationAnalysisStage()),
            PipelineStage(FinalPlanBuildingStage()),
        ]
    )
