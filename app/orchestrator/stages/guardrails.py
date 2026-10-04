"""Stage 3 — 企业意图护栏拦截"""

from __future__ import annotations

import structlog

from app.common.enums import ChatQueryMode
from app.contracts import ExecutionPlan
from app.orchestrator.context import PrepareContext
from app.orchestrator.guardrails import IntentGuardrailService
from app.orchestrator.pipeline import Stage, StageResult, StageSignal
from app.orchestrator.plan_builder import PlanBuilder

logger = structlog.get_logger(__name__)


class GuardrailStage(Stage[PrepareContext, "ExecutionPlan"]):
    async def process(self, ctx: PrepareContext) -> StageResult[PrepareContext, ExecutionPlan]:
        guardrail = IntentGuardrailService()
        verdict = await guardrail.evaluate(
            ctx.question,
            need_intent=ctx.chat_mode == ChatQueryMode.AUTO_DOCUMENT,
            need_nav=ctx.chat_mode != ChatQueryMode.OPEN_CHAT,
        )

        if not verdict.is_safe:
            logger.info(
                "guardrail blocked",
                question=ctx.question[:80],
                reason=verdict.block_reason,
            )
            plan = PlanBuilder.build_refusal_plan(ctx, verdict.block_reason)
            return StageResult(signal=StageSignal.TERMINATE, plan=plan)

        ctx.question = verdict.sanitized_question
        ctx.preflight = verdict.preflight

        return StageResult(signal=StageSignal.CONTINUE, context=ctx)
