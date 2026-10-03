"""
TranscriptRenderer — 对话历史文本格式化工具
"""

import structlog

from app.common.text import (
    clip_tail_with_ellipsis,
    clip_with_ellipsis,
)
from app.config import get_settings
from app.contracts.history import HistoryTurn

logger = structlog.get_logger(__name__)
settings = get_settings()

# ── Local constants (mirrored from memory.py to avoid circular import) ──
_MAX_QUESTION_LENGTH = 160
_MAX_ANSWER_LENGTH = 320
# 答案侧历史只带最近若干轮的助手结论，不是全文：追问时模型需要知道
# 「上一轮问了什么、答了什么」，但答案正文应由检索证据提供。
_ANSWER_CONCLUSION_TURNS = 2
_ANSWER_CONCLUSION_LENGTH = 120
MAX_QUESTION_LENGTH = _MAX_QUESTION_LENGTH
MAX_ANSWER_LENGTH = _MAX_ANSWER_LENGTH

# 渲染侧截断 = 文本原语 + 「预算装不下时仍留省略号」这一条差异；
# 两个别名保留在此，历史调用点（compaction）按旧名引用。
clip_text = clip_with_ellipsis
clip_recent_transcript = clip_tail_with_ellipsis

__all__ = [
    "HistoryTurn",
    "TranscriptRenderer",
    "clip_recent_transcript",
    "clip_text",
]


class TranscriptRenderer:
    """对话历史渲染器，负责将结构化对话数据格式化为 Prompt 文本。"""

    @staticmethod
    def render_recent_transcript(turns: list[HistoryTurn]) -> str:
        if not turns:
            return ""
        builder = ["【最近对话原文】"]
        for t in turns:
            if t.question:
                builder.append("用户：" + clip_text(t.question, _MAX_QUESTION_LENGTH))
            if t.answer:
                builder.append("助手：" + clip_text(t.answer, _MAX_ANSWER_LENGTH))
        max_chars = settings.memory.max_window_chars or 2200
        return clip_recent_transcript("\n".join(builder), max_chars)

    @staticmethod
    def render_answer_recent_transcript(turns: list[HistoryTurn]) -> str:
        """答案侧历史：用户问句 + 最近若干轮的助手结论摘要。

        只给问句时，追问场景下模型知道上一轮问了什么、却不知道答了什么，
        只能重新检索或凭印象编；补上结论摘要后承接判断有据可依。
        """
        if not turns:
            return ""
        builder = ["【最近相关对话】"]
        conclusion_from = max(0, len(turns) - _ANSWER_CONCLUSION_TURNS)
        for index, t in enumerate(turns):
            if t.question:
                builder.append("用户：" + clip_text(t.question, _MAX_QUESTION_LENGTH))
            if index >= conclusion_from and t.answer:
                builder.append(
                    "助手（结论摘要）：" + clip_text(t.answer, _ANSWER_CONCLUSION_LENGTH)
                )
        max_chars = settings.rag.answer_history_max_chars or 1000
        return clip_recent_transcript("\n".join(builder), max_chars)

    @staticmethod
    def render_compression_transcript(batch: list) -> str:
        builder = []
        for exchange in batch:
            if exchange.question:
                builder.append("用户：" + clip_text(exchange.question, _MAX_QUESTION_LENGTH))
            if exchange.answer:
                builder.append("助手：" + clip_text(exchange.answer, _MAX_ANSWER_LENGTH))
        return "\n".join(builder)

    @staticmethod
    def assemble_history(long_term_summary: str, recent_transcript: str) -> str:
        parts = [p for p in (long_term_summary, recent_transcript) if p and p.strip()]
        return "\n\n".join(parts)
