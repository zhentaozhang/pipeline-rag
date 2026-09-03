"""RAG 知识问答执行器。

流程：检索 → 无证据短路 → Prompt 组装（含预算控制）→ LLM 流式生成（per-chunk 安全过滤）
→ 质量自审与可选重生成 → SSE 推送。各阶段拆成本模块私有方法，execute 只保留阶段顺序与
事件顺序（yield 留在 execute / _generate / _review_loop，前端看到的事件仍是自上而下一条线）。
引用纪律与评审轮次的口径见 docs/engineering-notes.md「app/executors/rag.py」。
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import structlog

from app.chat.answer_grounding import needs_citation_check
from app.chat.citation_verifier import (
    citation_verify_enabled,
    dedupe_references,
    verify_citations,
)
from app.common.enums import ExecutionMode
from app.common.llm_client import get_chat_client
from app.common.sse import SSEEventType
from app.common.text import clip_tail
from app.config import get_settings
from app.contracts import ExecutionPlan
from app.executors.base import ConversationExecutor

# 质量审核拆在 quality.py；这里导入到本模块命名空间，
# 使 patch("app.executors.rag.AnswerQualityChecker") 仍然作用于本执行器
from app.executors.quality import (
    QUALITY_CRITERIA,
    AnswerQualityChecker,
    QualityResult,
    quality_from_answers,
)
from app.executors.rag_stream import extract_text, run_output_filter, stream_llm_with_tools
from app.observability import SpanKind
from app.observability.tracer import span_of
from app.rag.assembly import PromptAssemblyService
from app.rag.engine import RagRetrievalEngine

logger = structlog.get_logger(__name__)
settings = get_settings()

__all__ = [
    "QUALITY_CRITERIA",
    "AnswerQualityChecker",
    "QualityResult",
    "RagChatExecutor",
    "quality_from_answers",
]

# P0-12：检索故障（超时/通道异常）的独立文案。
# 不能复用 plan.no_evidence_reply——那是"知识库没资料"的兜底话术，会把故障说成没资料。
RETRIEVAL_UNAVAILABLE_REPLY = "检索服务暂时不可用，请稍后重试。"

# 短于此长度的回答跳过自审：自审对短答复区分度低，省一次 LLM 调用
_MIN_REVIEWABLE_CHARS = 30

# 重生成时喂回的质量反馈上限，防止 prompt 被评审意见撑爆
_FEEDBACK_CLIP_CHARS = 500

_BLOCKED_STATUS_TEXT = "⏹ 回答已被安全机制拦截"


@dataclass
class _AnswerState:
    """生成阶段的产出与安全结论，跨重生成轮次共享。"""

    blocked: bool = False
    blocked_text: str = ""


@dataclass
class _RetrievalOutcome:
    """检索阶段的结论：要按顺序发出的事件、整理好的引用，以及是否终结本轮。"""

    notes: list[str] = field(default_factory=list)
    references: list[dict[str, Any]] = field(default_factory=list)
    sub_question_list: list[Any] = field(default_factory=list)
    # 非空表示本轮到此为止：notes 发完后接着发这些 (事件类型, 内容) 再 return
    terminal_events: list[tuple[str, str | None]] = field(default_factory=list)


class RagChatExecutor(ConversationExecutor):
    """
    RAG 知识问答执行器。
    走 RAG 检索 → 无证据短路 → Prompt 组装 → LLM 流式生成（SSE 推送）→ 结果融合
    """

    mode = ExecutionMode.RETRIEVAL

    def _start_citation_task(self, answer: str, question: str) -> None:
        """P1-c：与质量自审并发预跑引用校验。

        结果存于 ``task._citation_task``；service_executor 若可复用则直接 await，
        否则回退到原有串行调用。仅在存在引用、且开关开启时启动。
        """
        self.task._citation_task = None
        if self._worker_execution:
            # 并行 Worker 内部执行：其答案并非最终输出，预跑无意义且会互相覆盖
            return
        if not (
            settings.rag.citation_verify_parallel_enabled
            and citation_verify_enabled()
            and self.task.references
            and needs_citation_check(answer, self.task.references)
        ):
            return
        from app.infra.model_fallback import ModelFallbackManager

        fallback = ModelFallbackManager(client=get_chat_client())
        refs = list(self.task.references)
        tracer = self.task.tracer

        async def _run() -> tuple[str, str, list[int], dict[str, Any]]:
            if tracer is not None:
                async with tracer.span("citation_verify", kind=SpanKind.PIPELINE):
                    verified, bad_refs, meta = await verify_citations(
                        fallback=fallback,
                        answer=answer,
                        references=refs,
                        question=question,
                    )
            else:
                verified, bad_refs, meta = await verify_citations(
                    fallback=fallback,
                    answer=answer,
                    references=refs,
                    question=question,
                )
            return answer, verified, bad_refs, meta

        bg_task = asyncio.create_task(_run())
        if hasattr(self.task, "track_background_task"):
            self.task.track_background_task(bg_task)
        self.task._citation_task = bg_task

    async def _retrieve(self, plan: ExecutionPlan, tracer: Any) -> _RetrievalOutcome:
        """检索并整理证据，返回结论而不是发事件（事件由 execute 按顺序发出）。

        三类结局：检索失败（独立文案 + ERROR，终结本轮）、零命中（无证据兜底）、
        部分失败（继续作答但降级可见）。
        """
        async with span_of(tracer, "rag_retrieve", SpanKind.RETRIEVAL):
            engine = RagRetrievalEngine(db=self.db)
            sub_evidences = await engine.retrieve_with_correction(plan, tracer=self.task.tracer)

        sub_question_list = sub_evidences.sub_question_evidence_list
        notes: list[str] = list(sub_evidences.retrieval_notes)
        self.task.used_tools.extend(sub_evidences.used_channels)
        if self.task.debug_trace:
            self.task.debug_trace.retrieval_notes = list(sub_evidences.retrieval_notes)
            self.task.debug_trace.used_channels = list(sub_evidences.used_channels)
            self.task.debug_trace.retrieval_docs = [
                ev.content for sq in sub_question_list for ev in sq.evidences if ev.content
            ]

        failed_evidence = [se for se in sub_question_list if se.is_failed]
        if failed_evidence and sub_evidences.is_empty:
            # P0-12：检索故障 ≠ 零命中。走独立文案 + ERROR 事件（置本轮失败语义，
            # 由 service_executor/finalizer 记 error_message 与 turn_status=失败），
            # 绝不返回 plan.no_evidence_reply 那种"知识库没资料"的话术。
            statuses = "、".join(sorted({se.status for se in failed_evidence}))
            note = f"检索服务暂时不可用（{statuses}），本轮不再给出无证据兜底回复。"
            from app.observability.metrics import DEGRADATION_TOTAL

            DEGRADATION_TOTAL.labels(reason="retrieval_unavailable").inc()
            logger.warning(
                "retrieval failure, round aborted",
                statuses=sorted({se.status for se in failed_evidence}),
                errors=[(se.error or "")[:200] for se in failed_evidence],
            )
            return _RetrievalOutcome(
                notes=[*notes, note],
                sub_question_list=sub_question_list,
                terminal_events=[(SSEEventType.ERROR, RETRIEVAL_UNAVAILABLE_REPLY)],
            )

        if sub_evidences.is_empty:
            note = "当前没有足够证据，直接返回无证据兜底回复。"
            return _RetrievalOutcome(
                notes=[*notes, note],
                sub_question_list=sub_question_list,
                terminal_events=[(SSEEventType.TEXT, plan.no_evidence_reply)],
            )

        if failed_evidence:
            # 部分子问题检索失败但其余证据可用：继续作答，但要让降级可见
            notes.append(
                "部分子问题检索失败（"
                + "、".join(sorted({se.status for se in failed_evidence}))
                + "），已按其余证据作答。"
            )

        references = [
            {
                "id": ev.reference_id,
                "title": ev.title,
                "source_type": ev.source_type,
                "url": ev.url,
                "doc_id": ev.doc_id,
                # P1-1 引用溯源：携带 chunk 定位与原文（点击引用 → 原文段落）
                "chunk_id": ev.chunk_id,
                "parent_block_id": ev.parent_block_id,
                "child_chunk_id": ev.child_chunk_id or str(ev.chunk_id),
                "child_chunk_text": ev.child_chunk_text or "",
                "section_title": ev.section_title or "",
                # 落地校验需要真实文档名/章节路径（title 是兼容字段，可能是章节路径）
                "document_name": ev.document_name or "",
                "section_path": ev.section_path or "",
                "content": (ev.content or "")[:2000],
            }
            for sq in sub_question_list
            for ev in sq.evidences
        ]
        notes.append("证据整理完成，正在基于证据生成回答。")
        return _RetrievalOutcome(
            notes=notes, references=references, sub_question_list=sub_question_list
        )

    def _collect_references(self, outcome: _RetrievalOutcome) -> None:
        """把本轮证据并进任务引用并去重（历史轮次的引用保留）。"""
        self.task.references.extend(outcome.references)
        self.task.references = dedupe_references(self.task.references)

    async def _generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        state: _AnswerState,
        log_stage: str | None = None,
    ) -> AsyncIterator[str]:
        """流式生成一轮答案并逐 chunk 转发，结束时做全量输出安全检测。

        首字延迟用 monotonic 计：墙钟会被 NTP 回拨，可能算出负数。检测到拦截时
        在这里直接发 clear_answer / status / error 三件套——位置必须在生成之后、
        引用校验之前，挪到 execute 会让校验先跑在已被拦截的答案上。
        """
        tracer = self.task.tracer
        async with span_of(tracer, "answer_generate", SpanKind.LLM):
            start_ts = time.monotonic()
            async for chunk in stream_llm_with_tools(
                self.task, system_prompt, user_prompt, self._emit
            ):
                if self.task.first_response_time_ms == 0:
                    elapsed = int((time.monotonic() - start_ts) * 1000)
                    self.task.try_set_first_response_time(elapsed)
                self.task.answer_buffer.append(extract_text(chunk))
                yield chunk

            # ── Post-hoc OutputFilter 全量安全检测 ────────────────────────────
            output_result = await run_output_filter("".join(self.task.answer_buffer))
            state.blocked = not output_result.safe
            if not state.blocked:
                return
            logger.warning(
                "rag_answer_blocked_by_output_filter",
                reason=output_result.reason,
                **({"stage": log_stage} if log_stage else {}),
            )
            state.blocked_text = output_result.blocked_text
            self.task.answer_buffer.clear()
            self.task.answer_buffer.append(state.blocked_text)
            yield self._emit(SSEEventType.CLEAR_ANSWER, "")
            yield self._emit(SSEEventType.STATUS, _BLOCKED_STATUS_TEXT)
            yield self._emit(SSEEventType.ERROR, state.blocked_text)

    async def _check_quality(self, question: str) -> QualityResult:
        """对当前缓冲区里的答案做自审（引用标题作为评分依据）。"""
        checker = AnswerQualityChecker(tracer=self.task.tracer)
        return await checker.check(
            question=question,
            answer="".join(self.task.answer_buffer),
            reference_titles=[r.get("title", "") for r in self.task.references],
        )

    async def _review_loop(
        self,
        plan: ExecutionPlan,
        question: str,
        state: _AnswerState,
        *,
        system_prompt: str,
        user_prompt: str,
    ) -> AsyncIterator[str]:
        """自审 + 可选重生成；结束时不论成败都发一次 review_result。

        短答案与被拦截的答案直接跳过评审（区分度低 / 已被安全机制处理）。
        """
        if state.blocked or len("".join(self.task.answer_buffer)) < _MIN_REVIEWABLE_CHARS:
            return

        result = await self._check_quality(question)
        while not result.passed and plan.review_round < settings.rag.quality_max_retries:
            plan.review_round += 1
            # 重生成会改变答案，预跑的校验结果作废：取消并回退串行校验
            if self.task._citation_task is not None:
                self.task._citation_task.cancel()
                self.task._citation_task = None

            message = (
                f"回答质量审核未通过（得分 {result.score}），"
                f"正在进行第 {plan.review_round} 轮优化。"
            )
            self.task.thinking_steps.append(message)
            yield self._emit(SSEEventType.THINKING, message)
            yield self._emit(
                SSEEventType.REVIEW,
                {
                    "round": plan.review_round,
                    "maxRounds": settings.rag.quality_max_retries,
                    "score": result.score,
                    "message": message,
                },
            )
            yield self._emit(SSEEventType.CLEAR_ANSWER, "")

            feedback = (result.feedback or "").strip()
            if len(feedback) > _FEEDBACK_CLIP_CHARS:
                feedback = clip_tail(feedback, _FEEDBACK_CLIP_CHARS)

            self.task.answer_buffer.clear()
            async for chunk in self._generate(
                system_prompt=(
                    f"{system_prompt}\n\n## 上一轮回答待改进要点（请重点针对修正）：\n{feedback}"
                ),
                user_prompt=user_prompt,
                state=state,
                log_stage="retry_round",
            ):
                yield chunk

            if state.blocked:
                # 拦截后必须停：继续评审只会对着被替换成提示语的缓冲区打分。
                # 但仍要落到下面的 review_result——前端靠它收起评审提示。
                break

            result = await self._check_quality(question)

        yield self._emit(
            SSEEventType.REVIEW_RESULT,
            {
                "passed": result.passed,
                "score": result.score,
                "message": (
                    "系统对当前回答的质量置信度较低，建议核实关键信息。"
                    if not result.passed
                    else None
                ),
            },
        )

    async def _post_process(
        self,
        plan: ExecutionPlan,
        sub_question_list: list[Any],
        blocked: bool,
    ) -> None:
        """收尾观测与评估抽样：只写 task._pending_eval，真正跑评估的在 service_executor。"""
        final_answer = "".join(self.task.answer_buffer)
        try:
            from app.infra.jev_client import jev_calls_this_request

            logger.info(
                "rag_answer_jev_calls",
                jev_calls=jev_calls_this_request(),
                answer_chars=len(final_answer),
            )
        except Exception:  # 观测失败不影响主流程
            pass

        if not (
            settings.rag.evaluation_enabled
            and not blocked
            and bool(final_answer.strip())
            and random.random() < settings.rag.evaluation_sample_rate
        ):
            return

        try:
            seen_chunk_ids: set[str] = set()
            all_evidences: list[Any] = []
            for sq in sub_question_list:
                for ev in sq.evidences:
                    if not ev.content:
                        continue
                    cid = ev.chunk_id or ev.content[:64]
                    if cid not in seen_chunk_ids:
                        seen_chunk_ids.add(cid)
                        all_evidences.append(ev)
            all_evidences.sort(
                key=lambda x: x.rerank_score if x.rerank_score > 0 else x.score,
                reverse=True,
            )
            self.task._pending_eval = {
                "question": plan.original_question,
                "answer": final_answer,
                "contexts": [ev.content for ev in all_evidences],
            }
        except Exception:
            logger.exception("rag_eval_params_failed")

    async def execute(self, plan: ExecutionPlan) -> AsyncIterator[str]:
        from app.infra.jev_client import reset_request_jev_calls

        tracer = self.task.tracer
        # T0 观测：按请求统计 JEV 判定次数（审计时一个带引用的回答曾达 7 次）
        reset_request_jev_calls()
        self.task.thinking_steps.append("正在根据问题规划知识检索范围。")
        yield self._emit(SSEEventType.THINKING, "正在根据问题规划知识检索范围。")

        outcome = await self._retrieve(plan, tracer)
        for note in outcome.notes:
            self.task.thinking_steps.append(note)
            yield self._emit(SSEEventType.THINKING, note)
        if outcome.terminal_events:
            for event_type, content in outcome.terminal_events:
                yield self._emit(event_type, content)
            return

        self._collect_references(outcome)
        assembler = PromptAssemblyService()
        async with span_of(tracer, "evidence_budget", SpanKind.RETRIEVAL):
            prompt_result = assembler.assemble(plan, outcome.sub_question_list)
            if self.task.debug_trace:
                self.task.debug_trace.rag_system_prompt = prompt_result.system_prompt
                self.task.debug_trace.rag_user_prompt = prompt_result.user_prompt

        state = _AnswerState()
        async for chunk in self._generate(
            system_prompt=prompt_result.system_prompt,
            user_prompt=prompt_result.user_prompt,
            state=state,
        ):
            yield chunk

        effective_question = plan.rewritten_question or plan.original_question or ""

        # P1-c：引用校验与质量自审并发预跑（结果由 service_executor 复用）
        self._start_citation_task("".join(self.task.answer_buffer), effective_question)

        async for event in self._review_loop(
            plan,
            effective_question,
            state,
            system_prompt=prompt_result.system_prompt,
            user_prompt=prompt_result.user_prompt,
        ):
            yield event

        await self._post_process(plan, outcome.sub_question_list, state.blocked)
