"""流式结束时的收尾：落库、记忆更新、指标与租约释放。"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from time import monotonic

import structlog

from app.chat.runtime_cleanup import release_runtime
from app.chat.service_utils import _build_error_message
from app.chat.state_machine import ConversationState
from app.chat.task_info import ChatTaskInfo
from app.common.enums import ChatTurnStatus
from app.common.sse import SSEEventType, sse_event
from app.common.tokens import estimate_cjk_tokens
from app.config import get_settings
from app.contracts import ExecutionPlan
from app.eventbus.bus import bus
from app.eventbus.events import (
    ConversationCancelledPayload,
    ConversationCompletedPayload,
    ConversationFailedPayload,
    Event,
    MemorySavedPayload,
)
from app.observability import SpanKind

logger = structlog.get_logger(__name__)


async def finalize_stream(
    db,
    task: ChatTaskInfo,
    plan: ExecutionPlan | None,
    question: str,
    conversation_id: str,
    temp_exchange_id: int,
    state,
    acquired: bool,
    lease_mgr,
    memory_service,
    archive_store,
    session,
) -> None:
    _step_log: list[str] = []
    _finalize_t0 = monotonic()

    def _mark(step: str) -> None:
        _step_log.append(f"{step}={monotonic() - _finalize_t0:.1f}s")

    try:
        if task.sm.state in {ConversationState.EXECUTING}:
            task.sm.transition(ConversationState.FINALIZING)

        elapsed_total = int((datetime.now(UTC) - task.start_time).total_seconds() * 1000)
        final_tokens = task.total_tokens
        if final_tokens == 0:
            final_tokens = estimate_cjk_tokens(question + "".join(state.full_answer))

        # 用命名常量而不是 2/3/4：这几个值在 DB 里是裸整数（无 CHECK 约束），
        # 写错一个数字只会表现为"前端状态显示不对"，没有任何报错。
        if state.turn_stopped:
            turn_status = ChatTurnStatus.STOPPED
        elif state.turn_failed:
            turn_status = ChatTurnStatus.FAILED
        else:
            turn_status = ChatTurnStatus.COMPLETED

        try:
            await archive_store.complete_exchange(
                exchange_id=temp_exchange_id,
                conversation_id=conversation_id,
                answer="".join(state.full_answer),
                tokens_used=final_tokens,
                turn_status=turn_status,
                first_response_time_ms=task.first_response_time_ms or None,
                total_response_time_ms=elapsed_total or None,
                references=state.collected_references if state.collected_references else None,
                recommendations=state.collected_recommendations
                if state.collected_recommendations
                else None,
                thinking_steps=task.thinking_steps if task.thinking_steps else None,
                used_tools=task.used_tools if task.used_tools else None,
                debug_trace=task.debug_trace.model_dump() if task.debug_trace else None,
                error_message=""
                if not (state.turn_failed or state.turn_stopped)
                else state.last_error_message,
            )
            logger.info(
                "exchange finalized",
                exchange_id=temp_exchange_id,
                turn_failed=state.turn_failed,
                turn_stopped=state.turn_stopped,
            )
            _mark("complete_exchange")

            if turn_status == ChatTurnStatus.COMPLETED and getattr(task, "degraded", False):
                # B2-1：降级轮次不写长期记忆。原状只要 turn_status==2 就写，
                # 于是"多源分解失败/拓扑成环"这种没回答出东西的轮次会变成
                # 下一轮的事实依据（垃圾进记忆）。
                from app.observability.metrics import DEGRADATION_TOTAL

                DEGRADATION_TOTAL.labels(reason="memory_skipped_degraded").inc()
                logger.warning(
                    "memory save skipped (degraded turn)",
                    conversation_id=conversation_id,
                    reasons=task.degradation_reasons,
                )
                _mark("memory_skipped_degraded")
            elif turn_status == ChatTurnStatus.COMPLETED:
                await memory_service.save(
                    conversation_id=conversation_id,
                    question=question,
                    answer="".join(state.full_answer),
                    exchange_id=temp_exchange_id,
                )
                _mark("memory_save")
                await bus.emit(
                    Event(
                        name="memory.saved",
                        payload=MemorySavedPayload(
                            conversation_id=conversation_id,
                            exchange_id=temp_exchange_id,
                        ),
                        conversation_id=conversation_id,
                        exchange_id=temp_exchange_id,
                    )
                )
            await db.commit()
        except Exception:
            logger.exception("persist exchange failed")
        _mark("end")

        # 标题生成改为 Celery 异步执行（体检 B5）：避免流式请求收尾被 LLM 调用阻塞。
        # 任务内部会用独立 DB session，并二次校验标题未被用户重命名。
        # 用标量查询取标题，避免 finalize 阶段 ORM 属性访问触发 async IO（MissingGreenlet）
        if turn_status == ChatTurnStatus.COMPLETED and state.full_answer:
            try:
                current_title = await archive_store.get_session_title(conversation_id)
            except Exception:
                logger.exception("session title lookup failed", conversation_id=conversation_id)
                current_title = None
            if current_title == question:
                try:
                    from app.chat.tasks import task_generate_session_title

                    task_generate_session_title.delay(
                        conversation_id, question, "".join(state.full_answer)[:1000]
                    )
                except Exception as title_err:
                    logger.warning(
                        "session title task dispatch failed",
                        error=str(title_err),
                        exc_info=True,
                    )

            # P3 用户事实记忆（Mem0 式）：异步抽取（采样率控制，离线不阻塞收尾）
            try:
                fm_settings = get_settings().fact_memory
                if fm_settings.enabled:
                    import random as _random

                    if _random.random() < fm_settings.extract_sample_rate:
                        from app.chat.tasks import task_extract_user_facts

                        task_extract_user_facts.delay(
                            conversation_id,
                            question,
                            "".join(state.full_answer)[:2000],
                            temp_exchange_id,
                            user_key=getattr(task, "user_key", None),
                        )
            except Exception as fact_err:
                logger.warning(
                    "user facts dispatch failed",
                    error=str(fact_err),
                    exc_info=True,
                )

        if task.tracer:
            try:
                await task.tracer.flush()
            except Exception:
                logger.exception("tracer flush failed", conversation_id=conversation_id)

        # 量化能力 #6：Token/成本落库（放在 trace flush 之后，避免 commit 干扰 flush 事务）
        try:
            from app.db.models.rag_observability import ChatModelUsageTrace
            from app.observability.cost import estimate_cost
            from app.observability.llm_metrics import record_llm_call

            # 缓存命中数来自上游 usage（task.prompt_cache_hit_tokens）；此前写死 0，
            # 导致 cost.py 的折扣分支是死代码、成本永远按上限价记账。
            _cost = estimate_cost(
                task.model_name,
                task.prompt_tokens,
                task.completion_tokens,
                cache_hit_tokens=task.prompt_cache_hit_tokens,
                cache_hit_factor=get_settings().llm.cache_hit_price_factor,
            )
            # 一次对话轮次 = 一轮 LLM 调用（可能多次内部调用，token 已累加），
            # 次数/耗时/成本在这里一次性落指标，避免每个调用点各记一遍。
            record_llm_call(
                task.model_name,
                float(elapsed_total),
                cost_usd=_cost,
                status="error" if task.degraded else "ok",
            )
            effective_trace_id = (
                (task.tracer.trace_id if task.tracer else None)
                or task.trace_id
                or str(temp_exchange_id)
            )
            db.add(
                ChatModelUsageTrace(
                    trace_id=effective_trace_id,
                    exchange_id=temp_exchange_id,
                    session_id=conversation_id,
                    model_name=task.model_name,
                    prompt_tokens=task.prompt_tokens,
                    completion_tokens=task.completion_tokens,
                    total_tokens=task.total_tokens,
                    prompt_cache_hit_tokens=task.prompt_cache_hit_tokens,
                    cost_usd=round(_cost, 6),
                    duration_ms=elapsed_total,
                )
            )
            await db.commit()
        except Exception:
            logger.warning(
                "usage trace persist failed", exchange_id=temp_exchange_id, exc_info=True
            )
        _mark("usage_persist")

        try:
            if state.turn_stopped:
                task.sm.transition(ConversationState.CANCELLED)
            elif state.turn_failed:
                task.sm.transition(ConversationState.FAILED)
            elif task.sm.state in {
                ConversationState.FINALIZING,
                ConversationState.EXECUTING,
                ConversationState.PREPARED,
            }:
                task.sm.transition(ConversationState.COMPLETED)
        except Exception:
            logger.exception("state_machine.final_transition_error")
        _mark("state_transition")

        try:
            _event: Event[
                ConversationCompletedPayload
                | ConversationFailedPayload
                | ConversationCancelledPayload
            ]
            if turn_status == ChatTurnStatus.COMPLETED:
                _event = Event(
                    name="conversation.completed",
                    payload=ConversationCompletedPayload(
                        exchange_id=temp_exchange_id,
                        turn_status=turn_status,
                        total_tokens=final_tokens,
                        total_duration_ms=elapsed_total,
                    ),
                    conversation_id=conversation_id,
                    exchange_id=temp_exchange_id,
                )
            elif turn_status == ChatTurnStatus.FAILED:
                _event = Event(
                    name="conversation.failed",
                    payload=ConversationFailedPayload(
                        exchange_id=temp_exchange_id,
                        error=state.last_error_message or "unknown",
                    ),
                    conversation_id=conversation_id,
                    exchange_id=temp_exchange_id,
                )
            else:
                _event = Event(
                    name="conversation.cancelled",
                    payload=ConversationCancelledPayload(
                        exchange_id=temp_exchange_id,
                    ),
                    conversation_id=conversation_id,
                    exchange_id=temp_exchange_id,
                )
            await bus.emit(_event)
        except Exception:
            logger.exception("eventbus.conversation_finalize_error")

    finally:
        # 计时日志放在最外层 finally：前面的任何一步异常都不该让这条日志消失。
        try:
            await release_runtime(task, conversation_id, lease_mgr, acquired)
        finally:
            _mark("runtime_released")
            logger.info("finalize step timing", steps=", ".join(_step_log))


async def handle_cancelled_stream(
    task: ChatTaskInfo,
    plan: ExecutionPlan | None,
    conversation_id: str,
    temp_exchange_id: int,
) -> AsyncIterator[str]:
    logger.info("chat stream cancelled by client or stop command", conversation_id=conversation_id)
    if task.finalize() and task.tracer:
        async with task.tracer.span("cancel", kind=SpanKind.PIPELINE):
            pass
        task.cancel()
    yield sse_event(
        SSEEventType.STATUS,
        "⏹ 已停止生成",
        conversation_id=conversation_id,
        exchange_id=temp_exchange_id,
    )
    yield sse_event(
        SSEEventType.ERROR,
        "已停止生成",
        conversation_id=conversation_id,
        exchange_id=temp_exchange_id,
    )
    yield sse_event(
        SSEEventType.DONE, conversation_id=conversation_id, exchange_id=temp_exchange_id
    )


async def handle_error_stream(
    task: ChatTaskInfo,
    plan: ExecutionPlan | None,
    exc: Exception,
    conversation_id: str,
    temp_exchange_id: int,
) -> AsyncIterator[str]:
    logger.exception("chat stream error", conversation_id=conversation_id)
    last_error_message = _build_error_message(exc)
    if task.finalize() and task.tracer:
        async with task.tracer.span("error", kind=SpanKind.PIPELINE):
            pass
    yield sse_event(
        SSEEventType.ERROR,
        last_error_message,
        conversation_id=conversation_id,
        exchange_id=temp_exchange_id,
    )
    yield sse_event(
        SSEEventType.DONE, conversation_id=conversation_id, exchange_id=temp_exchange_id
    )
