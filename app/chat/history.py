"""会话历史窗口：哪些轮次进上下文，以及把摘要渲染成 Prompt 文本。

窗口内的轮次来自 exchange 原始日志（最新真相），长期摘要是更早历史的派生视图。
构建与写入摘要见 app/chat/compaction.py；本模块只读、只渲染，不写库、不调模型。

三个 DTO（MemoryContext / HistoryTurn / ConversationSummaryPayload）与它们的渲染器
在 app/contracts/history.py —— orchestrator 只读它们，不应该为此依赖 chat 的读写实现。
本模块按原名字 re-export，chat 内部与历史调用点无需改动。
"""

from __future__ import annotations

import re

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.chat.transcript_renderer import TranscriptRenderer
from app.common.enums import ChatTurnStatus
from app.common.text import clip_with_ellipsis
from app.config import get_settings
from app.contracts.history import (
    ConversationSummaryPayload,
    HistoryTurn,
    MemoryContext,
    render_summary_text,
)

logger = structlog.get_logger(__name__)
settings = get_settings()

__all__ = [
    "MAX_GOAL_LENGTH",
    "MAX_ITEM_LENGTH",
    "MAX_SECTION_ITEMS",
    "ConversationSummaryPayload",
    "HistoryTurn",
    "MemoryContext",
    "deduplicate_and_limit",
    "extract_retrieval_hints",
    "load_recent_turns",
    "render_recent_window",
    "parse_summary_payload",
    "render_summary_text",
]

MAX_SECTION_ITEMS = settings.memory.max_section_items
MAX_ITEM_LENGTH = settings.memory.max_item_length
MAX_GOAL_LENGTH = 120

RETRIEVAL_HINT_PATTERN = re.compile(r"[a-zA-Z0-9._-]{2,}|[\u4e00-\u9fff]{2,12}")
NOISE_HINT_WORDS = {
    "请问",
    "帮我",
    "一下",
    "如何",
    "怎么",
    "什么",
    "哪个",
    "这个",
    "那个",
    "可以",
    "需要",
}


def deduplicate_and_limit(
    values: list[str],
    *,
    max_items: int = MAX_SECTION_ITEMS,
    max_length: int = MAX_ITEM_LENGTH,
) -> list[str]:
    """有序去重 + 截断 + 数量限制"""
    seen: dict[str, None] = {}
    for value in values:
        text = clip_with_ellipsis(value or "", max_length)
        if text and text not in seen:
            seen[text] = None
        if len(seen) >= max_items:
            break
    return list(seen.keys())


def extract_retrieval_hints(
    question: str,
    *,
    max_items: int = MAX_SECTION_ITEMS,
    max_length: int = MAX_ITEM_LENGTH,
) -> list[str]:
    """从提问中提取检索提示词"""
    if not question or not question.strip():
        return []
    hints: dict[str, None] = {}
    for m in RETRIEVAL_HINT_PATTERN.finditer(question):
        hint = m.group().strip()
        if len(hint) >= 2 and hint not in NOISE_HINT_WORDS:
            hints[clip_with_ellipsis(hint, max_length)] = None
        if len(hints) >= max_items:
            break
    return list(hints.keys())


async def load_recent_turns(
    db: AsyncSession, conversation_id: str, window_size: int
) -> list[HistoryTurn]:
    """读最近 window_size 轮可渲染的原文。

    先按窗口 3 倍取，再倒序裁到 window_size：并发中的轮次（RUNNING）会被过滤，
    多取几轮才能保证窗口装满。
    """
    from sqlalchemy import desc, select

    from app.db.models.conversation import ConversationExchange

    fetch_limit = max(window_size * 3, window_size + 4)
    result = await db.execute(
        select(ConversationExchange)
        .where(ConversationExchange.conversation_id == conversation_id)
        .order_by(desc(ConversationExchange.id))
        .limit(fetch_limit)
    )
    exchanges = list(reversed(result.scalars().all()))
    renderable = [
        e
        for e in exchanges
        if e
        and e.turn_status is not None
        and e.turn_status != ChatTurnStatus.RUNNING
        and (e.question or e.answer)
    ]
    return [HistoryTurn(e.question, e.answer or "") for e in renderable[-window_size:]]


def render_recent_window(turns: list[HistoryTurn]) -> tuple[str, str]:
    """渲染窗口的两份文本：对话原文 + 答案侧结论摘要。"""
    return (
        TranscriptRenderer.render_recent_transcript(turns),
        TranscriptRenderer.render_answer_recent_transcript(turns),
    )


def parse_summary_payload(raw: str | None, conversation_id: str) -> ConversationSummaryPayload:
    """解析库里的摘要 JSON；旧格式退化为纯文本摘要，读路径不抛。"""
    if not raw:
        return ConversationSummaryPayload()
    try:
        return ConversationSummaryPayload.model_validate_json(raw)
    except Exception as exc:  # 历史行可能是旧格式，退化成纯文本摘要
        logger.warning(
            "failed to parse summary snapshot, fallback to text",
            conversation_id=conversation_id,
            error=str(exc),
        )
        return ConversationSummaryPayload(summary=raw)
