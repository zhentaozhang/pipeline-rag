"""
多 Worker 结果合并器
"""

from collections.abc import AsyncIterator

import structlog
from openai import AsyncOpenAI

from app.common.jinja import jinja_env as _jinja_env
from app.common.llm_client import get_chat_client
from app.common.sse import SSEEventType, sse_event
from app.config import get_settings as _get_settings
from app.contracts import WorkerResult
from app.executors._labels import mode_label

logger = structlog.get_logger(__name__)


def _render_synthesis_prompt(
    question: str,
    results: list[WorkerResult],
    failed: list[WorkerResult] | None = None,
) -> str:
    """渲染综合 Prompt。

    B2-2：失败的 Worker 单列成"未覆盖维度"，否则模型会对着缺失的维度
    编一段看似完整的回答——而用户无从知道有一路来源其实没跑起来。
    """
    template = _jinja_env.get_template("aggregate_synthesis.j2")
    rendered = template.render(
        question=question,
        results=[
            {
                "mode_label": r.mode.value if r.mode else "unknown",
                "text": r.text,
            }
            for r in results
        ],
        failed=[
            {
                "mode_label": r.mode.value if r.mode else "unknown",
                "reason": (r.error or "空返回")[:120],
            }
            for r in (failed or [])
        ],
    )
    return rendered


def _partition_results(
    results: list[WorkerResult],
) -> tuple[list[WorkerResult], list[WorkerResult]]:
    """把 Worker 结果分成 (可用, 失败/空返回)。"""
    valid = [r for r in results if r.text.strip() and not r.error]
    failed = [r for r in results if not (r.text.strip() and not r.error)]
    return valid, failed


def _merge_references(results: list[WorkerResult]) -> list[dict]:
    seen: set[str] = set()
    merged: list[dict] = []
    for r in results:
        for ref in r.references:
            d = ref.model_dump() if hasattr(ref, "model_dump") else ref
            key = d.get("id", "") or d.get("referenceId", "") or d.get("title", "") or str(d)
            if key and key not in seen:
                seen.add(key)
                merged.append(d)
    return merged


class AggregatorExecutor:
    """合并多 Worker 结果，输出综合回答"""

    def __init__(self) -> None:
        self._openai: AsyncOpenAI | None = None
        self._last_refs: list[dict] = []

    def _get_client(self) -> AsyncOpenAI:
        if self._openai is None:
            self._openai = get_chat_client()
        return self._openai

    async def synthesize_streaming(
        self,
        results: list[WorkerResult],
        question: str,
        conversation_id: str | None = None,
        exchange_id: int | None = None,
    ) -> AsyncIterator[str]:
        """流式综合多源回答，逐 token 输出 SSE text 事件。

        完成后可通过 ``last_refs`` 属性获取合并后的引用列表。
        """
        self._last_refs = []

        if not results:
            yield sse_event(
                SSEEventType.TEXT,
                "没有可用的信息来源。",
                conversation_id=conversation_id,
                exchange_id=exchange_id,
            )
            return

        valid, failed = _partition_results(results)
        from app.observability.metrics import AGGREGATOR_PARTIAL_TOTAL, DEGRADATION_TOTAL

        if failed:
            AGGREGATOR_PARTIAL_TOTAL.inc()
            DEGRADATION_TOTAL.labels(reason="aggregator_partial_workers").inc()
            logger.warning(
                "aggregator_partial_workers",
                failed=len(failed),
                total=len(results),
                reasons=[(f.error or "empty")[:60] for f in failed],
            )
        if not valid:
            fallback = next((r for r in results if r.error), None)
            msg = (
                f"所有 Worker 执行失败：{fallback.error}"
                if fallback
                else "没有有效的 Worker 结果。"
            )
            yield sse_event(
                SSEEventType.TEXT,
                msg,
                conversation_id=conversation_id,
                exchange_id=exchange_id,
            )
            self._last_refs = _merge_references(results)
            return

        prompt = _render_synthesis_prompt(question, valid, failed)
        s = _get_settings()
        from app.common.tokens import estimate_cjk_tokens
        from app.observability import SpanKind, get_active_tracer
        from app.observability.llm_observe import record_generation
        from app.observability.tracer import span_of

        active_tracer = get_active_tracer()
        output_chunks: list[str] = []
        prompt_tokens = estimate_cjk_tokens(prompt)
        completion_tokens = 0

        span_mgr = span_of(active_tracer, "agent_aggregate", kind=SpanKind.AGENT)
        async with span_mgr:
            try:
                stream = await self._get_client().chat.completions.create(
                    model=s.llm.model,
                    messages=[
                        {"role": "system", "content": "你是一个专业的多源信息综合助手。"},
                        {"role": "user", "content": prompt},
                    ],
                    temperature=0.3,
                    max_tokens=2048,
                    timeout=s.llm.timeout_seconds,
                    stream=True,
                    stream_options={"include_usage": True},
                )
                async for event in stream:
                    usage = getattr(event, "usage", None)
                    if usage:
                        prompt_tokens = getattr(usage, "prompt_tokens", 0) or prompt_tokens
                        completion_tokens = (
                            getattr(usage, "completion_tokens", 0) or completion_tokens
                        )
                    if not event.choices:
                        continue
                    delta = event.choices[0].delta
                    if delta.content:
                        output_chunks.append(delta.content)
                        yield sse_event(
                            SSEEventType.TEXT,
                            delta.content,
                            conversation_id=conversation_id,
                            exchange_id=exchange_id,
                        )
                if not completion_tokens:
                    completion_tokens = estimate_cjk_tokens("".join(output_chunks))
                if active_tracer:
                    record_generation(
                        active_tracer,
                        "agent_aggregate_llm",
                        model=s.llm.model,
                        input=prompt,
                        output="".join(output_chunks),
                        prompt_tokens=prompt_tokens,
                        completion_tokens=completion_tokens,
                    )
            except Exception as exc:
                logger.exception("synthesis_streaming_failed")
                if hasattr(span_mgr, "_span"):
                    from app.observability.enums import SpanStatus

                    span_mgr._span.status = SpanStatus.ERROR
                    span_mgr._span.output = {"fallback": True, "error": str(exc)}
                merged_text, _ = self._concatenate(valid)
                yield sse_event(
                    SSEEventType.TEXT,
                    merged_text,
                    conversation_id=conversation_id,
                    exchange_id=exchange_id,
                )

        self._last_refs = _merge_references(results)

    @property
    def last_refs(self) -> list[dict]:
        return self._last_refs

    @staticmethod
    def _concatenate(results: list[WorkerResult]) -> tuple[str, list[dict]]:
        parts: list[str] = []
        for r in results:
            label = mode_label(r.mode) if r.mode else ""
            if r.text.strip():
                parts.append(f"【{label}】\n{r.text}")
        return "\n\n".join(parts), _merge_references(results)
