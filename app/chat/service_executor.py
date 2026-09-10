"""一次对话流的核心执行：计划、检索、生成、工具调用与事件产出。

execute_stream 只保留阶段顺序与 SSE 事件顺序，各阶段拆成本模块私有函数：yield 全部留在
execute_stream 内，所以"什么时候给前端发什么"仍是一眼可读的一条线，而单步逻辑可以单独
替换与单测。脚本与边界缘由见 docs/engineering-notes.md「app/chat/service_executor.py」。
"""

import asyncio
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import structlog

from app.chat import citation_stage, stream_inspector
from app.chat.exchange_metrics import close_exchange_metrics
from app.chat.state_machine import ConversationState
from app.chat.task_info import ChatTaskInfo
from app.common.enums import ExecutionMode, chat_mode_label
from app.common.sse import SSEEventType, sse_event
from app.contracts import ChatDebugTrace, ExecutionPlan
from app.memory import injection as memory_injection
from app.observability.metrics import ACTIVE_EXCHANGES, EXECUTION_MODE_TOTAL

logger = structlog.get_logger(__name__)

_background_eval_tasks: set[asyncio.Task] = set()

# 执行器产出过程中，每隔多久向 Redis 确认一次会话租约仍在自己手里
_LEASE_CHECK_SECONDS = 3.0


@dataclass(slots=True)
class StreamContext:
    """一次流式执行的输入。

    这 15 个参数此前是 execute_stream 的裸关键字参数：签名长到 IDE 折行，
    改动一个参数要同步改调用方、mock 与文档。收进 dataclass 后：

    - 传参只传一个对象，调用点从 15 行降到 1 行；
    - 字段有类型与默认值，mypy 能查；
    - 单测可以只构造需要的字段（task 必填，其余按默认）。

    db 用 field(default=None) 而不是位置参数：它在 EXECUTING 阶段会被主动释放
    置空（见 execute_stream 内部），属于"可变状态"而非纯输入。
    """

    task: ChatTaskInfo
    conversation_id: str = ""
    temp_exchange_id: int = 0
    question: str = ""
    request: Any = None
    chat_mode: str = ""
    current_date_text: str = ""
    memory_service: Any = None
    archive_store: Any = None
    session: Any = None
    lease_mgr: Any = None
    state: Any = None
    trace_id: str | None = None
    get_session: Any = None
    db: Any = field(default=None)


async def _run_eval_background(
    pipeline: Any,
    pending: dict[str, Any],
    tracer: Any,
    timeout_seconds: float,
) -> None:
    """在后台独立安全执行 RAG 评估与 Tracer 落盘，杜绝因客户端连接断开抛出 CancelledError"""
    try:
        results = await pipeline.run(
            question=pending["question"],
            answer=pending["answer"],
            contexts=pending["contexts"],
            tracer=tracer,
            timeout=timeout_seconds,
        )
        for r in results:
            logger.info("rag_eval_result", metric=r.metric_name, value=r.value)
    except Exception:
        logger.exception("rag_evaluation_failed")
    finally:
        try:
            await asyncio.shield(tracer.flush())
        except Exception:
            logger.exception("tracer_flush_in_background_failed")


def _new_tracer(
    *,
    db: Any,
    request: Any,
    conversation_id: str,
    exchange_id: int,
    trace_id: str | None,
    session: Any,
    settings: Any,
) -> Any:
    """建本轮 Tracer 并预置 trace 骨架；session_id 只在拿到会话对象时写入。"""
    from app.observability import Tracer
    from app.observability.models import Trace
    from app.observability.tracer import new_trace_id

    tracer = Tracer(
        db=db,
        # 优先使用 OTel server span 透传的 trace_id（基础设施 span 与业务 trace 同 ID），否则回退
        trace_id=trace_id
        or getattr(getattr(request, "state", None), "app_trace_id", None)
        or new_trace_id(),
        conversation_id=conversation_id,
        exchange_id=exchange_id,
        sample_rate=settings.observability.sample_rate,
    )
    tracer._trace = Trace(
        trace_id=tracer._trace_id,
        conversation_id=tracer._conversation_id,
        exchange_id=tracer._exchange_id,
        session_id=str(session.id) if hasattr(session, "id") and session.id else None,
    )
    return tracer


