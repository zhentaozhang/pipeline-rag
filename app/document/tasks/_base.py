"""
Celery 异步任务定义 — 文档处理流水线

任务链：parse → chunk → vectorize → index → profile（每步独立日志+状态追踪）
"""

# ── Worker 进程共享事件循环 ────────────────────────────────────────────────
# Celery prefork 每个子进程一个事件循环，只 stop 不 close，保证连接池中的
# aiomysql/asyncpg 连接始终绑定到同一个循环，避免 "Future attached to a
# different loop" 错误。
import asyncio
import contextlib

import structlog
from celery.signals import worker_process_init

from app.common.enums import (
    DocumentLogLevelEnum,
    DocumentOperatorTypeEnum,
    DocumentParseStatusEnum,
    DocumentPipelineStageEnum,
    DocumentTaskEventTypeEnum,
    DocumentTaskStageEnum,
    DocumentTaskStatusEnum,
)
from app.infra.worker_loop import ensure_worker_loop, run_async

logger = structlog.get_logger(__name__)


# ── Worker 子进程初始化（fork 之后执行）────────────────────────────────────
@worker_process_init.connect
def _on_worker_process_init(**kwargs) -> None:
    """在每个 prefork 子进程启动时初始化共享事件循环 + 所有基础设施。

    必须在子进程中执行（不能用模块级 import 代码），因为父进程 import 模块后
    fork，子进程继承的事件循环 selector fd 无效 → OSError: Bad file descriptor。
    worker_process_init 信号在 fork 之后触发，此时子进程的内存是干净的。
    """
    from app.db.session import get_session_factory, init_db
    from app.infra.es import _es as es_client
    from app.infra.es import init_es
    from app.infra.minio import init_minio
    from app.infra.pg import async_session_maker as pg_factory
    from app.infra.pg import init_pg

    ensure_worker_loop()
    if get_session_factory() is None:
        run_async(init_db())
    if pg_factory is None:
        run_async(init_pg())
    if es_client is None:
        run_async(init_es())
    # MinIO 客户端是同步的，在子进程中也需要重新初始化
    init_minio()


