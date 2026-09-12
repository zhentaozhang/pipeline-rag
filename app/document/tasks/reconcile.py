"""索引对账任务：清理 PG / ES / Neo4j 中 MySQL 已不存在的文档残留。

与 cleanup-orphan-documents 的分工见
docs/engineering-notes.md「app/document/tasks/reconcile.py」。
"""

import asyncio
from typing import Any

import structlog

from app.celery_app import celery_app, run_async

logger = structlog.get_logger(__name__)


async def _collect_mysql_document_ids() -> set[int]:
    """MySQL 有效文档内部 id 集合"""
    from sqlalchemy import select

    from app.db.models.document import Document
    from app.document.tasks._base import _get_mysql_session

    async with _get_mysql_session() as db:
        rows = (await db.execute(select(Document.id))).scalars().all()
    return set(rows)


def _compute_orphans(stored_ids: set[int], valid_ids: set[int]) -> list[int]:
    """孤儿 = 存储中存在但 MySQL 已不存在的 id（纯逻辑，可单测）"""
    return sorted(stored_ids - valid_ids)


async def _reconcile_pg(valid_ids: set[int]) -> dict:
    """PG 向量表：pipeline_rag_document_embedding.document_id"""
    from app.infra.pg import fetch

    rows = await fetch("SELECT DISTINCT document_id FROM pipeline_rag_document_embedding")
    stored = {r["document_id"] for r in rows}
    orphans = _compute_orphans(stored, valid_ids)
    removed = 0
    for i in range(0, len(orphans), 100):
        batch = orphans[i : i + 100]
        await fetch(
            "DELETE FROM pipeline_rag_document_embedding WHERE document_id = ANY($1::bigint[])",
            batch,
        )
        removed += len(batch)
    return {"stored": len(stored), "orphans": len(orphans), "removed": removed}


async def _es_all_document_ids(index: str) -> set[int]:
    """聚合取某 ES 索引的全部 documentId"""
    from app.infra.es import get_es, get_es_breaker

    es = get_es()
    try:
        async with get_es_breaker():
            resp = await es.search(
                index=index,
                body={
                    "size": 0,
                    "aggs": {"docs": {"terms": {"field": "documentId", "size": 10000}}},
                },
            )
    except Exception as e:
        logger.warning("es terms agg failed", index=index, error=str(e))
        return set()
    buckets = resp.get("aggregations", {}).get("docs", {}).get("buckets", [])
    return {b.get("key") for b in buckets if isinstance(b.get("key"), int)}


async def _reconcile_es(index: str, valid_ids: set[int], extra_filter: dict | None = None) -> dict:
    """ES 索引：documentId 不在有效集 → delete_by_query"""
    from app.infra.es import get_es, get_es_breaker

    stored = await _es_all_document_ids(index)
    orphans = _compute_orphans(stored, valid_ids)
    removed = 0
    if orphans:
        es = get_es()
        for doc_id in orphans:
            filter_clauses: list[dict] = [{"term": {"documentId": int(doc_id)}}]
            if extra_filter:
                filter_clauses.append(extra_filter)
            try:
                async with get_es_breaker():
                    await es.delete_by_query(
                        index=index,
                        body={"query": {"bool": {"filter": filter_clauses}}},
                        refresh=True,
                    )
                removed += 1
            except Exception as e:
                logger.warning("es delete orphan failed", index=index, doc_id=doc_id, error=str(e))
    return {"stored": len(stored), "orphans": len(orphans), "removed": removed}


async def _reconcile_neo4j(valid_ids: set[int]) -> dict:
    """Neo4j 图谱：Document 节点 documentId 不在有效集 → 清理（仅启用时执行）"""
    from app.config import get_settings

    if not get_settings().neo4j.enabled:
        return {"stored": 0, "orphans": 0, "removed": 0, "skipped": True}
    try:
        from typing import Any

        from app.infra.neo4j import get_neo4j

        driver: Any = get_neo4j()
        async with driver.session() as session:
            result = await session.run("MATCH (n:Document) RETURN DISTINCT n.documentId AS id")
            stored = {int(r["id"]) for r in await result.data() if r.get("id") is not None}
        orphans = _compute_orphans(stored, valid_ids)
        removed = 0
        if orphans:
            async with driver.session() as session:
                for doc_id in orphans:
                    await session.run(
                        "MATCH (n) WHERE (n:Document OR n:Section OR n:Item) "
                        "AND n.documentId = $documentId DETACH DELETE n",
                        documentId=doc_id,
                    )
                    removed += 1
        return {"stored": len(stored), "orphans": len(orphans), "removed": removed}
    except Exception as e:
        logger.warning("neo4j reconcile failed", error=str(e))
        return {"stored": 0, "orphans": 0, "removed": 0, "error": str(e)}