async def _load_memory_context(get_session: Any, memory_service: Any, conversation_id: str) -> Any:
    """加载会话记忆：优先短事务直读（get_session），其次注入的 service，最后空上下文。"""
    if get_session is not None:
        from app.chat.memory_service import PersistentConversationMemoryService

        async with get_session() as prep_db:
            prep_memory_service = PersistentConversationMemoryService(prep_db)
            return await prep_memory_service.load(conversation_id)
    if memory_service is not None:
        return await memory_service.load(conversation_id)
    from app.chat.history import MemoryContext

    # MemoryContext 不接受 conversation_id（会话归属由 task.conversation_id 承载），
    # 早前误传该关键字会在无 get_session / memory_service 的兜底路径抛 TypeError。
    return MemoryContext()


async def _prepare_plan(
    *,
    question: str,
    conversation_id: str,
    memory_ctx: Any,
    request: Any,
    exchange_id: int,
    session: Any,
    settings: Any,
    task: ChatTaskInfo,
) -> ExecutionPlan:
    """编排：问题拆解 + 路由决策，再把用户事实记忆注入 plan（Mem0 式，默认关）。"""
    from app.orchestrator.orchestrator import prepare as orchestrator_prepare

    plan = await orchestrator_prepare(
        question=question,
        conversation_id=conversation_id,
        memory_ctx=memory_ctx,
        doc_ids=request.doc_ids,
        chat_mode=request.chat_mode,
        selected_document_id=request.selected_document_id,
        exchange_id=exchange_id,
        tenant_id=getattr(session, "tenant_id", "default"),
    )
    await memory_injection.inject_user_memory(
        plan=plan,
        question=question,
        conversation_id=conversation_id,
        task=task,
        settings=settings,
    )
    return plan


def _debug_trace(plan: ExecutionPlan, request: Any) -> ChatDebugTrace:
    """把执行计划摊平成本轮调试轨迹（前端「检索明细」面板的数据源）。"""
    navigation_decision = plan.navigation_decision
    history_context = plan.answer_history_context
    return ChatDebugTrace(
        execution_mode=plan.mode.value,
        chat_mode=chat_mode_label(plan.chat_mode) if plan.chat_mode else request.chat_mode,
        original_question=request.question,
        rewrite_question=plan.rewritten_question,
        rewrite_sub_questions=plan.rewrite_sub_questions,
        retrieval_question=plan.retrieval_question or "",
        agent_question=plan.agent_question,
        navigation_decision=navigation_decision.model_dump() if navigation_decision else {},
        history_summary=plan.history_summary,
        long_term_summary=plan.long_term_summary,
        recent_history_transcript=plan.recent_history_transcript,
        answer_recent_transcript=plan.answer_recent_transcript,
        answer_history_context=history_context.rendered_text if history_context else "",
        answer_history_follow_up_question=(
            history_context.follow_up_question if history_context else False
        ),
        history_compression_applied=bool(getattr(plan, "history_compression_applied", False)),
        history_covered_exchange_id=getattr(plan, "history_covered_exchange_id", None),
        history_covered_exchange_count=getattr(plan, "history_covered_exchange_count", 0) or 0,
        history_compression_count=getattr(plan, "history_compression_count", 0) or 0,
        current_date_text=plan.current_date_text,
        requires_fresh_search=plan.requires_fresh_search,
        requires_current_date_anchoring=plan.requires_current_date_anchoring,
        retrieval_sub_questions=plan.retrieval_sub_questions,
        selected_document_id=plan.selected_document_id,
        selected_task_id=plan.selected_task_id,
        retrieval_notes=[],
        used_channels=[],
        no_evidence_reply=plan.no_evidence_reply or "",
    )


async def _prepersist_exchange(
    *,
    get_session: Any,
    archive_store: Any,
    session: Any,
    plan: ExecutionPlan | None,
    exchange_id: int,
    conversation_id: str,
    question: str,
) -> None:
    """先落 exchange 行再开流：客户端中途断开时，这一轮在库里仍有记录。"""
    execution_mode = plan.mode.value if plan else "unknown"
    if get_session is not None:
        from app.chat.store import ConversationArchiveStore

        async with get_session() as prep_db:
            prep_archive_store = ConversationArchiveStore(prep_db)
            await prep_archive_store.start_exchange(
                exchange_id=exchange_id,
                conversation_id=conversation_id,
                session_id=session.id,
                question=question,
                execution_mode=execution_mode,
            )
        return
    if archive_store is not None:
        await archive_store.start_exchange(
            exchange_id=exchange_id,
            conversation_id=conversation_id,
            session_id=session.id,
            question=question,
            execution_mode=execution_mode,
        )


