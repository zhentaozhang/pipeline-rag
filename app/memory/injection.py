"""用户事实记忆注入：只对 RETRIEVAL / REACT_AGENT 注入，失败降级不中断。

三个约束：
1. 注入有硬预算（inject_max_tokens），按检索距离从近到远截断，绝不把整本账塞进 prompt；
2. prompt 里先给一行索引（账上有多少条、涉及哪些类目），素材按需再取；
3. 用户问「我之前说的」而账上为空时必须显式声明未记录，不许让模型自己编。

细节见 docs/engineering-notes.md「app/memory/injection.py」。
"""

from __future__ import annotations

from typing import Any

import structlog

from app.common.enums import ExecutionMode
from app.common.tokens import estimate_cjk_tokens

logger = structlog.get_logger(__name__)

__all__ = ["fit_memory_budget", "inject_user_memory", "looks_like_memory_question"]

_INJECTABLE_MODES = (ExecutionMode.RETRIEVAL, ExecutionMode.REACT_AGENT)

# 命中任一标记即视为「用户在追问自己之前说过的信息」——账上为空时要有拒答出口
_MEMORY_SEEKING_MARKERS = (
    "我之前说",
    "我之前提",
    "我上次说",
    "还记得",
    "我的偏好",
    "我的习惯",
    "我的项目",
    "我的情况",
    "我的背景",
    "我是做什么",
    "my preference",
    "do you remember",
)

# 每条事实在 prompt 里占 "- " 前缀 + 一个换行，预算里先扣掉
_PER_FACT_OVERHEAD = 2


def looks_like_memory_question(question: str) -> bool:
    """问题是否在追问关于用户的既有信息（用于决定要不要给拒答出口）。"""
    text = (question or "").strip().lower()
    if not text:
        return False
    return any(marker in text for marker in _MEMORY_SEEKING_MARKERS)


def fit_memory_budget(facts: list[str], max_tokens: int) -> list[str]:
    """按距离顺序贪心装填，装不下的从尾部整体丢弃（保近不保远）。"""
    if max_tokens <= 0:
        return []
    kept: list[str] = []
    used = 0
    for fact in facts:
        cost = estimate_cjk_tokens(fact) + _PER_FACT_OVERHEAD
        if used + cost > max_tokens:
            break
        kept.append(fact)
        used += cost
    return kept


async def inject_user_memory(
    *,
    plan: Any,
    question: str,
    conversation_id: str,
    task: Any,
    settings: Any,
) -> int:
    """把预算内的相关事实写进 plan，返回注入条数。

    只写 plan 的记忆字段，不改 plan.mode —— 调用方紧接着要用 mode 分派执行器，
    任何模式改写都会让分派错位。
    """
    if not settings.fact_memory.enabled or plan.mode not in _INJECTABLE_MODES:
        return 0
    try:
        from app.infra.embedding import get_embedding_provider
        from app.memory.facts import FactMemoryStore

        query_text = question or plan.original_question or ""
        user_key = getattr(task, "user_key", None)
        vectors = await get_embedding_provider().embed_batch([query_text])
        if not vectors:
            return 0
        store = FactMemoryStore()
        facts = await store.retrieve(
            conversation_id,
            vectors[0],
            settings.fact_memory.retrieval_top_k,
            user_key=user_key,
        )
        facts = fit_memory_budget(facts, settings.fact_memory.inject_max_tokens)
        plan.user_memory_context = facts
        plan.user_memory_index = await _index_line(store, conversation_id, user_key)
        # 账上为空且用户在追问自己的信息：给模型一个明确的拒答出口
        plan.user_memory_abstention = not facts and looks_like_memory_question(query_text)
        _record_tokens(facts)
        logger.debug(
            "user memory injected",
            conversation_id=conversation_id,
            mode=plan.mode,
            count=len(facts),
            abstention=plan.user_memory_abstention,
        )
        return len(facts)
    except Exception as e:
        logger.warning("user memory retrieve failed", error=str(e), exc_info=True)
        return 0


async def _index_line(store: Any, conversation_id: str, user_key: str | None) -> str:
    """索引行；取不到就返回空串（缺索引不影响主回答）。"""
    index_fn = getattr(store, "index_summary", None)
    if index_fn is None:
        return ""
    try:
        return str(await index_fn(conversation_id, user_key=user_key) or "")
    except Exception as e:  # 索引是锦上添花，失败只记日志
        logger.warning("user memory index failed", error=str(e), exc_info=True)
        return ""


def _record_tokens(facts: list[str]) -> None:
    try:
        from app.observability.metrics import MEMORY_INJECT_TOKENS

        MEMORY_INJECT_TOKENS.observe(sum(estimate_cjk_tokens(f) for f in facts))
    except Exception:  # 指标后端不可用时静默跳过
        pass