# ---------------------------------------------------------------- B4-6 覆盖补齐
# 下面三个维度只报告（日志 + 报告字段），不自动删除：
# 缺失/残留是否为 bug 还是产品预期（如手动下线、灰度回滚）需要业务口径，
# 自动删可能造成不可恢复的数据丢失。


def _compute_chunk_count_gaps(
    mysql_counts: dict[int, int], es_counts: dict[int, int]
) -> dict[str, dict[int, int]]:
    """chunk 条数对账（纯逻辑，可单测）。

    - missing_in_es：MySQL 有 chunk 而 ES 条数更少/为零 ⇒ 检索漏召回
    - missing_in_mysql：ES 有 chunk 而 MySQL 无该文档记录 ⇒ 检索返回已下线内容
    """
    missing_in_es = {
        doc_id: mysql_count - es_counts.get(doc_id, 0)
        for doc_id, mysql_count in mysql_counts.items()
        if mysql_count > es_counts.get(doc_id, 0)
    }
    missing_in_mysql = {
        doc_id: es_count for doc_id, es_count in es_counts.items() if doc_id not in mysql_counts
    }
    return {"missing_in_es": missing_in_es, "missing_in_mysql": missing_in_mysql}


def _compute_minio_residuals(stored_objects: set[str], known_objects: set[str]) -> list[str]:
    """MinIO 残留 = bucket 里存在但 MySQL 无任何字段引用的对象（纯逻辑，可单测）"""
    return sorted(stored_objects - known_objects)


async def _mysql_chunk_counts() -> dict[int, int]:
    """MySQL 侧：每个文档的 chunk 条数（pipeline_rag_document_chunk）"""
    from sqlalchemy import func, select

    from app.db.models.document import DocumentChunk
    from app.document.tasks._base import _get_mysql_session

    async with _get_mysql_session() as db:
        rows = (
            await db.execute(
                select(DocumentChunk.document_id, func.count()).group_by(DocumentChunk.document_id)
            )
        ).all()
    return {int(doc_id): int(count) for doc_id, count in rows if doc_id is not None}


async def _es_document_counts(index: str) -> dict[int, int]:
    """ES 侧：每个 documentId 的文档条数（terms agg 的 doc_count）"""
    from app.infra.es import get_es, get_es_breaker

    es = get_es()
    try:
        async with get_es_breaker():
            resp = await es.search(
                index=index,
                body={
                    "size": 0,
                    "aggs": {"docs": {"terms": {"field": "documentId", "size": 10000}}},
                },
            )
    except Exception as e:
        logger.warning("es terms agg failed", index=index, error=str(e))
        return {}
    buckets = resp.get("aggregations", {}).get("docs", {}).get("buckets", [])
    return {
        int(b["key"]): int(b.get("doc_count") or 0)
        for b in buckets
        if isinstance(b.get("key"), int)
    }


async def _reconcile_chunk_counts(valid_ids: set[int]) -> dict:
    """chunk 条数对账：MySQL chunk 表 ↔ ES chunk 索引（双向差集，只报告）"""
    from app.infra.es import CHUNK_INDEX

    mysql_counts = {d: c for d, c in (await _mysql_chunk_counts()).items() if d in valid_ids}
    es_counts = {
        d: c for d, c in (await _es_document_counts(CHUNK_INDEX)).items() if d in valid_ids
    }
    gaps = _compute_chunk_count_gaps(mysql_counts, es_counts)
    report = {
        "mysql_documents": len(mysql_counts),
        "es_documents": len(es_counts),
        "mysql_chunks": sum(mysql_counts.values()),
        "es_chunks": sum(es_counts.values()),
        "missing_in_es": gaps["missing_in_es"],
        "missing_in_mysql": gaps["missing_in_mysql"],
        "missing_in_es_total": sum(gaps["missing_in_es"].values()),
        "missing_in_mysql_total": sum(gaps["missing_in_mysql"].values()),
        "removed": 0,
    }
    if report["missing_in_es_total"] or report["missing_in_mysql_total"]:
        logger.warning(
            "chunk count mismatch",
            missing_in_es_total=report["missing_in_es_total"],
            missing_in_mysql_total=report["missing_in_mysql_total"],
            missing_in_es_docs=len(gaps["missing_in_es"]),
            missing_in_mysql_docs=len(gaps["missing_in_mysql"]),
        )
    return report