def _safe_dispatch(coro):
    """安全调度协程：若当前事件循环已在运行则通过 create_task 调度，否则使用 run_async 同步等待"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop and loop.is_running():
        return loop.create_task(coro)
    return run_async(coro)


def _save_log(
    doc_id: str,
    task_id: str,
    stage_type: int,
    event_type: int,
    log_level: int,
    operator_type: int,
    operator_id: str,
    content: str,
    detail: dict | None,
) -> None:
    """同步封装 save_log — 将外部 doc_id 解析为内部 document_id"""

    async def _do():
        from sqlalchemy import select

        from app.db.models.document import Document as DocModel
        from app.document.services.document_async_service import save_log

        async with _get_mysql_session() as db:
            # doc_id 是外部字符串 ID，需要解析为内部整数 document_id
            row = await db.execute(select(DocModel.id).where(DocModel.doc_id == doc_id))
            internal_id = row.scalar_one_or_none()
            doc_int = internal_id if internal_id is not None else 0
            await save_log(
                db,
                task_id,
                doc_int,
                stage_type,
                event_type,
                log_level,
                operator_type,
                operator_id,
                content,
                detail,
            )
            await db.commit()

    _safe_dispatch(_do())


def _get_mysql_session():
    """获取 MySQL async session（pool 已在模块加载时初始化）"""
    from app.db.session import get_session_factory

    session_factory = get_session_factory()
    if session_factory is None:
        raise RuntimeError("MySQL session factory not initialized. Call init_db() first.")
    return session_factory()


def _record_task(doc_id: str, stage: str, task_id: str, status: int = 1) -> None:
    async def _do():
        from app.document.services.document_async_service import record_task

        async with _get_mysql_session() as db:
            await record_task(db, doc_id, stage, task_id, status)
            await db.commit()

    _safe_dispatch(_do())


def _task_failed(task_self, doc_id: str, stage: int, fail_message: str, exc: Exception) -> None:
    """Celery 任务失败通用处理：日志 + 补偿清理 + 状态更新 + 重试"""
    with contextlib.suppress(Exception):
        _save_log(
            doc_id,
            task_self.request.id,
            stage,
            DocumentTaskEventTypeEnum.FAILED.value,
            DocumentLogLevelEnum.ERROR.value,
            DocumentOperatorTypeEnum.SYSTEM.value,
            "system",
            fail_message,
            {"error": str(exc)},
        )
    with contextlib.suppress(Exception):
        _compensate(doc_id, stage)
    with contextlib.suppress(Exception):
        # 失败态与 stage 解耦：无论哪一步失败都落 PARSE_FAILED/FAILED，cleanup 与 retry 同口径
        _update_document_failed(doc_id, f"{fail_message}：{exc}")
    with contextlib.suppress(Exception):
        _update_task_status(task_self.request.id, DocumentTaskStatusEnum.FAILED.value, str(exc))
    task_self.retry(exc=exc)


def _update_task_status(task_id: str, status: int, error_msg: str | None = None) -> None:
    async def _do():
        from app.document.services.document_async_service import update_status

        async with _get_mysql_session() as db:
            await update_status(db, task_id, status, error_msg)
            await db.commit()

    _safe_dispatch(_do())


# ── 流水线阶段追踪 ──────────────────────────────────────────────────────────


def _update_pipeline_stage(doc_id: str, stage: int) -> None:
    async def _do():
        from sqlalchemy import update

        from app.db.models.document import Document as DocModel

        async with _get_mysql_session() as db, db.begin():
            await db.execute(
                update(DocModel).where(DocModel.doc_id == doc_id).values(pipeline_stage=stage)
            )

    _safe_dispatch(_do())


# ── 补偿清理 ─────────────────────────────────────────────────────────────────


TASK_STAGE_MAP: dict[str, int | None] = {
    "document.parse": DocumentTaskStageEnum.CONTENT_PARSE.value,
    "document.chunk": DocumentTaskStageEnum.CHUNK_EXECUTE.value,
    "document.vectorize": DocumentTaskStageEnum.VECTORIZE.value,
    "document.index": DocumentTaskStageEnum.STORE_COMPLETE.value,
    "document.profile": None,
}


def _infer_stage(task_name: str) -> int | None:
    return TASK_STAGE_MAP.get(task_name)


# 失败阶段 → 该阶段「自己写入」的存储。补偿只允许清理这里列出的存储，严禁删上游产物：
# parse / chunk 的 MySQL 写入都在各自事务内完成（失败即回滚），没有需要补偿的存储。
_STORE_MYSQL_PARENT_BLOCKS = "mysql_parent_blocks"
_STORE_MYSQL_CHUNKS = "mysql_chunks"
_STORE_PG_EMBEDDING = "pg_embedding"
_STORE_PG_CHUNK = "pg_chunk"
_STORE_ES_CHUNK = "es_chunk"
_STORE_NEO4J = "neo4j"

STAGE_COMPENSATION_STORES: dict[int, frozenset[str]] = {
    DocumentTaskStageEnum.CONTENT_PARSE.value: frozenset(),
    DocumentTaskStageEnum.CHUNK_EXECUTE.value: frozenset({_STORE_MYSQL_PARENT_BLOCKS}),
    DocumentTaskStageEnum.VECTORIZE.value: frozenset(
        {_STORE_MYSQL_CHUNKS, _STORE_PG_EMBEDDING, _STORE_PG_CHUNK}
    ),
    DocumentTaskStageEnum.STORE_COMPLETE.value: frozenset({_STORE_ES_CHUNK, _STORE_NEO4J}),
}


def compensation_stores(failed_stage: int | None) -> frozenset[str]:
    """返回某失败阶段自己写入的存储集合；未知阶段返回空集（不做任何删除）"""
    if failed_stage is None:
        return frozenset()
    return STAGE_COMPENSATION_STORES.get(failed_stage, frozenset())


async def _update_document_failed_async(doc_id: str, error_msg: str) -> None:
    from sqlalchemy import update

    from app.db.models.document import Document as DocModel

    async with _get_mysql_session() as db, db.begin():
        await db.execute(
            update(DocModel)
            .where(DocModel.doc_id == doc_id)
            .values(
                parse_status=DocumentParseStatusEnum.PARSE_FAILED.value,
                pipeline_stage=DocumentPipelineStageEnum.FAILED.value,
                parse_error_msg=error_msg,
            )
        )


def _update_document_failed(doc_id: str, error_msg: str) -> None:
    _safe_dispatch(_update_document_failed_async(doc_id, error_msg))


async def _fetch_document_for_compensation(doc_id: str):
    """按 doc_id 取文档行（补偿只需要内部 id 与 doc_id）"""
    from sqlalchemy import select

    from app.db.models.document import Document

    async with _get_mysql_session() as db:
        return (
            await db.execute(select(Document).where(Document.doc_id == doc_id))
        ).scalar_one_or_none()


async def _compensate_async(doc_id: str, failed_stage: int | None) -> None:
    """补偿清理：只清理「该失败阶段自己写入的存储」，不删上游产物（P0-9）。

    失败态（parse_status=PARSE_FAILED / pipeline_stage=FAILED）由
    _update_document_failed 统一标记，这里不再回退 pipeline_stage —— 否则 parse 失败会被
    退回 INIT(0)，cleanup 扫不到、retry 又要求 PARSE_FAILED，文档永久卡在"解析中"（P0-10）。
    """
    stores = compensation_stores(failed_stage)
    if not stores:
        return

    from sqlalchemy import delete

    doc = await _fetch_document_for_compensation(doc_id)
    if doc is None:
        logger.warning("compensation skipped: document not found", doc_id=doc_id)
        return

    # chunk 阶段自己写入的 MySQL 父块（子块在 vectorize 阶段由 _save_mysql_document_chunks 写入）
    if _STORE_MYSQL_PARENT_BLOCKS in stores:
        from app.db.models.document import DocumentParentBlock

        async with _get_mysql_session() as db, db.begin():
            await db.execute(
                delete(DocumentParentBlock).where(DocumentParentBlock.document_id == doc.id)
            )

    # vectorize 阶段自己写入的 MySQL chunk 明细
    if _STORE_MYSQL_CHUNKS in stores:
        from app.db.models.document import DocumentChunk

        async with _get_mysql_session() as db, db.begin():
            await db.execute(delete(DocumentChunk).where(DocumentChunk.document_id == doc.id))

    # vectorize 阶段自己写入的 PG 向量与 PG chunk 明细
    if stores & {_STORE_PG_EMBEDDING, _STORE_PG_CHUNK}:
        from app.infra.pg import transaction as _pg_transaction

        async with _pg_transaction() as conn:
            if _STORE_PG_EMBEDDING in stores:
                await conn.execute(
                    "DELETE FROM pipeline_rag_document_embedding WHERE document_id = $1",
                    doc.id,
                )
            if _STORE_PG_CHUNK in stores:
                await conn.execute("DELETE FROM document_chunk WHERE doc_id = $1", doc_id)

    # index 阶段自己写入的 ES 正文索引
    if _STORE_ES_CHUNK in stores:
        from app.infra.es import CHUNK_INDEX, get_es

        try:
            es = get_es()
            await es.delete_by_query(
                index=CHUNK_INDEX,
                body={"query": {"term": {"documentId": doc.id}}},
                refresh=True,
                ignore_unavailable=True,
            )
        except Exception as e:
            logger.warning("es compensation delete_by_query failed", error=str(e), doc_id=doc_id)

    # index 阶段自己写入的 Neo4j 图谱
    if _STORE_NEO4J in stores:
        from app.config import get_settings

        if get_settings().neo4j.enabled:
            from app.infra.neo4j import get_neo4j

            driver = get_neo4j()
            if driver:
                async with driver.session() as session:
                    await session.run(
                        "MATCH (n) WHERE n.documentId = $doc_id "
                        "OR n.docId = $doc_uuid DETACH DELETE n",
                        doc_id=doc.id,
                        doc_uuid=doc.doc_id,
                    )


def _compensate(doc_id: str, failed_stage: int | None) -> None:
    """补偿清理：清除失败步骤及后续步骤的残留数据（兼容同步与异步上下文）"""
    if failed_stage is not None:
        _safe_dispatch(_compensate_async(doc_id, failed_stage))
