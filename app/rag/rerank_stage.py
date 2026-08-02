"""检索重排阶段：条件重排、rank-1 保护、父块级重排。

settings 由调用方传入（不持模块级快照），依赖靠参数注入，失败一律 fail-open；
三条设计约束的缘由见 docs/engineering-notes.md「app/rag/rerank_stage.py」。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import structlog

from app.contracts import Evidence

logger = structlog.get_logger(__name__)

ScoreFn = Callable[[Evidence], "float | None"]
MarkChannelFn = Callable[[set[str], str], None]


def keep_rank1(
    first_stage: list[Evidence],
    reranked: list[Evidence],
    margin: float,
) -> list[Evidence]:
    """R2 rank-1 保护：若第一阶段首候选被重排降级、但分差在 margin 内，则恢复其榜首位置。

    依据：重排器常把高置信 rank-1 命中降级（MRR 下降），在榜首价值高于深列表覆盖时是负收益。
    仅在 rerank_rank1_guard_enabled 开启时调用，默认不改变行为。
    """
    if not first_stage or not reranked:
        return reranked
    first_id = getattr(first_stage[0], "chunk_id", None)
    if not first_id:
        return reranked
    idx = next((i for i, e in enumerate(reranked) if e.chunk_id == first_id), -1)
    if idx <= 0:
        return reranked
    top_rr = reranked[0].rerank_score or 0.0
    first_rr = reranked[idx].rerank_score or 0.0
    if first_rr >= top_rr - margin:
        reranked.insert(0, reranked.pop(idx))
    return reranked


async def rerank_children(
    query: str,
    candidates: list[Evidence],
    *,
    settings: Any,
    notes: list[str],
    sub_question_index: int,
    used_channels: set[str],
    resolve_score: ScoreFn,
    mark_channel: MarkChannelFn,
) -> list[Evidence]:
    """子块级重排：条件跳过 + 重排 + rank-1 保护，失败降级为原顺序。"""
    if not settings.rerank.enabled or len(candidates) <= 1:
        return candidates

    # R1 条件重排：首候选已是高置信（如强向量命中）时跳过重排，避免降级 rank-1。
    skip_min = getattr(settings.rag, "rerank_skip_min_similarity", 0.0) or 0.0
    if skip_min > 0:
        top = max(candidates, key=lambda e: resolve_score(e) or -1.0)
        top_score = resolve_score(top)
        if top_score is not None and top_score >= skip_min:
            notes.append(
                f"子问题{sub_question_index}首候选置信度{top_score:.3f}≥{skip_min}，已跳过重排。"
            )
            logger.info(
                "rerank_skipped_high_confidence",
                sub_question_index=sub_question_index,
                top_score=top_score,
                threshold=skip_min,
            )
            return candidates

    # 两个指标都要在 try 与 except 里用：放在 try 内部导入会让 except 分支
    # 变成 UnboundLocalError（异常发生在 import 之前时尤其如此）。
    from app.observability.metrics import DEGRADATION_TOTAL, RERANK_TOTAL

    try:
        from app.rag.reranker import Reranker

        reranked = await Reranker().rerank(query, candidates)
        RERANK_TOTAL.labels(outcome="ok").inc()
        mark_channel(used_channels, "rerank")
        if getattr(settings.rag, "rerank_rank1_guard_enabled", False):
            before_id = reranked[0].chunk_id if reranked else None
            reranked = keep_rank1(
                candidates,
                reranked,
                getattr(settings.rag, "rerank_rank1_guard_margin", 0.15) or 0.0,
            )
            if reranked and reranked[0].chunk_id != before_id:
                notes.append(f"子问题{sub_question_index}已触发 rank-1 保护。")
                logger.info("rerank_rank1_guarded", sub_question_index=sub_question_index)
        return reranked
    except Exception as e:
        logger.warning(
            "rerank failed, skipping rerank",
            sub_question_index=sub_question_index,
            error=str(e),
            exc_info=True,
        )
        # B2-4：重排是默认开启的链路，失败必须能在指标里算出来（否则
        # "重排从未生效"线上完全不可见，note 只进 debug trace）。
        RERANK_TOTAL.labels(outcome="unavailable").inc()
        DEGRADATION_TOTAL.labels(reason="rerank_unavailable").inc()
        notes.append(f"子问题{sub_question_index}重排失败，已降级跳过。")
        return candidates


async def rerank_parents(
    query: str,
    parents: list[Evidence],
    *,
    settings: Any,
    notes: list[str],
    sub_question_index: int,
) -> list[Evidence]:
    """对父块按"最终喂给 LLM 的文本"重排一次（实验开关，默认关）。

    只重排前 top_n 个父块，其余保持原序追加，避免为长尾多花一次 API 成本。
    失败时保留原顺序（fail-open），不影响主链路。
    """
    if not getattr(settings.rag, "parent_rerank_enabled", False):
        return parents
    if not settings.rerank.enabled or not parents:
        return parents

    top_n = int(getattr(settings.rag, "parent_rerank_top_n", 20) or 20)
    max_chars = int(getattr(settings.rag, "parent_rerank_max_chars", 2000) or 2000)
    head, tail = parents[:top_n], parents[top_n:]
    probes = [
        e.model_copy(update={"title": "", "content": (e.content or "")[:max_chars]}) for e in head
    ]
    try:
        from app.rag.reranker import Reranker

        scored = await Reranker().rerank(query, probes)
        score_by_key = {str(e.chunk_id or (e.content or "")[:64]): e.rerank_score for e in scored}
        blend = float(getattr(settings.rag, "parent_rerank_blend", 1.0) or 0.0)
        blended: dict[str, float] = {}
        for e in head:
            key = str(e.chunk_id or (e.content or "")[:64])
            parent_score = score_by_key.get(key) or 0.0
            child_score = float(getattr(e, "rerank_score", 0.0) or 0.0)
            blended[key] = blend * parent_score + (1.0 - blend) * child_score
        result = sorted(
            (
                e.model_copy(
                    update={"rerank_score": blended[str(e.chunk_id or (e.content or "")[:64])]}
                )
                for e in head
            ),
            key=lambda e: -(e.rerank_score or 0.0),
        )
        notes.append(
            f"子问题{sub_question_index}已做父块级重排：{len(result)} 条（top_n={top_n}）。"
        )
        logger.info(
            "parent_rerank_applied",
            sub_question_index=sub_question_index,
            scored=len(result),
        )
        return result + tail
    except Exception as e:  # 重排失败必须降级而非中断检索
        notes.append(f"子问题{sub_question_index}父块重排失败，保留原顺序：{str(e)[:60]}")
        logger.warning("parent_rerank_failed", error=str(e), exc_info=True)
        return parents