def _list_bucket_objects() -> set[str]:
    """同步扫 bucket 内全部对象名（调用方用 asyncio.to_thread 包一层）"""
    from app.config import get_settings
    from app.infra.minio import get_minio

    client = get_minio()
    bucket = get_settings().minio.bucket
    return {
        obj.object_name
        for obj in client.list_objects(bucket, recursive=True)
        if getattr(obj, "object_name", None)
    }


async def _mysql_referenced_objects() -> set[str]:
    """MySQL 引用的对象名：原文件 object_name + 解析文本 parse_text_path"""
    from sqlalchemy import select

    from app.db.models.document import Document
    from app.document.tasks._base import _get_mysql_session

    async with _get_mysql_session() as db:
        rows = (await db.execute(select(Document.object_name, Document.parse_text_path))).all()
    known: set[str] = set()
    for object_name, parse_text_path in rows:
        if object_name:
            known.add(object_name)
        if parse_text_path:
            known.add(parse_text_path)
    return known


async def _reconcile_minio_residuals() -> dict:
    """MinIO 残留对象（MySQL 无记录）检测：只报告，不删除"""
    try:
        stored = await asyncio.to_thread(_list_bucket_objects)
        known = await _mysql_referenced_objects()
    except Exception as e:
        logger.warning("minio reconcile failed", error=str(e))
        return {"stored": 0, "residuals": 0, "sample": [], "removed": 0, "error": str(e)}
    residues = _compute_minio_residuals(stored, known)
    report = {
        "stored": len(stored),
        "residuals": len(residues),
        "sample": residues[:20],
        "removed": 0,
    }
    if residues:
        logger.warning("minio residual objects", count=len(residues), sample=report["sample"])
    return report


def _record_reconcile_metrics(chunk_counts: dict, minio_residuals: dict) -> None:
    """把对账差距转成指标（B4-6）：报告只存在于日志里就等于没人会看。

    指标失败不得影响对账本身，故整段吞异常只告警。
    """
    try:
        from app.observability.metrics import (
            DOCUMENT_RECONCILE_DOCUMENTS,
            DOCUMENT_RECONCILE_GAP_TOTAL,
        )

        DOCUMENT_RECONCILE_DOCUMENTS.labels(store="es_chunk").set(
            int(chunk_counts.get("es_documents", 0) or 0)
        )
        DOCUMENT_RECONCILE_DOCUMENTS.labels(store="minio").set(
            int(minio_residuals.get("stored", 0) or 0)
        )
        for kind, total_key in (
            ("missing_in_es", "missing_in_es_total"),
            ("missing_in_mysql", "missing_in_mysql_total"),
        ):
            gap = int(chunk_counts.get(total_key, 0) or 0)
            if gap:
                DOCUMENT_RECONCILE_GAP_TOTAL.labels(store="es_chunk", kind=kind).inc(gap)
        residuals = int(minio_residuals.get("residuals", 0) or 0)
        if residuals:
            DOCUMENT_RECONCILE_GAP_TOTAL.labels(store="minio", kind="residual_object").inc(
                residuals
            )
    except Exception as e:  # pragma: no cover - 指标不可用时不得影响对账
        logger.warning("reconcile metrics failed", error=str(e))


