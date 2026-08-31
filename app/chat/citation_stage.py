"""回答生成后的引用核验阶段：入参为正文/引用/问题/tracer，出参为 CitationOutcome。

yield 仍留在 execute_stream；边界与缘由见
docs/engineering-notes.md「app/chat/citation_stage.py」。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import structlog

from app.chat.answer_grounding import audit_grounding
from app.chat.citation_verifier import (
    citation_verify_enabled,
    extract_citations,
    render_citation_notice,
    verify_citations,
)
from app.observability.metrics import DEGRADATION_TOTAL

logger = structlog.get_logger(__name__)

__all__ = ["CitationOutcome", "verify_answer_citations"]


@dataclass
class CitationOutcome:
    """核验结果。全部字段都是"给编排层用"的数据，不含行为。"""

    append_text: str = ""
    notice: str = ""
    accuracy: float | None = None
    bad_refs: list[int] = field(default_factory=list)
    status: str = ""
    degradation_reason: str = ""


async def verify_answer_citations(
    *,
    answer: str,
    references: list[dict[str, Any]],
    question: str,
    conversation_id: str,
    task: Any,
    tracer: Any,
    span_kind: Any,
) -> CitationOutcome | None:
    """对已生成正文做引用核验，返回需要追加的尾注与提示。

    返回 None 表示"本轮不需要核验"（未开启、无引用且无确定性落地问题等）。
    任何异常都只记日志并返回 None：核验是兜底质量闸门，失败不能影响已经流出的回答。
    """
    try:
        refs = extract_citations(answer)
        grounding = audit_grounding(answer, references)
        logger.info(
            "citation verify enter",
            conversation_id=conversation_id,
            refs=refs,
            ref_count=len(references),
            task_ref_count=len(task.references or []),
            enabled=citation_verify_enabled(),
        )
        if not (citation_verify_enabled() and (refs or grounding.blocking)):
            return None

        from app.common.llm_client import get_chat_client
        from app.infra.model_fallback import ModelFallbackManager

        fallback = ModelFallbackManager(client=get_chat_client())
        base_answer = answer
        verified, bad_refs, vmeta, parallel = await _verify_or_reuse(
            task=task,
            answer=answer,
            references=references,
            question=question,
            fallback=fallback,
            refs=refs,
            tracer=tracer,
            span_kind=span_kind,
        )
        accuracy = 1.0 - (len(bad_refs) / max(1, len(refs)))
        if not refs and (vmeta.get("grounding") or {}).get("issues"):
            # 没有 [n] 却编造了文档/条款：不能因为"没有引用编号"就算 100% 准确
            accuracy = 0.0
        tracer.attach_score("citation_accuracy", accuracy, reason=f"verify {vmeta.get('status')}")
        append_text = verified[len(base_answer) :] if verified != base_answer else ""
        notice = render_citation_notice(vmeta, bad_refs) or ""
        reason = ""
        if notice:
            reason = (
                "citation_unverified"
                if str(vmeta.get("status") or "") == "error"
                else "citation_unsupported"
            )
            DEGRADATION_TOTAL.labels(reason=reason).inc()
            logger.info(
                "citation verify flagged",
                conversation_id=conversation_id,
                status=vmeta.get("status"),
                bad_refs=bad_refs,
            )
        return CitationOutcome(
            append_text=append_text,
            notice=notice,
            accuracy=accuracy,
            bad_refs=bad_refs,
            status=str(vmeta.get("status") or ""),
            degradation_reason=reason,
        )
    except Exception as e:
        logger.warning("citation verify skipped", error=str(e)[:120])
        return None


async def _verify_or_reuse(
    *,
    task: Any,
    answer: str,
    references: list[dict[str, Any]],
    question: str,
    fallback: Any,
    refs: list[int],
    tracer: Any,
    span_kind: Any,
) -> tuple[str, list[int], dict[str, Any], bool]:
    """优先取执行器预跑的并发校验结果，没有（或结果已过期）才现场发起一次。"""
    pending = getattr(task, "_citation_task", None)
    if pending is not None:
        cancelled = (
            getattr(pending, "cancelling", lambda: 0)() > 0
            or getattr(pending, "cancelled", lambda: False)()
        )
        if not cancelled:
            try:
                base, verified, bad_refs, vmeta = await pending
                # 预跑任务算的是"同一份正文"的核验；正文变了就必须重算，
                # 否则会把旧结论安到新回答上（比不校验更危险）。
                if base == answer:
                    return verified, bad_refs, vmeta, True
            except (asyncio.CancelledError, Exception) as e:
                logger.warning("citation verify task failed", error=str(e)[:120])
    async with tracer.span(
        "citation_verify",
        kind=span_kind,
        input={
            "refs": refs,
            "ref_count": len(references),
            "ref_preview": [
                str(r.get("content") or r.get("title") or r)[:50] for r in references[:3]
            ],
            "has_content": any(r.get("content") for r in references[:3]),
        },
    ):
        verified, bad_refs, vmeta = await verify_citations(
            fallback=fallback, answer=answer, references=references, question=question
        )
    return verified, bad_refs, vmeta, False
