"""RAG 双通道检索引擎主入口：子问题并行检索 → 通道并行 → EvidenceGate → RRF
融合 → 父块提升 → 可选重排 → Top-K 截取与留痕。
"""

import asyncio
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog

from app.config import get_settings
from app.contracts import Evidence, ExecutionPlan, SubQuestion, SubQuestionEvidence
from app.observability.enums import SpanKind, SpanStatus
from app.observability.metrics import RETRIEVAL_EMPTY_TOTAL
from app.observability.models import SpanContext
from app.observability.tracer import new_span_id
from app.rag import channel_stage, corrective_stage, rerank_stage, retrieve_stage
from app.rag.engine_gates import EvidenceGateMixin
from app.rag.engine_types import RagRetrievalContext, RetrievalChannelResult
from app.rag.parent_block import ParentBlockElevator

logger = structlog.get_logger(__name__)
settings = get_settings()


class RagRetrievalEngine(EvidenceGateMixin):
    """双通道 RAG 检索引擎：子问题并行 + 通道并行 → EvidenceGate → RRF 融合 → ParentBlock 提升
    → Rerank → 引用 ID 分配 → 留痕。"""

    def __init__(self, db=None) -> None:
        self.db = db
        # mixin（engine_gates）读配置时走这里的缓存，保证 monkeypatch engine_module.settings 生效
        self._settings = settings

    async def retrieve(self, plan: ExecutionPlan, tracer: Any = None) -> RagRetrievalContext:
        """完整检索流程入口。"""
        context = RagRetrievalContext(
            retrieval_question=plan.retrieval_question or plan.original_question,
            used_channels=set(),
            retrieval_notes=[],
        )

        from app.rag.retrieve_request_factory import DocumentRetrieveRequestFactory

        plan = await DocumentRetrieveRequestFactory().build(plan)

        if plan.sub_questions:
            sub_questions = plan.sub_questions
        elif plan.retrieval_sub_questions:
            sub_questions = [
                SubQuestion(
                    index=i,
                    text=q,
                    original=plan.original_question,
                    tenant_id=plan.tenant_id,
                    doc_ids=plan.retrieval_document_ids,
                )
                for i, q in enumerate(plan.retrieval_sub_questions)
            ]
        else:
            sub_q = plan.retrieval_question or plan.original_question
            sub_questions = [
                SubQuestion(
                    index=0,
                    text=sub_q,
                    original=plan.original_question,
                    tenant_id=plan.tenant_id,
                    doc_ids=plan.retrieval_document_ids,
                )
            ]

        # ── 子问题并行，每个有超时保护 ─────────────────────────────
        per_sub_timeout = max(settings.rag.sub_question_timeout_ms / 1000.0, 0.001)

        _collected_spans: list[SpanContext] = []

        async def _retrieve_with_timeout(
            sq: SubQuestion, idx: int
        ) -> tuple[SubQuestionEvidence, list[str]]:
            # 每个子问题用局部 notes，结束后按序号合并 —— 否则并行完成顺序会污染提示词顺序
            local_notes: list[str] = []
            try:
                evidence = await asyncio.wait_for(
                    self._retrieve_one(
                        sq,
                        idx + 1,
                        plan,
                        context.used_channels,
                        local_notes,
                        collected_spans_out=_collected_spans,
                        tracer=tracer,
                    ),
                    timeout=per_sub_timeout,
                )
                return evidence, local_notes
            except Exception as e:
                # 体检 C5：静默降级可见化
                from app.observability.metrics import DEGRADATION_TOTAL

                # P0-12：超时与异常要分开记账，且必须把结论写进 evidence.status，
                # 否则下游只能看到"空证据"，把检索故障说成"知识库没资料"。
                timed_out = isinstance(e, (asyncio.TimeoutError, TimeoutError))
                DEGRADATION_TOTAL.labels(
                    reason="sub_question_timeout" if timed_out else "sub_question_error"
                ).inc()
                logger.warning(
                    "sub-question retrieval failed or timed out, ignored",
                    sub_question_index=idx + 1,
                    sub_question=sq.text[:50],
                    error=str(e),
                    exc_info=True,
                )
                local_notes.append(f"子问题{idx + 1}检索失败或超时，已自动忽略。")
                return SubQuestionEvidence(
                    sub_question=sq,
                    evidences=[],
                    channel_trace={},
                    fused_candidate_count=0,
                    parent_candidate_count=0,
                    reranked_candidate_count=0,
                    status="timeout" if timed_out else "error",
                    error=(str(e) or type(e).__name__)[:500],
                ), local_notes

        max_concurrency = max(1, getattr(settings.rag, "sub_question_max_concurrency", 3))
        semaphore = asyncio.Semaphore(max_concurrency)

        async def _throttled_retrieve_with_timeout(
            sq: SubQuestion, idx: int
        ) -> tuple[SubQuestionEvidence, list[str]]:
            async with semaphore:
                return await _retrieve_with_timeout(sq, idx)

        tasks = [_throttled_retrieve_with_timeout(sq, i) for i, sq in enumerate(sub_questions)]
        gathered = await asyncio.gather(*tasks)
        evidence_list = [item[0] for item in gathered]
        for _, sub_notes in gathered:
            context.retrieval_notes.extend(sub_notes)

        # 把并行阶段收集的 span 挂到 tracer 上（此时不再并发）
        if tracer and _collected_spans:
            for sp in _collected_spans:
                tracer.append_span(sp)

        accepted_count = sum(1 for se in evidence_list if se.evidences)
        logger.info(
            "rag retrieval completed",
            retrieval_question=context.retrieval_question[:50],
            original_sub_count=len(sub_questions),
            accepted_sub_count=accepted_count,
            notes=context.retrieval_notes,
        )

        self._assign_reference_ids(evidence_list)
        context.sub_question_evidence_list = evidence_list
        return context

    async def retrieve_with_correction(
        self, plan: ExecutionPlan, tracer: Any = None
    ) -> RagRetrievalContext:
        """Corrective Retrieval：证据不足时改写查询重查，最多 corrective_retrieval_max_rounds 轮。"""
        context = await self.retrieve(plan, tracer=tracer)
        max_rounds = settings.rag.corrective_retrieval_max_rounds
        if not settings.rag.corrective_retrieval_enabled or max_rounds <= 0:
            return context

        base_question = (plan.rewritten_question or plan.original_question).strip()
        corrected = False
        for _ in range(max_rounds):
            if await self._evidence_is_sufficient(base_question, context):
                break
            rewritten = await self._rewrite_query(base_question)
            if not rewritten or rewritten == base_question:
                break
            corrected = True
            base_question = rewritten
            # 这里覆盖而非追加子问题：本分支只在 context.is_empty（全部子问题零命中）时
            # 进入，被替换的子问题并未产出任何证据，重跑它们纯属浪费检索成本。
            # 但仍把"多子问题扇出被折叠为单查询"记入 note，让降级可见。
            collapsed_sub_questions = len(plan.sub_questions)
            plan.retrieval_question = rewritten
            plan.retrieval_sub_questions = [rewritten]
            from app.contracts import SubQuestion

            plan.sub_questions = [
                SubQuestion(
                    index=0,
                    text=rewritten,
                    original=plan.original_question,
                    tenant_id=plan.tenant_id,
                    doc_ids=plan.retrieval_document_ids,
                )
            ]
            previous_context = context
            context = await self.retrieve(plan, tracer=tracer)
            if not previous_context.is_empty and not context.is_empty:
                context = self._merge_corrective_context(previous_context, context)
            folded = (
                f"（原 {collapsed_sub_questions} 个子问题均无命中，已折叠为单查询）"
                if collapsed_sub_questions > 1
                else ""
            )
            context.retrieval_notes.append(
                f"检索证据不足，已按改写查询重查：{rewritten[:80]}{folded}"
            )

        if corrected:
            logger.info(
                "corrective_retrieval_done",
                retrieval_question=context.retrieval_question[:50],
                still_empty=context.is_empty,
                notes=context.retrieval_notes,
            )
        return context

    async def _evidence_is_sufficient(self, question: str, context: RagRetrievalContext) -> bool:
        """判定证据是否足以回答（JEV Noul），实现见 app/rag/corrective_stage.py。"""
        return await corrective_stage.evidence_is_sufficient(question, context, settings=settings)

    def _merge_corrective_context(
        self, previous: RagRetrievalContext, fresh: RagRetrievalContext
    ) -> RagRetrievalContext:
        """把纠错重查的新证据并回上一轮上下文，实现见 app/rag/corrective_stage.py。"""
        return corrective_stage.merge_corrective_context(
            previous,
            fresh,
            assign_reference_ids=self._assign_reference_ids,
        )

    async def _rewrite_query(self, question: str) -> str:
        """复用查询改写服务，强制改写为更利于检索的形式。"""
        if not question:
            return ""
        try:
            from app.orchestrator.query_rewriter import ChatQueryRewriteService

            result = await ChatQueryRewriteService().rewrite(question, force=True)
            return (result.rewritten or "").strip()
        except Exception as e:
            logger.warning("corrective_retrieval_rewrite_failed", error=str(e), exc_info=True)
            return ""

    async def _retrieve_one(
        self,
        sub_q: SubQuestion,
        sub_question_index: int,
        plan: ExecutionPlan,
        used_channels: set[str],
        notes: list[str],
        collected_spans_out: list[SpanContext] | None = None,
        tracer: Any = None,
    ) -> SubQuestionEvidence:
        """单个子问题的完整检索管道。

        纯计算段（自适应截断 / RRF 权重 / 留痕汇总 / 通道 span 换算）见
        app/rag/retrieve_stage.py；这里只编排协作对象与打点顺序。
        """
        trace_id = tracer.trace_id if tracer else ""
        parent_span_id = tracer.current_span_id if tracer else None

        # 查询画像：规则层纯函数，无 IO。下游据此决定融合算法与通道权重。
        from app.rag.query_profile import build_query_profile

        profile = build_query_profile(sub_q.text)

        raw_results = await self._parallel_channel_retrieve(sub_q, sub_question_index, notes)
        if not raw_results:
            # 两个检索通道都没启用 ⇒ 检索能力不可用，属于故障而非"知识库没资料"
            return SubQuestionEvidence(
                sub_question=sub_q,
                evidences=[],
                channel_trace={},
                fused_candidate_count=0,
                parent_candidate_count=0,
                reranked_candidate_count=0,
                status="error",
                error="向量通道与关键词通道均未启用，无法执行检索",
            )

        if collected_spans_out is not None:
            collected_spans_out.extend(
                retrieve_stage.channel_spans(
                    raw_results, trace_id=trace_id, parent_span_id=parent_span_id
                )
            )

        channel_results = [self._apply_evidence_gate(r) for r in raw_results]
        for result in channel_results:
            if result.documents:
                self._mark_used_channel(used_channels, result.channel_name)

        vector_accepted = next(
            (r.documents for r in channel_results if r.channel_name == "vector"), []
        )
        keyword_accepted = next(
            (r.documents for r in channel_results if r.channel_name == "keyword"), []
        )

        # ── RRF 融合 ───────────────────────────────────────────
        rrf_started_at = datetime.now(UTC)
        t_rrf = time.monotonic()
        merged = retrieve_stage.fuse_channels(
            vector_accepted,
            keyword_accepted,
            sub_q.text,
            settings=settings,
            profile=profile,
        )
        rrf_duration_ms = int((time.monotonic() - t_rrf) * 1000)
        if collected_spans_out is not None:
            collected_spans_out.append(
                SpanContext(
                    span_id=new_span_id(),
                    trace_id=trace_id,
                    parent_span_id=parent_span_id,
                    kind=SpanKind.PIPELINE,
                    name="rrf_fusion",
                    status=SpanStatus.OK,
                    started_at=rrf_started_at,
                    ended_at=rrf_started_at + timedelta(milliseconds=rrf_duration_ms),
                    duration_ms=rrf_duration_ms,
                    metadata={
                        "input_vector": len(vector_accepted),
                        "input_keyword": len(keyword_accepted),
                        "output": len(merged),
                    },
                )
            )

        # ── Rerank (在子块粒度上重排，避免 Parent 大块物理截断与注意力稀释) ────
        rerank_started_at = datetime.now(UTC)
        t_rerank = time.monotonic()
        reranked = await self._maybe_rerank(
            sub_q.text, merged, sub_question_index, notes, used_channels
        )
        rerank_duration_ms = int((time.monotonic() - t_rerank) * 1000)
        if collected_spans_out is not None:
            collected_spans_out.append(
                SpanContext(
                    span_id=new_span_id(),
                    trace_id=trace_id,
                    parent_span_id=parent_span_id,
                    kind=SpanKind.RETRIEVAL,
                    name="reranker",
                    status=SpanStatus.OK,
                    started_at=rerank_started_at,
                    ended_at=rerank_started_at + timedelta(milliseconds=rerank_duration_ms),
                    duration_ms=rerank_duration_ms,
                    metadata={"input": len(merged), "output": len(reranked)},
                )
            )

        reranked_filtered = self._apply_rerank_filter(reranked)

        # ── ParentBlock 提升 (将经过精排重选的子块聚合提升为父块) ──────────────
        parent_started_at = datetime.now(UTC)
        t_parent = time.monotonic()
        parent_candidates = await ParentBlockElevator().elevate(reranked_filtered, session=self.db)
        parent_duration_ms = int((time.monotonic() - t_parent) * 1000)
        if collected_spans_out is not None:
            collected_spans_out.append(
                SpanContext(
                    span_id=new_span_id(),
                    trace_id=trace_id,
                    parent_span_id=parent_span_id,
                    kind=SpanKind.PIPELINE,
                    name="parent_block",
                    status=SpanStatus.OK,
                    started_at=parent_started_at,
                    ended_at=parent_started_at + timedelta(milliseconds=parent_duration_ms),
                    duration_ms=parent_duration_ms,
                    metadata={"input": len(reranked_filtered), "output": len(parent_candidates)},
                )
            )

        # ── 父块级重排（实验，默认关）──────────────────────────────
        # 子块级重排打分的文本 ≠ 最终喂给 LLM 的父块文本；这一步在提升之后再
        # 按"模型真正看到的文本"打一次分，把两者对齐。
        parent_candidates = await self._maybe_rerank_parents(
            sub_q.text, parent_candidates, sub_question_index, notes
        )

        final_docs = parent_candidates[: settings.rag.final_top_k]

        self._mark_selection(final_docs, sub_question_index, channel_results, notes)
        self._record_empty_retrieval_metrics(
            final_docs,
            raw_results,
            vector_accepted,
            keyword_accepted,
            merged,
            sub_question_index,
            sub_q,
        )

        evidence_status, evidence_error = self._classify_evidence_status(final_docs, raw_results)

        channel_trace = retrieve_stage.summarize_stages(
            final_docs=final_docs,
            raw_results=raw_results,
            vector_accepted=vector_accepted,
            keyword_accepted=keyword_accepted,
            merged=merged,
            reranked=reranked,
            reranked_filtered=reranked_filtered,
            parent_candidates=parent_candidates,
            profile=profile,
        )

        return SubQuestionEvidence(
            sub_question=sub_q,
            evidences=final_docs,
            channel_trace=channel_trace,
            fused_candidate_count=len(merged),
            reranked_candidate_count=len(reranked),
            parent_candidate_count=len(parent_candidates),
            status=evidence_status,
            error=evidence_error,
        )

    async def _parallel_channel_retrieve(
        self, sub_q: SubQuestion, sub_question_index: int, notes: list[str]
    ) -> list[RetrievalChannelResult]:
        """并行跑启用的检索通道，实现见 app/rag/channel_stage.py。"""
        return await channel_stage.retrieve_parallel_channels(
            sub_q,
            sub_question_index,
            notes,
            settings=settings,
        )

    async def _maybe_rerank_parents(
        self,
        query: str,
        parents: list[Evidence],
        sub_question_index: int,
        notes: list[str],
    ) -> list[Evidence]:
        """父块级重排（实验开关，默认关），实现见 app/rag/rerank_stage.py。"""
        return await rerank_stage.rerank_parents(
            query,
            parents,
            settings=settings,
            notes=notes,
            sub_question_index=sub_question_index,
        )

    async def _maybe_rerank(
        self,
        query: str,
        candidates: list[Evidence],
        sub_question_index: int,
        notes: list[str],
        used_channels: set[str],
    ) -> list[Evidence]:
        """子块级重排（条件跳过 + rank-1 保护），实现见 app/rag/rerank_stage.py。"""
        return await rerank_stage.rerank_children(
            query,
            candidates,
            settings=settings,
            notes=notes,
            sub_question_index=sub_question_index,
            used_channels=used_channels,
            resolve_score=self._resolve_score,
            mark_channel=self._mark_used_channel,
        )

    def _mark_selection(
        self,
        final_docs: list[Evidence],
        sub_question_index: int,
        channel_results: list[RetrievalChannelResult],
        notes: list[str],
    ) -> None:
        for rank, e in enumerate(final_docs, start=1):
            e.is_selected = True
            e.final_rank = rank
            e.selection_reason = "已选入最终 Prompt"
        notes.append(
            f"子问题{sub_question_index}检索完成："
            + "，".join(f"{r.channel_name}={len(r.documents)}" for r in channel_results)
            + f"，final={len(final_docs)}"
        )

    @staticmethod
    def _classify_evidence_status(
        final_docs: list[Evidence],
        raw_results: list[RetrievalChannelResult],
    ) -> tuple[str, str | None]:
        """判定子问题检索结论，区分"检索故障"与"真的零命中"。

        - ok：拿到证据；或两个通道都正常返回、确实没有召回（真零命中）
        - gated：召回到了候选，但全部被证据闸门/阈值过滤（仍属真零命中）
        - error：通道报错（异常/超时/通道内部吞掉的错误），检索链路故障
        """
        if final_docs:
            return "ok", None
        failed = [r for r in raw_results if r.error_message]
        if failed:
            detail = "；".join(f"{r.channel_name}: {r.error_message}" for r in failed)
            return "error", detail[:500]
        if not any(r.documents for r in raw_results):
            return "ok", None
        return "gated", None

    def _record_empty_retrieval_metrics(
        self,
        final_docs: list[Evidence],
        raw_results: list[RetrievalChannelResult],
        vector_accepted: list[Evidence],
        keyword_accepted: list[Evidence],
        merged: list[Evidence],
        sub_question_index: int,
        sub_q: SubQuestion,
    ) -> None:
        if final_docs:
            return
        vector_empty = not any(r.documents for r in raw_results if r.channel_name == "vector")
        keyword_empty = all(not r.documents for r in raw_results if r.channel_name == "keyword")
        all_channels_empty = settings.rag.keyword_channel_enabled and (
            vector_empty and keyword_empty
        )
        channel_failed = any(r.error_message for r in raw_results)
        if all_channels_empty:
            RETRIEVAL_EMPTY_TOTAL.labels(reason="both_channels_empty").inc()
        elif channel_failed:
            RETRIEVAL_EMPTY_TOTAL.labels(reason="channel_error").inc()
        else:
            RETRIEVAL_EMPTY_TOTAL.labels(reason="all_gate_filtered").inc()
        logger.warning(
            "empty retrieval",
            sub_question_index=sub_question_index,
            sub_question=sub_q.text[:80],
            vector_count=len(vector_accepted),
            keyword_count=len(keyword_accepted),
            merged_count=len(merged),
            final_count=len(final_docs),
        )

    def _assign_reference_ids(self, evidence_list: list[SubQuestionEvidence]) -> None:
        """跨子问题分配引用 ID，保证一个唯一 key 只对应一个 ID。"""
        ref_counter = 1
        assigned: dict[str, str] = {}
        for se in evidence_list:
            for ev in se.evidences:
                unique_key = self._build_unique_key(ev)
                if unique_key not in assigned:
                    assigned[unique_key] = str(ref_counter)
                    ref_counter += 1
                ev.reference_id = int(assigned[unique_key])
