"""trace 三表的只读仓储（裸 SQL，因为它们没有 ORM 模型）。

端点只做鉴权、分页与响应封装；过滤白名单 _TRACE_FILTERS 只挑选不改写，绝不把请求内容
拼进 SQL。分层理由见 docs/engineering-notes.md「app/db/repositories/trace_repository.py」。"""

from __future__ import annotations

import json
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.pagination import normalize_page

logger = structlog.get_logger(__name__)

# 条件 → (SQL 片段, 绑定参数名)。新增过滤维度只能往这里加，不能在端点里拼字符串。
_TRACE_FILTERS: dict[str, tuple[str, str]] = {
    "conversation_id": ("t.conversation_id = :conversation_id", "conversation_id"),
    "date_from": ("t.created_at >= :date_from", "date_from"),
    "date_to": ("t.created_at <= :date_to", "date_to"),
    "status": (
        "t.trace_id IN (SELECT trace_id FROM trace_observability_span WHERE status = :status)",
        "status",
    ),
}


def _build_trace_where(
    conversation_id: str | None,
    status: str | None,
    date_from: str | None,
    date_to: str | None,
) -> tuple[str, dict[str, Any]]:
    """按白名单挑选条件片段；值一律走绑定参数，永不进入 SQL 文本。"""
    values = {
        "conversation_id": conversation_id,
        "status": status,
        "date_from": date_from,
        "date_to": date_to,
    }
    fragments: list[str] = []
    params: dict[str, Any] = {}
    for key, (fragment, param_name) in _TRACE_FILTERS.items():
        value = values[key]
        if value:
            fragments.append(fragment)
            params[param_name] = value
    return " AND ".join(["1=1", *fragments]), params


def _loads(raw: str | None) -> Any:
    """trace 的 input/output/metadata/tags 是 JSON 字符串；解析失败原样返回，不抛。"""
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:  # 历史行可能是非 JSON 文本，原样返回不抛
        return raw