async def _release_db(db: Any) -> None:
    """零持有数据库连接保障：进入执行器前显式 commit + close 掉外部传入的 db。

    走 get_session 模式时前置步骤已在短事务退出后归还连接池，流式生成周期全程零持有连接。
    收尾提交失败通常是连接已断：记日志但不抛，流式响应已经开始了。
    """
    if db is None:
        return
    try:
        if hasattr(db, "commit"):
            await db.commit()
    except Exception:
        logger.warning("service_executor.pre_execute_commit_failed", exc_info=True)
    finally:
        try:
            if hasattr(db, "close"):
                await db.close()
        except Exception:
            logger.warning("service_executor.pre_execute_close_failed", exc_info=True)


def _stop_events(
    *, message: str, status_text: str, conversation_id: str, exchange_id: int
) -> list[str]:
    """停止本轮的三件套：状态提示 + 错误信息 + DONE，前端据此收尾。"""
    return [
        sse_event(
            SSEEventType.STATUS,
            status_text,
            conversation_id=conversation_id,
            exchange_id=exchange_id,
        ),
        sse_event(
            SSEEventType.ERROR,
            message,
            conversation_id=conversation_id,
            exchange_id=exchange_id,
        ),
        sse_event(SSEEventType.DONE, conversation_id=conversation_id, exchange_id=exchange_id),
    ]


async def _dispatch_chunks(
    registry: Any,
    plan: ExecutionPlan,
    *,
    task: ChatTaskInfo,
    state: Any,
    lease_mgr: Any,
    conversation_id: str,
    exchange_id: int,
) -> AsyncIterator[str]:
    """把执行器输出转成 SSE 行，并在两处就地刹车：用户停止、Redis 租约丢失。"""
    last_lease_check = time.monotonic()
    async for chunk in registry.dispatch(plan):
        if task.cancelled:
            state.turn_stopped = True
            state.last_error_message = "已停止生成"
            for event in _stop_events(
                message="已停止生成",
                status_text="⏹ 已停止生成",
                conversation_id=conversation_id,
                exchange_id=exchange_id,
            ):
                yield event
            return
        yield chunk

        if stream_inspector.inspect_chunk(chunk, task=task, state=state) == "text":
            elapsed = int((datetime.now(UTC) - task.start_time).total_seconds() * 1000)
            task.try_set_first_response_time(elapsed)
        stream_inspector.consume_usage_metadata(chunk, task=task)

        now_mono = time.monotonic()
        if lease_mgr is None or now_mono - last_lease_check < _LEASE_CHECK_SECONDS:
            continue
        last_lease_check = now_mono
        if await lease_mgr.is_owned():
            continue
        logger.warning(
            "redis lease lost mid-execution, forcing stop",
            conversation_id=conversation_id,
        )
        state.turn_stopped = True
        state.last_error_message = "会话锁已丢失，系统将停止当前执行"
        for event in _stop_events(
            message="会话锁已丢失，系统将停止当前执行",
            status_text="⏹ 会话租约已失效，已停止生成",
            conversation_id=conversation_id,
            exchange_id=exchange_id,
        ):
            yield event
        return


def _reference_events(
    *, state: Any, task: ChatTaskInfo, conversation_id: str, exchange_id: int
) -> list[str]:
    """汇总本轮引用并去重；没有引用就不发 REFERENCE 事件。"""
    state.collected_references.clear()
    state.collected_references.extend(task.references or [])
    if not state.collected_references:
        return []
    from app.chat.citation_verifier import dedupe_references

    unique_refs = dedupe_references(state.collected_references)
    if not unique_refs:
        return []
    state.collected_references.clear()
    state.collected_references.extend(unique_refs)
    return [
        sse_event(
            SSEEventType.REFERENCE,
            unique_refs,
            conversation_id=conversation_id,
            exchange_id=exchange_id,
        )
    ]


async def _no_evidence_answer(plan: ExecutionPlan, answer_text: str) -> bool:
    """本轮是否是「无证据兜底」回答。

    019 审查：曾按精确匹配判定，模型措辞微变即失效，改为去空白前缀匹配。兜底轮跳过推荐——
    推荐基于回答上下文，无证据时没有推荐价值。
    """
    no_evidence_reply = plan.no_evidence_reply or ""
    if not no_evidence_reply:
        return False
    return answer_text.replace(" ", "").startswith(no_evidence_reply.replace(" ", ""))


