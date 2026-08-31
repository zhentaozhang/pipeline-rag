"""子问题检索管道的纯计算段：通道结果融合与证据留痕汇总。

settings 由调用时刻传入，不持模块级快照；拆分判据见
docs/engineering-notes.md「app/rag/retrieve_stage.py」。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import structlog

from app.config.access import cfg
from app.contracts import Evidence
from app.observability.enums import SpanKind, SpanStatus
from app.observability.models import SpanContext
from app.observability.tracer import new_span_id
from app.rag.engine_types import RetrievalChannelResult
from app.rag.fusion import calibrated_fusion, rrf_fusion

logger = structlog.get_logger(__name__)

# 查询画像的通道偏置：精确标识型靠词法精确命中，概念型靠语义泛化。
_EXACT_ID_KEYWORD_BIAS = 1.6
_CONCEPT_VECTOR_BIAS = 1.6


def fuse_channels(
    vector_accepted: list[Evidence],
    keyword_accepted: list[Evidence],
    question: str,
    *,
    settings: Any,
    profile: Any | None = None,
) -> list[Evidence]:
    """融合两路通道结果，按 candidate_top_k 截断。

    精确标识型查询走通道内 min-max 归一后的加权分：RRF 只看位次，会把
    "条款号精确命中"的强度压平。其余查询仍走 RRF——它们的分数分布没有可比性。
    """
    vec_weight = getattr(settings.rag, "rrf_vector_weight", 1.0)
    kw_weight = getattr(settings.rag, "rrf_keyword_weight", 1.0)
    # 精确标识型偏关键词、概念型偏向量：两类查询的可信通道不同。
    if profile is not None:
        if profile.kind == "exact_id":
            kw_weight *= _EXACT_ID_KEYWORD_BIAS
        else:
            vec_weight *= _CONCEPT_VECTOR_BIAS

    use_calibrated = profile is not None and getattr(profile, "kind", "") == "exact_id"
    if use_calibrated:
        merged = calibrated_fusion(
            vector_accepted,
            keyword_accepted,
            vector_weight=vec_weight,
            keyword_weight=kw_weight,
        )
    else:
        merged = rrf_fusion(
            vector_accepted,
            keyword_accepted,
            k=cfg(settings, "rag", "rrf_k"),
            vector_weight=vec_weight,
            keyword_weight=kw_weight,
        )
    return merged[: settings.rag.candidate_top_k]


# 决策链阶段顺序：候选只会沿这条链向前走，第一次缺席即淘汰点。
_DECISION_STAGES = (
    "recalled",
    "accepted",
    "fused",
    "reranked",
    "reranked_filtered",
    "parent",
    "final",
)


def _rank_map(documents: list[Evidence]) -> dict[str, int]:
    return {str(d.chunk_id): rank for rank, d in enumerate(documents, start=1) if d.chunk_id}


def build_decision_chain(
    *,
    final_docs: list[Evidence],
    raw_results: list[RetrievalChannelResult],
    vector_accepted: list[Evidence],
    keyword_accepted: list[Evidence],
    merged: list[Evidence],
    reranked: list[Evidence],
    reranked_filtered: list[Evidence],
    parent_candidates: list[Evidence],
) -> list[dict[str, Any]]:
    """把每条候选的完整生命周期压成一条记录，回答"它死在哪一步"。

    常开。体积远小于同级的 stage_candidates（后者存的是正文），是检索唯一的
    可回放证据。
    """
    recalled: list[Evidence] = []
    for result in raw_results:
        recalled.extend(result.documents)

    stage_lists: dict[str, list[Evidence]] = {
        "recalled": recalled,
        "accepted": list(vector_accepted) + list(keyword_accepted),
        "fused": merged,
        "reranked": reranked,
        "reranked_filtered": reranked_filtered,
        "parent": parent_candidates,
        "final": final_docs,
    }
    ranks = {stage: _rank_map(docs) for stage, docs in stage_lists.items()}

    # 分数按通道各自取：融合后的副本只保留了一个通道的 original_score，
    # 直接读它会把向量分错记成关键词分。
    channel_scores: dict[str, dict[str, float]] = {"vector": {}, "keyword": {}}
    for result in raw_results:
        bucket = channel_scores.get(result.channel_name)
        if bucket is None:
            continue
        for ev in result.documents:
            bucket[str(ev.chunk_id)] = float(
                getattr(ev, "original_score", 0.0) or getattr(ev, "score", 0.0) or 0.0
            )

    # 其余字段（rerank_score / final_rank）以链路上最靠后的副本为准。
    evidence_map: dict[str, Evidence] = {}
    for stage in _DECISION_STAGES:
        for ev in stage_lists[stage]:
            evidence_map[str(ev.chunk_id)] = ev

    chain: list[dict[str, Any]] = []
    for chunk_id, ev in evidence_map.items():
        present = {
            stage: ranks[stage][chunk_id] for stage in _DECISION_STAGES if chunk_id in ranks[stage]
        }
        if not present:
            continue
        last_stage = max(present, key=_DECISION_STAGES.index)
        drop_stage = (
            None
            if last_stage == "final"
            else _DECISION_STAGES[_DECISION_STAGES.index(last_stage) + 1]
        )

        record: dict[str, Any] = {"chunk_id": chunk_id, "ranks": present}
        if drop_stage:
            record["drop_stage"] = drop_stage
        if channel_scores["vector"].get(chunk_id):
            record["vector_score"] = round(channel_scores["vector"][chunk_id], 4)
        if channel_scores["keyword"].get(chunk_id):
            record["keyword_score"] = round(channel_scores["keyword"][chunk_id], 4)
        rerank_score = getattr(ev, "rerank_score", 0.0) or 0.0
        if rerank_score:
            record["rerank_score"] = round(float(rerank_score), 4)
        if ev.final_rank:
            record["final_rank"] = ev.final_rank
        chain.append(record)

    chain.sort(key=lambda item: item["ranks"].get("final") or item["ranks"].get("fused") or 10**6)
    return chain


def summarize_stages(
    *,
    final_docs: list[Evidence],
    raw_results: list[RetrievalChannelResult],
    vector_accepted: list[Evidence],
    keyword_accepted: list[Evidence],
    merged: list[Evidence],
    reranked: list[Evidence],
    reranked_filtered: list[Evidence],
    parent_candidates: list[Evidence],
    profile: Any | None = None,
) -> dict[str, Any]:
    """汇总 `channel_trace` 与逐步候选（stage_candidates），供留痕与评估脚本使用。"""
    recalled = {r.channel_name: len(r.documents) for r in raw_results}
    channel_trace: dict[str, Any] = {
        "vector_recalled": recalled.get("vector", 0),
        "keyword_recalled": recalled.get("keyword", 0),
        "vector_accepted": len(vector_accepted),
        "keyword_accepted": len(keyword_accepted),
        "fused": len(merged),
        "reranked": len(reranked),
        "parent": len(parent_candidates),
    }
    stage_candidates = {
        "vector": [d.content for d in vector_accepted if d.content],
        "keyword": [d.content for d in keyword_accepted if d.content],
        "fused": [d.content for d in merged if d.content],
        "reranked": [d.content for d in reranked_filtered if d.content],
        "parent": [d.content for d in parent_candidates if d.content],
        "final": [d.content for d in final_docs if d.content],
    }
    channel_trace["stage_candidates"] = stage_candidates

    if profile is not None and hasattr(profile, "as_trace"):
        channel_trace["query_profile"] = profile.as_trace()

    channel_trace["decision_chain"] = build_decision_chain(
        final_docs=final_docs,
        raw_results=raw_results,
        vector_accepted=vector_accepted,
        keyword_accepted=keyword_accepted,
        merged=merged,
        reranked=reranked,
        reranked_filtered=reranked_filtered,
        parent_candidates=parent_candidates,
    )
    return channel_trace


def channel_spans(
    raw_results: list[RetrievalChannelResult],
    *,
    trace_id: str,
    parent_span_id: str | None,
) -> list[SpanContext]:
    """把各通道的预录制耗时转成 CHANNEL 类 span（不产生新请求，纯换算）。"""
    spans: list[SpanContext] = []
    for r in raw_results:
        ended_at = datetime.now(UTC)
        spans.append(
            SpanContext(
                span_id=new_span_id(),
                trace_id=trace_id,
                parent_span_id=parent_span_id,
                kind=SpanKind.CHANNEL,
                name=f"{r.channel_name}_channel",
                status=SpanStatus.ERROR if r.error_message else SpanStatus.OK,
                started_at=ended_at - timedelta(milliseconds=r.duration_ms),
                ended_at=ended_at,
                duration_ms=r.duration_ms,
                metadata={
                    "recalled": r.recalled_count,
                    "accepted": r.accepted_count,
                    "avg_score": r.avg_score,
                },
            )
        )
    return spans