class TraceRepository:
    @staticmethod
    async def list_traces(
        db: AsyncSession,
        page_no: int,
        page_size: int,
        conversation_id: str | None = None,
        status: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """trace 列表（含 span 计数 / 根 span 耗时 / 整体状态）。"""
        page = normalize_page(page_no, page_size)
        where_sql, params = _build_trace_where(conversation_id, status, date_from, date_to)

        total = (
            await db.execute(
                text(f"SELECT COUNT(*) FROM trace_observability t WHERE {where_sql}"), params
            )
        ).scalar() or 0

        rows = (
            await db.execute(
                text(
                    f"""
                    SELECT t.trace_id, t.conversation_id, t.exchange_id, t.root_span_id,
                           t.output, t.created_at, t.flushed_at,
                           (SELECT COUNT(*) FROM trace_observability_span s
                             WHERE s.trace_id = t.trace_id) AS span_count,
                           (SELECT MIN(s.duration_ms) FROM trace_observability_span s
                             WHERE s.trace_id = t.trace_id AND s.parent_span_id IS NULL) AS root_duration_ms,
                           (SELECT MAX(s.status) FROM trace_observability_span s
                             WHERE s.trace_id = t.trace_id) AS span_status
                    FROM trace_observability t
                    WHERE {where_sql}
                    ORDER BY t.created_at DESC
                    LIMIT :limit OFFSET :offset
                    """
                ),
                {**params, "limit": page.page_size, "offset": page.offset},
            )
        ).mappings()

        records = [
            {
                "traceId": r["trace_id"],
                "conversationId": r["conversation_id"],
                "exchangeId": r["exchange_id"],
                "spanCount": r["span_count"] or 0,
                "durationMs": float(r["root_duration_ms"]) if r["root_duration_ms"] else None,
                "status": r["span_status"] or "ok",
                "outputPreview": (r["output"] or "")[:300],
                "createdAt": r["created_at"].isoformat() if r["created_at"] else None,
            }
            for r in rows
        ]
        return records, int(total)

    @staticmethod
    async def trace_stats(db: AsyncSession, today_start: Any) -> dict[str, Any]:
        """列表页顶部的关键指标卡片。"""
        row = (
            (
                await db.execute(
                    text(
                        """
                        SELECT
                          (SELECT COUNT(*) FROM trace_observability) AS total_traces,
                          (SELECT COUNT(*) FROM trace_observability
                            WHERE created_at >= :today_start) AS today_traces,
                          (SELECT COUNT(DISTINCT trace_id) FROM trace_observability_span
                            WHERE status = 'error') AS error_traces,
                          (SELECT ROUND(AVG(duration_ms), 1) FROM trace_observability_span
                            WHERE parent_span_id IS NULL) AS avg_root_duration_ms
                        """
                    ),
                    {"today_start": today_start},
                )
            )
            .mappings()
            .first()
        )
        stats_row: dict[str, Any] = dict(row) if row else {}
        return {
            "totalTraces": stats_row.get("total_traces") or 0,
            "todayTraces": stats_row.get("today_traces") or 0,
            "errorTraces": stats_row.get("error_traces") or 0,
            "avgRootDurationMs": float(stats_row.get("avg_root_duration_ms") or 0),
        }

    @staticmethod
    async def get_trace(db: AsyncSession, trace_id: str) -> dict[str, Any] | None:
        row = (
            (
                await db.execute(
                    text(
                        """
                        SELECT trace_id, conversation_id, exchange_id, session_id, root_span_id,
                               input, output, metadata, tags, created_at, flushed_at
                        FROM trace_observability WHERE trace_id = :trace_id
                        """
                    ),
                    {"trace_id": trace_id},
                )
            )
            .mappings()
            .first()
        )
        if not row:
            return None
        return {
            "traceId": row["trace_id"],
            "conversationId": row["conversation_id"],
            "exchangeId": row["exchange_id"],
            "sessionId": row["session_id"],
            "rootSpanId": row["root_span_id"],
            "input": _loads(row["input"]),
            "output": _loads(row["output"]),
            "metadata": _loads(row["metadata"]),
            "tags": _loads(row["tags"]),
            "createdAt": row["created_at"].isoformat() if row["created_at"] else None,
            "flushedAt": row["flushed_at"].isoformat() if row["flushed_at"] else None,
        }

    @staticmethod
    async def list_spans(db: AsyncSession, trace_id: str) -> list[dict[str, Any]]:
        rows = (
            await db.execute(
                text(
                    """
                    SELECT span_id, parent_span_id, kind, name, status,
                           started_at, ended_at, duration_ms, input, output
                    FROM trace_observability_span
                    WHERE trace_id = :trace_id
                    ORDER BY started_at ASC
                    """
                ),
                {"trace_id": trace_id},
            )
        ).mappings()
        return [
            {
                "spanId": s["span_id"],
                "parentSpanId": s["parent_span_id"],
                "kind": s["kind"],
                "name": s["name"],
                "status": s["status"],
                "startedAt": s["started_at"].isoformat() if s["started_at"] else None,
                "endedAt": s["ended_at"].isoformat() if s["ended_at"] else None,
                "durationMs": s["duration_ms"],
                "input": _loads(s["input"]),
                "output": _loads(s["output"]),
            }
            for s in rows
        ]

    @staticmethod
    async def list_scores(db: AsyncSession, trace_id: str) -> list[dict[str, Any]]:
        rows = (
            await db.execute(
                text(
                    """
                    SELECT score_id, span_id, metric_name, value, reason, created_at
                    FROM trace_observability_score
                    WHERE trace_id = :trace_id
                    ORDER BY created_at ASC
                    """
                ),
                {"trace_id": trace_id},
            )
        ).mappings()
        return [
            {
                "scoreId": s["score_id"],
                "spanId": s["span_id"],
                "metricName": s["metric_name"],
                "value": float(s["value"]) if s["value"] is not None else None,
                "reason": s["reason"],
                "createdAt": s["created_at"].isoformat() if s["created_at"] else None,
            }
            for s in rows
        ]


__all__ = ["TraceRepository"]