async def _recommendation_events(
    *,
    plan: ExecutionPlan | None,
    state: Any,
    question: str,
    answer_text: str,
    memory_ctx: Any,
    settings: Any,
    tracer: Any,
    conversation_id: str,
    exchange_id: int,
) -> list[str]:
    """澄清轮直接回选项；回答轮按回答内容生成推荐（无证据兜底轮跳过）。"""
    if plan is None:
        return []
    if plan.mode == ExecutionMode.CLARIFICATION:
        state.collected_recommendations.clear()
        state.collected_recommendations.extend(plan.clarification_options or [])
        if not state.collected_recommendations:
            return []
        return [
            sse_event(
                SSEEventType.RECOMMENDATION,
                state.collected_recommendations,
                conversation_id=conversation_id,
                exchange_id=exchange_id,
            )
        ]

    if not answer_text or await _no_evidence_answer(plan, answer_text):
        return []
    if not settings.recommendation.enabled:
        return []

    from app.observability import SpanKind
    from app.orchestrator.recommendation import RecommendationService

    async with tracer.span("recommendation", kind=SpanKind.PIPELINE):
        recommendations = await RecommendationService().generate_recommendations(
            question=question, answer=answer_text, memory_ctx=memory_ctx
        )
    if not recommendations:
        return []
    state.collected_recommendations.clear()
    state.collected_recommendations.extend(recommendations)
    return [
        sse_event(
            SSEEventType.RECOMMENDATION,
            recommendations,
            conversation_id=conversation_id,
            exchange_id=exchange_id,
        )
    ]


async def _citation_events(
    *,
    plan: ExecutionPlan | None,
    state: Any,
    question: str,
    answer_text: str,
    task: ChatTaskInfo,
    tracer: Any,
    conversation_id: str,
    exchange_id: int,
) -> list[str]:
    """生成后引用自检：正文追加诚实说明，尾注走独立 STATUS 事件。"""
    if not answer_text:
        return []
    from app.observability import SpanKind

    references = list(state.collected_references or []) or list(task.references or [])
    outcome = await citation_stage.verify_answer_citations(
        answer=answer_text,
        references=references,
        question=(
            plan.rewritten_question or plan.original_question or question if plan else question
        ),
        conversation_id=conversation_id,
        task=task,
        tracer=tracer,
        span_kind=SpanKind.PIPELINE,
    )
    if outcome is None:
        return []
    if outcome.append_text:
        state.full_answer.append(outcome.append_text)
    # B2-7：结论分档渲染（编造 / 未校验 / 判不支持），不再统一一句话。
    # 回答正文已流式发出，追加的尾注对用户不可见，所以走独立 SSE 事件。
    if not outcome.notice:
        return []
    return [
        sse_event(
            SSEEventType.STATUS,
            outcome.notice,
            conversation_id=conversation_id,
            exchange_id=exchange_id,
        )
    ]


def _schedule_eval(task: ChatTaskInfo, settings: Any) -> bool:
    """DONE 之后才评估：后台任务 + shield，客户端断开不会让评估变成失败。

    Returns:
        True 表示已把评估交给后台任务（此时不再同步 flush tracer）。

    """
    pending = getattr(task, "_pending_eval", None)
    if not pending:
        return False
    from app.observability.metrics.pipeline import EvaluationPipeline

    pipeline = EvaluationPipeline.standard()
    bg_task = asyncio.create_task(
        _run_eval_background(
            pipeline,
            pending,
            task.tracer,
            settings.rag.evaluation_timeout_seconds,
        )
    )
    _background_eval_tasks.add(bg_task)
    bg_task.add_done_callback(_background_eval_tasks.discard)
    return True


