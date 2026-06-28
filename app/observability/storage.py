"""Trace / Span / Score 的落库实现（Langfuse 兼容表结构）。

批量写入而非逐条：一次执行可能产生上百个 span，逐条 execute 会把连接池打满。
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from typing import Any, TypeVar

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.observability.models import Score, SpanContext, Trace

_T = TypeVar("_T")

_DEFAULT_SPAN_BATCH_SIZE = 50


def _span_batch_size() -> int:
    """单次 execute 的 span 行数上限。

    读 `OBSERVABILITY_SPAN_STORE_BATCH_SIZE`。<=0 或读不到时用默认 50：
    配置成 0 的意图通常是"别分批"，但一次性下发会把整条 SQL 拉得很长，
    这里按保守默认处理，不解释成无限制（避免一个笔误变成 max_allowed_packet 报错）。
    """
    try:
        from app.config import get_settings

        value = int(get_settings().observability.span_store_batch_size)
    except Exception:  # 配置值非法时用默认批次大小，不影响主流程
        return _DEFAULT_SPAN_BATCH_SIZE
    return value if value > 0 else _DEFAULT_SPAN_BATCH_SIZE


def _chunked(items: Sequence[_T], size: int) -> Iterator[Sequence[_T]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


class MySQLTraceStore:
    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    def _is_conflict_dialect(self) -> bool:
        try:
            bind = self._db.get_bind()
            return getattr(getattr(bind, "dialect", None), "name", "") in ("postgresql", "sqlite")
        except Exception:  # 方言探测失败按非冲突型数据库处理
            return False

    async def save_trace(self, trace: Trace) -> None:
        if self._is_conflict_dialect():
            stmt = text("""
                INSERT INTO trace_observability
                    (trace_id, conversation_id, exchange_id, session_id,
                     root_span_id, input, output, metadata, tags, created_at, flushed_at)
                VALUES
                    (:trace_id, :conversation_id, :exchange_id, :session_id,
                     :root_span_id, :input, :output, :metadata, :tags, :created_at, :flushed_at)
                ON CONFLICT (trace_id) DO UPDATE SET
                    output = EXCLUDED.output,
                    flushed_at = EXCLUDED.flushed_at
            """)
        else:
            stmt = text("""
                INSERT INTO trace_observability
                    (trace_id, conversation_id, exchange_id, session_id,
                     root_span_id, input, output, metadata, tags, created_at, flushed_at)
                VALUES
                    (:trace_id, :conversation_id, :exchange_id, :session_id,
                     :root_span_id, :input, :output, :metadata, :tags, :created_at, :flushed_at)
                ON DUPLICATE KEY UPDATE
                    output = VALUES(output),
                    flushed_at = VALUES(flushed_at)
            """)
        await self._db.execute(
            stmt,
            {
                "trace_id": trace.trace_id,
                "conversation_id": trace.conversation_id,
                "exchange_id": trace.exchange_id,
                "session_id": trace.session_id,
                "root_span_id": trace.root_span_id,
                "input": _truncated_json(trace.input),
                "output": _truncated_json(trace.output),
                "metadata": _json(trace.metadata),
                "tags": _json(trace.tags),
                "created_at": trace.created_at,
                "flushed_at": trace.flushed_at,
            },
        )

    async def save_spans(self, spans: list[SpanContext]) -> None:
        if not spans:
            return
        if self._is_conflict_dialect():
            stmt = text("""
                INSERT INTO trace_observability_span
                    (span_id, trace_id, parent_span_id, kind, name, status,
                     started_at, ended_at, duration_ms, input, output, metadata, tags)
                VALUES
                    (:span_id, :trace_id, :parent_span_id, :kind, :name, :status,
                     :started_at, :ended_at, :duration_ms, :input, :output, :metadata, :tags)
                ON CONFLICT (span_id) DO UPDATE SET
                    status = EXCLUDED.status,
                    ended_at = EXCLUDED.ended_at,
                    duration_ms = EXCLUDED.duration_ms,
                    output = EXCLUDED.output
            """)
        else:
            stmt = text("""
                INSERT INTO trace_observability_span
                    (span_id, trace_id, parent_span_id, kind, name, status,
                     started_at, ended_at, duration_ms, input, output, metadata, tags)
                VALUES
                    (:span_id, :trace_id, :parent_span_id, :kind, :name, :status,
                     :started_at, :ended_at, :duration_ms, :input, :output, :metadata, :tags)
                ON DUPLICATE KEY UPDATE
                    status = VALUES(status),
                    ended_at = VALUES(ended_at),
                    duration_ms = VALUES(duration_ms),
                    output = VALUES(output)
            """)
        params = [
            {
                "span_id": sp.span_id,
                "trace_id": sp.trace_id,
                "parent_span_id": sp.parent_span_id,
                "kind": sp.kind.value,
                "name": sp.name,
                "status": sp.status.value,
                "started_at": sp.started_at,
                "ended_at": sp.ended_at,
                "duration_ms": sp.duration_ms,
                "input": _truncated_json(sp.input),
                "output": _truncated_json(sp.output),
                "metadata": _json(sp.metadata),
                "tags": _json(sp.tags),
            }
            for sp in spans
        ]
        # 分批下发：单条 executemany 把全部 span 压进一个语句，一个 trace 有
        # 几十上百个 span 时（RAG 多阶段 + supervisor 子问题）会拼出巨长 SQL，
        # 既容易撞 MySQL max_allowed_packet，也让慢查询日志里一行不可读。
        # OBSERVABILITY_SPAN_STORE_BATCH_SIZE 此前零读取，配置项一直是死字段。
        for batch in _chunked(params, _span_batch_size()):
            await self._db.execute(stmt, batch)

    async def save_scores(self, scores: list[Score]) -> None:
        if not scores:
            return
        if self._is_conflict_dialect():
            stmt = text("""
                INSERT INTO trace_observability_score
                    (score_id, trace_id, span_id, metric_name, value, reason, metadata, created_at)
                VALUES
                    (:score_id, :trace_id, :span_id, :metric_name, :value, :reason, :metadata, :created_at)
                ON CONFLICT (score_id) DO UPDATE SET
                    value = EXCLUDED.value,
                    reason = EXCLUDED.reason
            """)
        else:
            stmt = text("""
                INSERT INTO trace_observability_score
                    (score_id, trace_id, span_id, metric_name, value, reason, metadata, created_at)
                VALUES
                    (:score_id, :trace_id, :span_id, :metric_name, :value, :reason, :metadata, :created_at)
                ON DUPLICATE KEY UPDATE
                    value = VALUES(value),
                    reason = VALUES(reason)
            """)
        params = [
            {
                "score_id": sc.score_id,
                "trace_id": sc.trace_id,
                "span_id": sc.span_id,
                "metric_name": sc.metric_name,
                "value": sc.value,
                "reason": sc.reason,
                "metadata": _json(sc.metadata),
                "created_at": sc.created_at,
            }
            for sc in scores
        ]
        await self._db.execute(stmt, params)


TraceStore = MySQLTraceStore


_MAX_IO_LENGTH = 65535


def _json(val: Any) -> str | None:
    if val is None:
        return None
    return json.dumps(val, default=str)


def _truncated_json(val: Any) -> str | None:
    if val is None:
        return None
    s = json.dumps(val, default=str)
    if len(s) > _MAX_IO_LENGTH:
        return s[:_MAX_IO_LENGTH]
    return s
