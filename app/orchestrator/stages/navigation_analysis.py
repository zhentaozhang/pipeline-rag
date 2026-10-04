"""Stage 8 — 文档导航分析

根据路由结果执行 Neo4j/ES 导航分析，决定执行模式（GRAPH_ONLY / GRAPH_THEN_EVIDENCE / RETRIEVAL）。
"""

from __future__ import annotations

import structlog

from app.common.enums import ExecutionMode
from app.contracts import ExecutionPlan
from app.orchestrator.context import PrepareContext
from app.orchestrator.navigation_analyzer import RewriteResult as NavRewriteResult
from app.orchestrator.navigation_analyzer import (
    analyze as nav_analyze,
)
from app.orchestrator.navigation_analyzer import (
    has_navigation_intent_async,
)
from app.orchestrator.pipeline import Stage, StageResult, StageSignal

logger = structlog.get_logger(__name__)


class NavigationAnalysisStage(Stage[PrepareContext, ExecutionPlan]):
    async def process(self, ctx: PrepareContext) -> StageResult[PrepareContext, ExecutionPlan]:
        doc_id = (
            ctx.routed_document_id
            or (ctx.original_doc_ids[0] if ctx.original_doc_ids else None)
            or ctx.original_selected_document_id
        )

        # P0-3: 导航意图预筛——结合正则快速规则与 JEV System 1 Noul 决策兜底
        route_text = f"{ctx.question} {ctx.rewritten_question}".strip()
        preflight = getattr(ctx, "preflight", None)
        prefetched_nav = getattr(preflight, "nav_intent", None) if preflight is not None else None
        has_nav = (
            prefetched_nav
            if prefetched_nav is not None
            else await has_navigation_intent_async(route_text)
        )
        if not has_nav:
            ctx.execution_mode = ExecutionMode.RETRIEVAL
            ctx.retrieval_question = ctx.rewritten_question or ctx.question
            ctx.retrieval_sub_questions = ctx.rewrite_sub_questions or [ctx.question]
            return StageResult(signal=StageSignal.CONTINUE, context=ctx)

        nav_rewrite = NavRewriteResult(
            rewritten_question=ctx.rewritten_question,
            sub_questions=ctx.rewrite_sub_questions,
        )
        nav_result = await nav_analyze(
            doc_id=doc_id,
            original_question=ctx.question,
            rewrite_result=nav_rewrite,
        )

        if nav_result:
            mode_raw = nav_result.execution_mode
            if mode_raw:
                try:
                    ctx.execution_mode = ExecutionMode(mode_raw)
                except ValueError:
                    ctx.execution_mode = ExecutionMode.RETRIEVAL
            else:
                ctx.execution_mode = ExecutionMode.RETRIEVAL
            ctx.navigation_decision = nav_result
            ctx.retrieval_question = ctx.rewritten_question or ctx.question
            ctx.retrieval_sub_questions = ctx.rewrite_sub_questions or [ctx.question]
        else:
            ctx.execution_mode = ExecutionMode.RETRIEVAL
            ctx.retrieval_question = ctx.rewritten_question or ctx.question
            ctx.retrieval_sub_questions = ctx.rewrite_sub_questions or [ctx.question]

        return StageResult(signal=StageSignal.CONTINUE, context=ctx)