async def execute_stream(ctx: StreamContext) -> AsyncIterator[str]:
    """执行一次对话并逐条产出 SSE 行：记忆 → 编排 → 生成 → 引用 → 评价。

    输入统一走 StreamContext（task 必填）；各阶段实现拆在 _load_memory_context /
    _prepare_plan / _dispatch_chunks / _citation_events 等私有函数里，本函数只保留
    "什么时候给前端发什么"这一条线。
    """
    from app.config import get_settings
    from app.observability import SpanKind

    settings = get_settings()

    # 局部绑定：函数体保持原有可读性，同时只依赖 ctx 这一个入口
    task = ctx.task
    conversation_id = ctx.conversation_id
    temp_exchange_id = ctx.temp_exchange_id
    question = ctx.question
    request = ctx.request
    memory_service = ctx.memory_service
    archive_store = ctx.archive_store
    session = ctx.session
    lease_mgr = ctx.lease_mgr
    state = ctx.state
    trace_id = ctx.trace_id
    get_session = ctx.get_session
    db = ctx.db

    tracer = _new_tracer(
        db=db,
        request=request,
        conversation_id=conversation_id,
        exchange_id=temp_exchange_id,
        trace_id=trace_id,
        session=session,
        settings=settings,
    )
    task.tracer = tracer
    task.trace_id = tracer.trace_id
    ACTIVE_EXCHANGES.inc()
    plan: ExecutionPlan | None = None
    try:
        tracer.root("exchange", kind=SpanKind.PIPELINE)

        # 给当前 OTel span 打上应用层标识（未启用 OTel 时静默 no-op）
        from app.observability.otel_setup import tag_current_otel_span

        tag_current_otel_span(
            trace_id=tracer.trace_id,
            conversation_id=conversation_id,
            exchange_id=temp_exchange_id,
        )

        async with tracer.span("memory_load", kind=SpanKind.PIPELINE):
            memory_ctx = await _load_memory_context(get_session, memory_service, conversation_id)
        logger.info(
            "memory loaded",
            conversation_id=conversation_id,
            has_summary=bool(memory_ctx.summary_payload.summary),
            recent_turns=len(memory_ctx.recent_turns),
        )
        task.sm.transition(ConversationState.MEMORY_LOADED)

        task.sm.transition(ConversationState.ORCHESTRATING)
        async with tracer.span("orchestrator", kind=SpanKind.PIPELINE):
            plan = await _prepare_plan(
                question=question,
                conversation_id=conversation_id,
                memory_ctx=memory_ctx,
                request=request,
                exchange_id=temp_exchange_id,
                session=session,
                settings=settings,
                task=task,
            )
            task.plan = plan
            task.sm.transition(ConversationState.PREPARED)
            EXECUTION_MODE_TOTAL.labels(mode=plan.mode.value).inc()

            plan.agent_question = plan.original_question or ""
            task.debug_trace = _debug_trace(plan, request)
        logger.info(
            "execution plan ready",
            mode=plan.mode,
            sub_questions=len(plan.sub_questions),
        )

        task.exchange_id = temp_exchange_id
        await _prepersist_exchange(
            get_session=get_session,
            archive_store=archive_store,
            session=session,
            plan=plan,
            exchange_id=temp_exchange_id,
            conversation_id=conversation_id,
            question=question,
        )
        logger.info(
            "exchange pre-persisted",
            conversation_id=conversation_id,
            exchange_id=temp_exchange_id,
        )

        yield sse_event(
            SSEEventType.THINKING,
            "正在分析问题上下文。",
            conversation_id=conversation_id,
            exchange_id=temp_exchange_id,
        )
        task.sm.transition(ConversationState.EXECUTING)
        await _release_db(db)
        db = None

        from app.executors.registry import ExecutorRegistry

        registry = ExecutorRegistry(db=db, task=task)
        async for chunk in _dispatch_chunks(
            registry,
            plan,
            task=task,
            state=state,
            lease_mgr=lease_mgr,
            conversation_id=conversation_id,
            exchange_id=temp_exchange_id,
        ):
            yield chunk

        if state.turn_stopped:
            citation_task = getattr(task, "_citation_task", None)
            if citation_task is not None:
                citation_task.cancel()
            task.finalize()
            return

        answer_text = "".join(state.full_answer)

        for event in _reference_events(
            state=state,
            task=task,
            conversation_id=conversation_id,
            exchange_id=temp_exchange_id,
        ):
            yield event

        for event in await _recommendation_events(
            plan=plan,
            state=state,
            question=question,
            answer_text=answer_text,
            memory_ctx=memory_ctx,
            settings=settings,
            tracer=tracer,
            conversation_id=conversation_id,
            exchange_id=temp_exchange_id,
        ):
            yield event

        if task.debug_trace and task.debug_trace.limit_stats and task.used_tools:
            task.debug_trace.limit_stats.tool_call_used = len(task.used_tools)

        # 017 生成侧：引用验证器（LLM 自检引用-证据对应，追加诚实说明）
        # 核验本身拆在 app/chat/citation_stage.py；这里只负责把结果接到流上。
        for event in await _citation_events(
            plan=plan,
            state=state,
            question=question,
            answer_text=answer_text,
            task=task,
            tracer=tracer,
            conversation_id=conversation_id,
            exchange_id=temp_exchange_id,
        ):
            yield event

        task.finalize()
        yield sse_event(
            SSEEventType.DONE, conversation_id=conversation_id, exchange_id=temp_exchange_id
        )

        # ── 延迟评估：DONE 发出后在后台任务中安全执行，避免客户端断开导致 CancelledError ─
        if not _schedule_eval(task, settings):
            await tracer.flush()

    finally:
        close_exchange_metrics(task)
