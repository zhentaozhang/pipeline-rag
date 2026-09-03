"""RAG 证据闸门与重排过滤（从 engine.py 拆出）。

把 `_apply_evidence_gate` / `_apply_rerank_filter` / `_apply_rerank_filter_and_topk`
/ `_resolve_score` / `_build_unique_key` 等纯函数式方法抽成 mixin，让
`RagRetrievalEngine` 主体只保留编排逻辑，1164 行的单类收敛到编排层。
"""

from __future__ import annotations

from typing import Any

import structlog

from app.contracts import Evidence
from app.rag.engine_types import RetrievalChannelResult

logger = structlog.get_logger(__name__)


def _resolve_settings(owner: Any) -> Any:
    """取 settings：优先实例缓存（engine.__init__ 注入），保证 monkeypatch engine.settings 生效。"""
    cached = getattr(owner, "_settings", None)
    if cached is not None:
        return cached
    from app.config import get_settings

    return get_settings()


class EvidenceGateMixin:
    """证据闸门 + 重排过滤 + 得分解析的 mixin，方法均不依赖实例状态。"""

    @staticmethod
    def _resolve_score(evidence: Evidence) -> float | None:
        """解析得分：优先 original_score，其次 score；null-safe。"""
        if evidence.original_score is not None:
            return evidence.original_score
        if evidence.score is not None:
            return evidence.score
        return None

    def _apply_evidence_gate(self, result: RetrievalChannelResult) -> RetrievalChannelResult:
        """证据闸门过滤：各通道独立门限判定，杜绝向量阈值污染关键词通道。"""
        if not result.documents:
            return result

        doc_scores = [(e, self._resolve_score(e)) for e in result.documents]

        if result.channel_name == "vector":
            # 默认绝对阈值；vector_relative_ratio>0 时改用相对阈值 top_score*ratio（对齐关键词通道语义）
            rel = getattr(_resolve_settings(self).rag, "vector_relative_ratio", 0.0) or 0.0
            top_raw = max((s for _, s in doc_scores if s is not None), default=None)
            threshold = (
                top_raw * rel
                if (rel > 0 and top_raw is not None)
                else _resolve_settings(self).rag.min_vector_similarity
            )
            filtered: list[Evidence] = []
            for e, score in doc_scores:
                if score is not None and score >= threshold:
                    e.gate_passed = True
                    filtered.append(e)
                else:
                    e.gate_passed = False
            # 软近邻兜底：全部低于阈值时，若 top-1 落在 near_miss 比例内，予以保底保留
            near_miss = getattr(_resolve_settings(self).rag, "vector_near_miss_ratio", 0.85)
            if not filtered and doc_scores:
                top_e, top_s = max(doc_scores, key=lambda x: x[1] if x[1] is not None else -1.0)
                if top_s is not None and top_s >= threshold * near_miss:
                    top_e.gate_passed = True
                    filtered.append(top_e)
                    logger.info(
                        "vector_gate_near_miss_fallback",
                        top_score=top_s,
                        min_threshold=threshold,
                    )
            return RetrievalChannelResult(channel_name=result.channel_name, documents=filtered)

        if result.channel_name == "keyword":
            valid_scores = [score for _, score in doc_scores if score is not None]
            top_score = max(valid_scores, default=None)
            if top_score is None or top_score <= 0:
                return result
            floor = top_score * max(0.0, _resolve_settings(self).rag.keyword_score_ratio)
            filtered = []
            for e, score in doc_scores:
                if score is not None and score >= floor:
                    e.gate_passed = True
                    filtered.append(e)
                else:
                    e.gate_passed = False
            return RetrievalChannelResult(channel_name=result.channel_name, documents=filtered)

        for e, score in doc_scores:
            if score is None:
                e.gate_passed = False

        return result

    def _apply_rerank_filter(self, docs: list[Evidence]) -> list[Evidence]:
        scored = [e for e in docs if e.rerank_score is not None]
        if not scored:
            return docs
        abs_min = getattr(_resolve_settings(self).rag, "rerank_min_score", 0.0) or 0.0
        ratio = getattr(_resolve_settings(self).rag, "rerank_relative_ratio", 0.0) or 0.0
        top_score = max((e.rerank_score or 0.0) for e in scored)
        # 相对阈值：当 ratio > 0 时按相对最高分动态放行（加 0.02 底线滤纯负噪点），
        # 彻底避免整体低分区间（如 0.15~0.25）被 0.35 绝对下限一刀切；未配 ratio 时使用绝对下限。
        threshold = max(0.02, top_score * ratio) if ratio > 0 else abs_min

        if threshold > 0:
            filtered = [e for e in scored if (e.rerank_score or 1.0) >= threshold]
            # D3 不变量：阈值不得把证据集砍到目标深度以下，否则上下文被饥饿、召回坍塌。
            # 触发时跳过阈值（保留全部已重排候选），截断交给 final_top_k。
            target_depth = min(
                int(getattr(_resolve_settings(self).rag, "final_top_k", 16) or 16), len(scored)
            )
            if (
                getattr(_resolve_settings(self).rag, "rerank_filter_starvation_guard_enabled", True)
                and len(filtered) < target_depth
            ):
                logger.warning(
                    "rerank_filter_starved",
                    threshold=round(threshold, 4),
                    kept=len(filtered),
                    target_depth=target_depth,
                    candidates=len(scored),
                )
                docs = scored
            else:
                # 兜底：阈值语义失效时至少保留最高分 top-1，避免空证据拒答
                docs = (
                    filtered
                    if filtered
                    else sorted(scored, key=lambda e: e.rerank_score or 0.0, reverse=True)[:1]
                )
        else:
            docs = scored
        return docs

    def _apply_rerank_filter_and_topk(self, docs: list[Evidence]) -> list[Evidence]:
        return self._apply_rerank_filter(docs)[: _resolve_settings(self).rag.final_top_k]

    @staticmethod
    def _build_unique_key(ev: Evidence) -> str:
        """构建去重键（委托到 assembly.py 的 _unique_key 避免重复）"""
        from app.rag.assembly import PromptAssemblyService

        return PromptAssemblyService._unique_key(ev)

    @staticmethod
    def _mark_used_channel(used_channels: set[str], channel: str) -> None:
        """标记已使用通道（set 天然去重）"""
        used_channels.add(channel)
