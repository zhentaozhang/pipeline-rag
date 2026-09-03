"""检索通道并行执行：向量/关键词并行与超时、失败归因、耗时统计。

settings 由调用时刻传入（不持模块级快照）；归因要求见
docs/engineering-notes.md「app/rag/channel_stage.py」。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import structlog

from app.config.access import cfg
from app.contracts import Evidence, SubQuestion
from app.observability.metrics import (
    DEGRADATION_TOTAL,
    RETRIEVAL_CHANNEL_DURATION,
    RETRIEVAL_CHANNEL_TOTAL,
)
from app.rag.channels import keyword as keyword_channels
from app.rag.channels import vector as vector_channels
from app.rag.engine_types import RetrievalChannelResult

logger = structlog.get_logger(__name__)


async def retrieve_parallel_channels(
    sub_q: SubQuestion,
    sub_question_index: int,
    notes: list[str],
    *,
    settings: Any,
) -> list[RetrievalChannelResult]:
    """并行跑启用的检索通道，返回各通道结果（失败通道带 error_message，不抛异常）。"""
    # 按模块属性取类（不是 from-import 绑定），这样测试 monkeypatch
    # `app.rag.channels.vector.VectorRetrievalChannel` 仍然生效。
    vector_channel = vector_channels.VectorRetrievalChannel()
    keyword_channel = keyword_channels.KeywordRetrievalChannel()
    channel_timeout = max(settings.rag.channel_timeout_ms / 1000.0, 0.001)

    async def _channel_retrieve(channel, channel_name: str) -> RetrievalChannelResult:
        started_at = time.monotonic()
        docs: list[Evidence] = []
        error_message = ""
        try:
            docs = await asyncio.wait_for(channel.retrieve(sub_q), timeout=channel_timeout)
        except Exception as e:
            # 体检 C5：静默降级可见化
            DEGRADATION_TOTAL.labels(reason="retrieval_channel_failed").inc()
            logger.warning(
                "retrieval channel failed",
                sub_question_index=sub_question_index,
                sub_question=sub_q.text[:50],
                channel=channel_name,
                error=str(e),
                exc_info=True,
            )
            notes.append(
                f"子问题{sub_question_index}通道[{channel_name}]检索失败或超时，已自动降级。"
            )
            error_message = str(e)

        if not error_message:
            # 通道内部吞掉的异常（如 embedding/PG/ES 故障）也要归因成"通道故障"，
            # 否则会被上层读成"知识库为空"（both_channels_empty）。
            swallowed = str(getattr(channel, "last_error", "") or "").strip()
            if swallowed:
                DEGRADATION_TOTAL.labels(reason="retrieval_channel_failed").inc()
                logger.warning(
                    "retrieval channel internal error", channel=channel_name, error=swallowed
                )
                notes.append(
                    f"子问题{sub_question_index}通道[{channel_name}]异常已降级：{swallowed[:80]}"
                )
                error_message = swallowed

        elapsed_ms = int((time.monotonic() - started_at) * 1000)
        scores = [
            e.original_score or e.score or 0.0
            for e in docs
            if e.original_score is not None or e.score is not None
        ]
        avg_score = sum(scores) / len(scores) if scores else 0.0

        state = "error" if error_message else "success"
        RETRIEVAL_CHANNEL_TOTAL.labels(channel=channel_name, state=state).inc()
        RETRIEVAL_CHANNEL_DURATION.labels(channel=channel_name).observe(elapsed_ms / 1000.0)

        return RetrievalChannelResult(
            channel_name=channel_name,
            documents=docs,
            duration_ms=elapsed_ms,
            error_message=error_message,
            recalled_count=len(docs),
            accepted_count=len(docs),
            avg_score=round(avg_score, 4),
        )

    channel_tasks = []
    if cfg(settings, "rag", "vector_channel_enabled"):
        channel_tasks.append(_channel_retrieve(vector_channel, "vector"))
    if settings.rag.keyword_channel_enabled:
        channel_tasks.append(_channel_retrieve(keyword_channel, "keyword"))

    return await asyncio.gather(*channel_tasks) if channel_tasks else []
