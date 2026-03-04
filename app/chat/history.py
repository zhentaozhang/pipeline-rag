"""会话历史窗口：哪些轮次进上下文，以及把摘要渲染成 Prompt 文本。

窗口内的轮次来自 exchange 原始日志（最新真相），长期摘要是更早历史的派生视图。
构建与写入摘要见 app/chat/compaction.py；本模块只读、只渲染，不写库、不调模型。
"""

from __future__ import annotations

import re

import structlog
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.chat.transcript_renderer import HistoryTurn, TranscriptRenderer, clip_text
from app.common.enums import ChatTurnStatus
from app.config import get_settings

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


class ConversationSummaryPayload(BaseModel):
    """摘要快照的结构化载体（camelCase 别名即接口字段，勿改）"""

    summary: str = ""
    conversation_goal: str = Field(default="", alias="conversationGoal")
    stable_facts: list[str] = Field(default_factory=list, alias="stableFacts")
    user_preferences: list[str] = Field(default_factory=list, alias="userPreferences")
    resolved_points: list[str] = Field(default_factory=list, alias="resolvedPoints")
    pending_questions: list[str] = Field(default_factory=list, alias="pendingQuestions")
    retrieval_hints: list[str] = Field(default_factory=list, alias="retrievalHints")

    model_config = {"populate_by_name": True}


def deduplicate_and_limit(
    values: list[str],
    *,
    max_items: int = MAX_SECTION_ITEMS,
    max_length: int = MAX_ITEM_LENGTH,
) -> list[str]:
    """有序去重 + 截断 + 数量限制"""
    seen: dict[str, None] = {}
    for value in values:
        text = clip_text(value or "", max_length)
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
            hints[clip_text(hint, max_length)] = None
        if len(hints) >= max_items:
            break
    return list(hints.keys())


def render_summary_text(
    payload: ConversationSummaryPayload, *, max_chars: int | None = None
) -> str:
    """把摘要渲染成 7 段文本；max_chars 为 None 表示不截断。

    注入前缀与快照正文共用这一个渲染器：两处各写一份会让「模型看到的」与
    「库里存的」悄悄分叉。
    """
    sections: list[str] = []

    def _section(title: str, content: str) -> None:
        if content and content.strip():
            sections.append("【" + title + "】\n" + content.strip())

    def _bullets(title: str, values: list[str]) -> None:
        if values:
            sections.append("【" + title + "】\n" + "\n".join("- " + v for v in values))

    _section("长期会话摘要", payload.summary)
    _section("会话目标", payload.conversation_goal)
    _bullets("已确认事实", payload.stable_facts)
    _bullets("用户偏好与约束", payload.user_preferences)
    _bullets("已解决问题", payload.resolved_points)
    _bullets("待跟进问题", payload.pending_questions)
    _bullets("检索提示", payload.retrieval_hints)
    text = "\n".join(sections)
    return clip_text(text, max_chars) if max_chars else text


class MemoryContext:
    """本次请求的记忆上下文：摘要快照 + 最近原文窗口"""

    def __init__(
        self,
        summary_payload: ConversationSummaryPayload | None = None,
        recent_turns: list[HistoryTurn] | None = None,
        long_term_summary: str = "",
        recent_transcript: str = "",
        answer_recent_transcript: str = "",
        covered_exchange_id: int = 0,
        covered_exchange_count: int = 0,
        compression_count: int = 0,
        compression_applied: bool = False,
    ) -> None:
        self.summary_payload = summary_payload or ConversationSummaryPayload()
        self.recent_turns = recent_turns or []
        self.long_term_summary = long_term_summary
        self.recent_transcript = recent_transcript
        self.answer_recent_transcript = answer_recent_transcript
        self.covered_exchange_id = covered_exchange_id
        self.covered_exchange_count = covered_exchange_count
        self.compression_count = compression_count
        self.compression_applied = compression_applied

    def to_prompt_text(self) -> str:
        """拼接为 Prompt 可用的结构化上下文文本（不截断，预算由调用方控）"""
        return render_summary_text(self.summary_payload)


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
