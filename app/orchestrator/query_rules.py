"""查询改写的纯规则层（无 IO、无 settings 快照、无 LLM）。

阈值由调用方传入；query_rewriter 继续 re-export 这些名字，既有 import 不变。
缘由见 docs/engineering-notes.md「app/orchestrator/query_rules.py」。
"""

from __future__ import annotations

import re

# ── multi-question detection patterns ──────────────────────────────────
_MULTI_QUESTION_DELIMITERS = {"；", ";"}
_NUMBERED_MULTI_PATTERN = r"(^|\s)(\d+[)\.、]|[A-Za-z][)])"


def _looks_like_explicit_multi_question(question: str) -> bool:
    normalized = (question or "").strip()
    if not normalized:
        return False
    question_mark_count = normalized.count("?") + normalized.count("？")
    if question_mark_count >= 2:
        return True
    if any(d in normalized for d in _MULTI_QUESTION_DELIMITERS):
        return True
    lines = [line.strip() for line in normalized.split("\n") if line.strip()]
    if len(lines) >= 2:
        return True

    if re.search(_NUMBERED_MULTI_PATTERN, normalized):
        return True
    return "分别" in normalized


# 条件型/多约束复合问题触发词（P2 多跳拆分，保守触发）
def _has_follow_up_reference(question: str) -> bool:
    if not question:
        return False
    return bool(_FOLLOW_UP_REFERENCE_PATTERN.search(question))


def _needs_rewrite(question: str, history_summary: str) -> bool:
    history = (history_summary or "").strip()
    if not history:
        return len(question) < 8 or _looks_like_explicit_multi_question(question)
    return (
        len(question) < 18
        or _looks_like_explicit_multi_question(question)
        or _has_follow_up_reference(question)
    )


def _rule_based_split(question: str, max_count: int = 4) -> list[str]:
    result = [s.strip() for s in re.split(r"[?？；;\n]+", question) if s.strip()]
    result = list(dict.fromkeys(result))  # dedup keep order
    if not result:
        return [question]
    return result[:max_count]


# ── AnswerHistoryContext follow-up hints ─────────────────────────────────
_FOLLOW_UP_HINTS = {
    "刚才",
    "上面",
    "前面",
    "前文",
    "上一条",
    "上一个",
    "上一轮",
    "这个",
    "那个",
    "这条",
    "那条",
    "继续",
    "展开",
    "补充",
    "详细",
    "细说",
    "进一步",
    "为什么",
    "怎么做",
    "怎么理解",
    "还有呢",
}

_FOLLOW_UP_ORDINAL_PATTERN = r"第\s*[0-9一二三四五六七八九十百]+\s*(条|点|项)"

# 长问题里的回指信号：只认"显式指向前文"的词，不含"这个/那个/它"这类高频词，
# 否则任何长问题都会被判成追问。短问题的追问判定走 _FOLLOW_UP_HINTS。
_FOLLOW_UP_REFERENCE_PATTERN = re.compile(r"刚才|上面|前面|前文|上述|前述|上一条|上一轮|这条|那条")


def _looks_like_follow_up_question(normalized_question: str, has_recent_context: bool) -> bool:
    if not has_recent_context or not normalized_question:
        return False
    if any(h in normalized_question for h in _FOLLOW_UP_HINTS):
        return True

    if re.search(_FOLLOW_UP_ORDINAL_PATTERN, normalized_question):
        return True
    if len(normalized_question) <= 12:
        return True
    return len(normalized_question) <= 18 and (
        normalized_question.endswith("呢") or normalized_question.endswith("吗")
    )


def _extract_recent_user_questions(answer_recent_transcript: str) -> str:
    normalized = (answer_recent_transcript or "").strip()
    normalized = re.sub(r"^【最近相关对话】\s*", "", normalized)
    normalized = re.sub(r"^最近相关对话：\s*", "", normalized)
    lines = []
    for line in normalized.split("\n"):
        trimmed = line.strip()
        if trimmed.startswith("用户："):
            lines.append(trimmed)
    return "\n".join(lines).strip()


def _extract_recent_dialogue(answer_recent_transcript: str) -> str:
    """抽取答案侧历史的完整对话行（用户问句 + 助手结论摘要）。

    注入侧用它，判定「有没有历史」仍走 _extract_recent_user_questions：
    否则只有助手行时会被误判成「有历史可承接」。
    """
    normalized = (answer_recent_transcript or "").strip()
    normalized = re.sub(r"^【最近相关对话】\s*", "", normalized)
    normalized = re.sub(r"^最近相关对话：\s*", "", normalized)
    lines = []
    for line in normalized.split("\n"):
        trimmed = line.strip()
        if trimmed.startswith(("用户：", "助手")):
            lines.append(trimmed)
    return "\n".join(lines).strip()


__all__ = [
    "_FOLLOW_UP_HINTS",
    "_FOLLOW_UP_ORDINAL_PATTERN",
    "_FOLLOW_UP_REFERENCE_PATTERN",
    "_MULTI_QUESTION_DELIMITERS",
    "_NUMBERED_MULTI_PATTERN",
    "_extract_recent_dialogue",
    "_extract_recent_user_questions",
    "_has_follow_up_reference",
    "_looks_like_explicit_multi_question",
    "_looks_like_follow_up_question",
    "_needs_rewrite",
    "_rule_based_split",
]