@celery_app.task(name="document.reconcile_indexes")
def reconcile_indexes() -> dict:
    """索引对账入口：清理各存储孤儿文档（P1-2）"""

    async def _do() -> dict[str, Any]:
        from app.infra.es import CHUNK_INDEX, NAVIGATION_INDEX
        from app.infra.route_indexer import ROUTE_INDEX

        valid_ids = await _collect_mysql_document_ids()
        # B4-6：对账差距先进指标，再拼报告（report 里保留明细供排查）
        chunk_counts = await _reconcile_chunk_counts(valid_ids)
        minio_residuals = await _reconcile_minio_residuals()
        _record_reconcile_metrics(chunk_counts, minio_residuals)
        report: dict[str, Any] = {
            "mysql_documents": len(valid_ids),
            "pg": await _reconcile_pg(valid_ids),
            "es_chunk": await _reconcile_es(CHUNK_INDEX, valid_ids),
            "es_navigation": await _reconcile_es(NAVIGATION_INDEX, valid_ids),
            "es_route": await _reconcile_es(
                ROUTE_INDEX, valid_ids, extra_filter={"term": {"entityType": "DOCUMENT"}}
            ),
            "neo4j": await _reconcile_neo4j(valid_ids),
            # B4-6：只报告，不计入 total_removed（不删除任何数据）
            "chunk_counts": chunk_counts,
            "minio_residuals": minio_residuals,
        }
        total_removed = (
            report["pg"]["removed"]
            + report["es_chunk"]["removed"]
            + report["es_navigation"]["removed"]
            + report["es_route"]["removed"]
            + report["neo4j"]["removed"]
        )
        report["total_removed"] = total_removed
        logger.info("index reconcile done", report=report)
        return report

    return run_async(_do())


@celery_app.task(name="document.import_web")
def import_web_documents() -> dict:
    """网页数据源导入（P3-3）：发现站点页面 → 抓取转 Markdown → 触发文档流水线"""

    async def _do() -> dict:
        from app.document.connectors.web_connector import import_from_web

        return await import_from_web()

    return run_async(_do())


@celery_app.task(name="document.import_s3")
def import_s3_documents() -> dict:
    """S3 数据源导入（P3-3）：扫描 bucket → 下载 → 触发文档流水线"""

    async def _do() -> dict:
        from app.document.connectors.s3_connector import import_from_s3

        return await import_from_s3()

    return run_async(_do())


@celery_app.task(name="observability.cleanup_traces")
def cleanup_traces() -> dict:
    """trace 三表保留期清理（第三轮 #5，004 遗留）：按 created_at 删除 retention_days 前的数据。

    注意删除顺序（外键）：score → span → trace。
    """

    async def _do() -> dict:
        from sqlalchemy import text

        from app.config import get_settings
        from app.db.session import get_session_factory

        settings = get_settings()
        retention_days = settings.observability.retention_days
        if retention_days <= 0:
            return {"status": "skipped", "reason": "retention_days<=0"}

        sf = get_session_factory()
        if sf is None:
            raise RuntimeError("Session factory not initialized")
        from sqlalchemy import CursorResult

        async with sf() as db:
            removed = 0
            # 1. 删除关联到过期 trace 的 score 子表
            res_score = await db.execute(
                text(
                    "DELETE FROM trace_observability_score WHERE trace_id IN ("
                    "  SELECT trace_id FROM trace_observability WHERE created_at < DATE_SUB(NOW(), INTERVAL :days DAY)"
                    ")"
                ),
                {"days": retention_days},
            )
            if isinstance(res_score, CursorResult):
                removed += res_score.rowcount or 0

            # 2. 删除关联到过期 trace 的 span 子表
            res_span = await db.execute(
                text(
                    "DELETE FROM trace_observability_span WHERE trace_id IN ("
                    "  SELECT trace_id FROM trace_observability WHERE created_at < DATE_SUB(NOW(), INTERVAL :days DAY)"
                    ")"
                ),
                {"days": retention_days},
            )
            if isinstance(res_span, CursorResult):
                removed += res_span.rowcount or 0

            # 3. 删除过期的 trace 主表
            res_trace = await db.execute(
                text(
                    "DELETE FROM trace_observability WHERE created_at < DATE_SUB(NOW(), INTERVAL :days DAY)"
                ),
                {"days": retention_days},
            )
            if isinstance(res_trace, CursorResult):
                removed += res_trace.rowcount or 0

            await db.commit()
            return {"status": "ok", "removed": removed}

    return run_async(_do())
