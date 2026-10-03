"""会话历史 DTO：记忆上下文、摘要快照与历史轮次。

这三者原来长在 app/chat/history.py，但编排器（orchestrator）只把它们当**只读数据**
使用——`MemoryContext` 是「摘要快照 + 最近窗口」的载体，`HistoryTurn` 是一问一答，
`ConversationSummaryPayload` 是摘要的结构化形状。把它们留在 chat 里会让 orchestrator
反向依赖 chat 的读写实现；放在 contracts 才能表达「跨层只读 DTO」这一真实关系。

渲染函数 render_summary_text 一并搬来：它是 MemoryContext 的方法实现，且不读库、
不调模型，落在这里不会把 contracts 变成业务层。
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from app.common.text import clip_with_ellipsis

__all__ = [
    "ConversationSummaryPayload",
    "HistoryTurn",
    "MemoryContext",
    "render_summary_text",
]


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


class HistoryTurn:
    """一问一答的历史轮次（渲染窗口与摘要压缩共用）"""

    __slots__ = ("question", "answer")

    def __init__(self, question: str, answer: str) -> None:
        self.question = question
        self.answer = answer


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
    return clip_with_ellipsis(text, max_chars) if max_chars else text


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
