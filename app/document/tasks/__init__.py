"""
Celery 异步任务定义 — 文档处理流水线

任务链：parse → chunk → vectorize → index → profile（每步独立日志+状态追踪）
"""

from datetime import datetime

import structlog

from app.celery_app import celery_app, run_async
from app.common.enums import (
    DocumentParseStatusEnum,
    DocumentPipelineStageEnum,
    DocumentTaskStageEnum,
)
from app.common.timeutil import utc_now_naive
from app.db.repositories.document_repository import STALE_TASK_HOURS
from app.document.tasks._base import (
    _compensate_async,
    _get_mysql_session,
    _update_document_failed_async,
)
from app.document.tasks._chunk import task_chunk_document
from app.document.tasks._index import task_index_document
from app.document.tasks._parse import task_parse_document
from app.document.tasks._profile import task_generate_profile
from app.document.tasks._vectorize import task_vectorize_document
from app.document.tasks.reconcile import (
    cleanup_traces,
    import_s3_documents,
    import_web_documents,
    reconcile_indexes,
)

logger = structlog.get_logger(__name__)


# ── 孤儿文档清理 ──────────────────────────────────────────────────────────


def _stale_orphan_stmt(stale_threshold: datetime):
    """停滞/僵尸文档查询语句（cleanup 与 retry 同口径：失败态优先于 stage）。

    命中两类：
    1) 停留在中间处理态（PARSED=1 .. VECTORIZED=3）且超阈值未更新 —— 任务链断了；
    2) 已标记 PARSE_FAILED 但 stage 还没收敛成 FAILED —— 历史版本只回退 stage 的脏行。
    已成功（INDEXED=4 / PROFILED=5）或已收敛失败（FAILED=-1）的文档不会命中，避免误杀。
    """
    from sqlalchemy import and_, or_, select

    from app.db.models.document import Document as DocModel

    return (
        select(DocModel)
        .where(
            or_(
                DocModel.pipeline_stage.between(
                    DocumentPipelineStageEnum.PARSED.value,
                    DocumentPipelineStageEnum.VECTORIZED.value,
                ),
                and_(
                    DocModel.parse_status == DocumentParseStatusEnum.PARSE_FAILED.value,
                    or_(
                        DocModel.pipeline_stage.is_(None),
                        DocModel.pipeline_stage != DocumentPipelineStageEnum.FAILED.value,
                    ),
                ),
            ),
            DocModel.status == 1,
            DocModel.updated_at < stale_threshold,
        )
        .order_by(DocModel.id.desc())
        .limit(100)
    )


def _stale_task_row_stmt(cutoff: datetime):
    """陈旧任务行收敛语句（B0-4）。

    worker 崩溃（OOM / SIGKILL）时任务行永远停在 NEW/RUNNING，而删除文档的闸门
    （DocumentRepository.get_active_task_count）统计的正是这两个状态 ⇒ 文档永久不可删除。
    只按 updated_at 判定存活：任务每步都会更新行，updated_at 是唯一存活信号，
    阈值 2h 与文档停滞口径一致，不会误杀正在跑的长任务。
    """
    from sqlalchemy import update

    from app.common.enums import DocumentTaskStatusEnum
    from app.db.models.document import DocumentTask

    return (
        update(DocumentTask)
        .where(
            DocumentTask.status.in_(
                [DocumentTaskStatusEnum.NEW.value, DocumentTaskStatusEnum.RUNNING.value]
            ),
            DocumentTask.updated_at < cutoff,
        )
        .values(
            status=DocumentTaskStatusEnum.FAILED.value,
            error_msg=(
                f"任务超过 {STALE_TASK_HOURS} 小时无更新（疑似 worker 崩溃），"
                "定时清理已置为失败，可重新发起处理。"
            ),
            end_time=utc_now_naive(),
        )
    )


async def _close_stale_task_rows(db, cutoff: datetime) -> int:
    """把超阈值仍在 NEW/RUNNING 的任务行置为失败终态，返回受影响行数"""
    result = await db.execute(_stale_task_row_stmt(cutoff))
    return int(getattr(result, "rowcount", 0) or 0)


@celery_app.task(name="document.cleanup_orphans")
def cleanup_orphan_documents():
    """定时扫描停滞超时的文档，执行补偿 + 失败标记（避免误杀正常处理中的文档）"""

    async def _do():
        from datetime import timedelta

        # 仅针对超过 2 小时未更新的停滞/僵尸文档；INDEXED=4 说明主要索引已完成，严禁清理
        stale_threshold = utc_now_naive() - timedelta(hours=STALE_TASK_HOURS)
        async with _get_mysql_session() as db:
            # 1) 先关闭陈旧任务行：worker 崩溃留下的 NEW/RUNNING 行会永久挡住文档删除（B0-4）
            closed = await _close_stale_task_rows(db, stale_threshold)
            await db.commit()
            if closed:
                logger.warning("stale document task rows closed", count=closed)
            # 2) 再收敛停滞文档本身的状态
            rows = (await db.execute(_stale_orphan_stmt(stale_threshold))).scalars().all()

        for doc in rows:
            logger.warning(
                "stale orphaned document found, compensating",
                doc_id=doc.doc_id,
                stage=doc.pipeline_stage,
            )
            stage_map = {
                DocumentPipelineStageEnum.PARSED.value: DocumentTaskStageEnum.CHUNK_EXECUTE.value,
                DocumentPipelineStageEnum.CHUNKED.value: DocumentTaskStageEnum.VECTORIZE.value,
                DocumentPipelineStageEnum.VECTORIZED.value: DocumentTaskStageEnum.STORE_COMPLETE.value,
            }
            target_stage = stage_map.get(doc.pipeline_stage)
            if target_stage:
                await _compensate_async(doc.doc_id, target_stage)
            # 无论能否定位阶段，都必须收敛失败态：否则僵尸行永远停在"解析中"
            await _update_document_failed_async(
                doc.doc_id, "文档处理停滞超时(>2h)，系统已执行补偿清理。"
            )

    run_async(_do())


def trigger_document_pipeline(doc_id: str, file_path: str) -> str:
    """
    触发完整文档处理流水线（任务链）。
    返回流水线的首个任务 ID。
    """
    from celery import chain

    pipeline = chain(
        task_parse_document.s(doc_id, file_path),
        task_chunk_document.s(doc_id),
        task_vectorize_document.s(doc_id),
        task_index_document.s(doc_id),
        task_generate_profile.s(doc_id),
    )
    result = pipeline.apply_async()
    logger.info("document pipeline triggered", doc_id=doc_id, task_id=result.id)
    return result.id


__all__ = [
    "task_parse_document",
    "task_chunk_document",
    "task_vectorize_document",
    "task_index_document",
    "task_generate_profile",
    "trigger_document_pipeline",
    "cleanup_orphan_documents",
    "reconcile_indexes",
    "import_s3_documents",
    "cleanup_traces",
    "import_web_documents",
    "_compensate_async",
    "_stale_orphan_stmt",
    "_stale_task_row_stmt",
    "_close_stale_task_rows",
    "_update_document_failed_async",
    "celery_app",
]
