"""纠错检索与迭代多跳的证据合并 / 充分性判定 / 下一跳查询。

收参数、不持状态；引擎侧保留同名薄方法。缘由见
docs/engineering-notes.md「app/rag/retrieve_stage.py」。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import structlog

from app.contracts import Evidence, SubQuestionEvidence
from app.rag.engine_types import RagRetrievalContext

logger = structlog.get_logger(__name__)


async def evidence_is_sufficient(
    question: str, context: RagRetrievalContext, *, settings: Any
) -> bool:
    """判定检索证据是否足以回答问题（JEV Noul 语义充分性）。

    规则：空证据一定不足。JEV 关闭/异常时退化为"非空即充分"（保持原行为，绝不误触发纠错）。
    """
    if context.is_empty:
        return False

    evidence_texts = [
        ev.content[:400]
        for se in context.sub_question_evidence_list
        for ev in se.evidences
        if ev.content
    ]
    if not evidence_texts:
        return False

    from app.infra.jev_client import jev_decide

    def _parse(answers: dict) -> bool:
        res = answers.get("sufficient")
        if not isinstance(res, dict) or "noul" not in res:
            raise ValueError("JEV response missing sufficient evaluation")
        return float(res["noul"]) >= 0.5

    result = await jev_decide(
        "evidence_sufficiency_enabled",
        state=f"问题：{question}\n\n检索到的证据片段：\n" + "\n---\n".join(evidence_texts[:6]),
        questions={
            "sufficient": {
                "type": "noul",
                "instructions": "上述检索到的证据是否足以直接、完整地回答问题（无需再检索）？",
            }
        },
        parse=_parse,
        log_context="JEV 证据充分性判定",
    )
    if result is None:
        # JEV 关闭/异常 → 未知。保守口径：行为仍按"充分"处理（绝不误触发纠错），
        # 但必须留痕——否则"纠错检索从未执行"在报告里完全不可见。
        from app.observability.metrics import DEGRADATION_TOTAL

        DEGRADATION_TOTAL.labels(reason="evidence_sufficiency_unknown").inc()
        context.retrieval_notes.append(
            "证据充分性无法判定（JEV 未启用或不可用），本轮按充分处理、跳过纠错检索。"
        )
        logger.info("evidence_sufficiency_unknown", question=question[:50])
        return True
    return result


def merge_evidence_lists(
    previous: RagRetrievalContext, fresh: RagRetrievalContext
) -> list[Evidence]:
    """按 chunk_id 与新一轮证据求并集，分数取 max（顺序稳定）。"""
    merged: dict[str, Evidence] = {}
    for source in (previous, fresh):
        for se in source.sub_question_evidence_list:
            for ev in se.evidences:
                key = ev.chunk_id or (ev.content or "")[:64]
                existing = merged.get(key)
                if existing is None:
                    merged[key] = ev
                    continue
                existing.score = max(existing.score or 0.0, ev.score or 0.0)
                existing.rerank_score = max(
                    getattr(existing, "rerank_score", 0.0) or 0.0,
                    getattr(ev, "rerank_score", 0.0) or 0.0,
                )
    return sorted(
        merged.values(),
        key=lambda e: ((getattr(e, "rerank_score", 0.0) or 0.0), (e.score or 0.0)),
        reverse=True,
    )


def merge_corrective_context(
    previous: RagRetrievalContext,
    fresh: RagRetrievalContext,
    *,
    assign_reference_ids: Callable[[list[SubQuestionEvidence]], None],
) -> RagRetrievalContext:
    """把纠错重查的新证据并回上一轮上下文，避免"重查即丢弃已召回片段"。"""
    merged = merge_evidence_lists(previous, fresh)
    if not merged:
        return fresh
    first = fresh.sub_question_evidence_list[0] if fresh.sub_question_evidence_list else None
    if first is None:
        return fresh
    fresh.sub_question_evidence_list = [
        SubQuestionEvidence(
            sub_question=first.sub_question,
            evidences=merged,
            channel_trace=first.channel_trace,
            fused_candidate_count=first.fused_candidate_count,
            parent_candidate_count=first.parent_candidate_count,
            reranked_candidate_count=first.reranked_candidate_count,
        )
    ]
    assign_reference_ids(fresh.sub_question_evidence_list)
    fresh.retrieval_notes.append(f"纠错重查结果已与上一轮证据合并：去重后 {len(merged)} 条。")
    return fresh
