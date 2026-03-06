"""会话记忆策略装配：窗口 / 摘要压缩 / 无记忆，以及策略名归一。

读窗口与渲染在 app/chat/history.py，构建摘要快照在 app/chat/compaction.py；
本模块只决定「本轮用哪种读法」，不读库、不生成摘要。

策略名归一只在这里做（normalize_memory_strategy）：配置里写的、库里存过的名字
都过同一套校验，未知值降级为滑动窗口并留下指标，避免「写入不校验、读到才降级」。
"""

from __future__ import annotations

from abc import ABC, abstractmethod

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.chat.compaction import (
    CompactionPolicy,
    compute_pending_overflow,
    count_pending_turns,
    should_dispatch_compaction,
)
from app.chat.history import (
    MemoryContext,
    load_recent_turns,
    parse_summary_payload,
    render_recent_window,
)
from app.config import get_settings

logger = structlog.get_logger(__name__)
settings = get_settings()

__all__ = [
    "MemoryStrategy",
    "NoMemoryStrategy",
    "SlidingWindowStrategy",
    "SummaryCompactionStrategy",
    "create_memory_strategy",
    "normalize_memory_strategy",
]

VALID_MEMORY_STRATEGIES = ("none", "sliding_window", "summary_compression")


class MemoryStrategy(ABC):
    """记忆策略：读上下文 / 保存后触发压缩"""

    @abstractmethod
    async def load(self, conversation_id: str, db: AsyncSession) -> MemoryContext:
        """加载当前会话的记忆上下文"""

    @abstractmethod
    async def save(
        self,
        conversation_id: str,
        question: str,
        answer: str,
        db: AsyncSession,
        exchange_id: int | None = None,
    ) -> None:
        """保存后触发异步增量摘要（滑出窗口的积压达到阈值才派发）。"""


class NoMemoryStrategy(MemoryStrategy):
    """无记忆 — 每轮独立，适合一次性查询"""

    async def load(self, conversation_id: str, db: AsyncSession) -> MemoryContext:
        return MemoryContext()

    async def save(
        self,
        conversation_id: str,
        question: str,
        answer: str,
        db: AsyncSession,
        exchange_id: int | None = None,
    ) -> None:
        pass  # 不保存任何历史


class SlidingWindowStrategy(MemoryStrategy):
    """滑动窗口 — 只保留最近 N 轮原文，不建摘要"""

    def __init__(self, window_size: int | None = None) -> None:
        self.window_size = window_size or settings.memory.window_size

    async def load(self, conversation_id: str, db: AsyncSession) -> MemoryContext:
        turns = await load_recent_turns(db, conversation_id, self.window_size)
        recent_transcript, answer_transcript = render_recent_window(turns)
        return MemoryContext(
            recent_turns=turns,
            recent_transcript=recent_transcript,
            answer_recent_transcript=answer_transcript,
            compression_applied=False,
        )

    async def save(
        self,
        conversation_id: str,
        question: str,
        answer: str,
        db: AsyncSession,
        exchange_id: int | None = None,
    ) -> None:
        pass  # Exchange 由 BusinessChatService 统一保存


class SummaryCompactionStrategy(MemoryStrategy):
    """摘要压缩（生产默认）：最近 window_size 轮读原文，更早历史读快照。

    读与写严格分开：load 只读快照与窗口，save 只判断是否该派发压缩任务；
    真正的合并发生在 ConversationCompactor 里，读路径永远不会等模型。
    """

    async def load(self, conversation_id: str, db: AsyncSession) -> MemoryContext:
        from app.db.models.conversation import ConversationMemory

        turns = await load_recent_turns(db, conversation_id, settings.memory.window_size)
        recent_transcript, answer_transcript = render_recent_window(turns)

        if not settings.memory.enabled:
            return MemoryContext(
                recent_turns=turns,
                recent_transcript=recent_transcript,
                answer_recent_transcript=answer_transcript,
                compression_applied=False,
            )

        result = await db.execute(
            select(ConversationMemory).where(ConversationMemory.conversation_id == conversation_id)
        )
        pointer = result.scalar_one_or_none()
        if pointer is None:
            return MemoryContext(
                recent_turns=turns,
                recent_transcript=recent_transcript,
                answer_recent_transcript=answer_transcript,
                compression_applied=False,
            )

        payload = parse_summary_payload(pointer.summary_json, conversation_id)
        long_term_summary = pointer.summary_text or ""
        return MemoryContext(
            summary_payload=payload,
            recent_turns=turns,
            long_term_summary=long_term_summary,
            recent_transcript=recent_transcript,
            answer_recent_transcript=answer_transcript,
            covered_exchange_id=pointer.covered_exchange_id or 0,
            covered_exchange_count=pointer.covered_exchange_count or 0,
            compression_count=pointer.compression_count or 0,
            compression_applied=bool(long_term_summary.strip()),
        )

    async def save(
        self,
        conversation_id: str,
        question: str,
        answer: str,
        db: AsyncSession,
        exchange_id: int | None = None,
    ) -> None:
        """按积压量决定是否派发压缩：攒够 min_overflow 轮才派，避免逐轮各跑一次模型。"""
        if not settings.memory.enabled:
            return

        from app.chat.tasks import task_compact_conversation_memory
        from app.observability.metrics import MEMORY_BACKLOG_TURNS, MEMORY_COMPACTION_TRIGGER_TOTAL

        policy = CompactionPolicy.from_settings()
        pending: int | None = None
        if db is not None:
            try:
                pending = await count_pending_turns(db, conversation_id)
            except Exception as exc:  # 计数只是成本优化，失败不能丢摘要
                logger.warning(
                    "count pending turns failed, dispatch anyway",
                    conversation_id=conversation_id,
                    error=str(exc),
                )
                pending = None

        if pending is not None:
            backlog = compute_pending_overflow(pending, policy.window_size)
            MEMORY_BACKLOG_TURNS.observe(backlog)
            if not should_dispatch_compaction(pending, policy.window_size, policy.min_overflow):
                MEMORY_COMPACTION_TRIGGER_TOTAL.labels(decision="deferred").inc()
                logger.info(
                    "memory compaction deferred",
                    conversation_id=conversation_id,
                    pending_turns=pending,
                    backlog=backlog,
                    min_overflow=policy.min_overflow,
                )
                return

        task_compact_conversation_memory.delay(conversation_id, exchange_id)
        MEMORY_COMPACTION_TRIGGER_TOTAL.labels(decision="dispatched").inc()
        logger.info(
            "memory compaction task dispatched",
            conversation_id=conversation_id,
            pending_turns=pending,
        )


def normalize_memory_strategy(name: str | None) -> str:
    """把配置名或库里存的名字归一到合法值；未知值降级为滑动窗口并打点。"""
    candidate = (name or settings.memory.strategy or "summary_compression").strip()
    if candidate in VALID_MEMORY_STRATEGIES:
        return candidate

    from app.observability.metrics import DEGRADATION_TOTAL

    DEGRADATION_TOTAL.labels(reason="invalid_memory_strategy").inc()
    logger.warning("unknown memory strategy, fallback to sliding_window", strategy=candidate)
    return "sliding_window"


def create_memory_strategy(strategy: str | None = None) -> MemoryStrategy:
    """按配置名创建策略；未知值降级为滑动窗口并留下指标。"""
    name = normalize_memory_strategy(strategy)
    if name == "none":
        return NoMemoryStrategy()
    if name == "sliding_window":
        return SlidingWindowStrategy()
    return SummaryCompactionStrategy()
