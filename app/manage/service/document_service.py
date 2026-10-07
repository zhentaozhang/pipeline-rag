"""文档管理编排：上传、删除、建索引、失败与重试。"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import structlog
from fastapi import UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.enums import (
    BusinessStatus,
    DocumentFileTypeEnum,
    DocumentIndexStatusEnum,
    DocumentLogLevelEnum,
    DocumentOperatorTypeEnum,
    DocumentParseStatusEnum,
    DocumentPipelineStageEnum,
    DocumentStorageTypeEnum,
    DocumentStrategyStatusEnum,
    DocumentTaskEventTypeEnum,
    DocumentTaskStageEnum,
    DocumentTaskStatusEnum,
    DocumentTaskTypeEnum,
)
from app.common.exceptions import ArgumentException, BaseCode, PipelineRAGFrameException
from app.common.timeutil import utc_now_naive
from app.common.utils import safe_int
from app.db.repositories.document_repository import STALE_TASK_HOURS, DocumentRepository
from app.db.repositories.knowledge_repository import KnowledgeRepository
from app.document.services.storage_service import delete_objects, upload_original_file
from app.document.tasks import trigger_document_pipeline
from app.infra.id_generator import next_id, next_id_int, next_id_str

if TYPE_CHECKING:
    from app.db.models.document import Document

logger = structlog.get_logger(__name__)


async def upload_document(
    db: AsyncSession,
    file: UploadFile,
    scope_code: str,
    title: str | None,
    tags: str | None,
    operator_id: str | None = None,
    tenant_id: str | None = None,
) -> dict:
    effective_tenant = (tenant_id or "default").strip() or "default"
    if not file or not file.filename:
        raise ValueError("Empty file content")

    original_file_name = re.sub(r"[^\w\-.]", "_", file.filename)

    file_ext = original_file_name.split(".")[-1].lower() if "." in original_file_name else ""
    supported_extensions = {
        "pdf",
        "doc",
        "docx",
        "txt",
        "md",
        "html",
        "ppt",
        "pptx",
        "xls",
        "xlsx",
        "csv",
    }
    if file_ext not in supported_extensions:
        raise ValueError(f"Unsupported file type: .{file_ext}")

    file_type = DocumentFileTypeEnum.__members__.get(file_ext.upper())
    file_type_code = file_type.value if file_type else 0

    max_size_bytes = 200 * 1024 * 1024  # 默认 200MB 上限防 OOM
    file_bytes = await file.read(max_size_bytes + 1)
    if not file_bytes:
        raise ValueError("Empty file content")
    if len(file_bytes) > max_size_bytes:
        raise ValueError(f"File size exceeds maximum limit of {max_size_bytes // (1024 * 1024)}MB")

    from app.db.models.document import Document as DocModel
    from app.db.models.document import DocumentTask

    # 知识域校验（限定当前租户）
    if tenant_id is None:
        scope = await KnowledgeRepository.get_scope_by_code(db, scope_code)
    else:
        scope = await KnowledgeRepository.get_scope_by_code(
            db, scope_code, tenant_id=effective_tenant
        )
    if scope_code and not scope:
        raise ValueError(f"Knowledge scope not found: {scope_code}")

    # 查重检测：若同知识域下已存在相同文件且构建成功，秒传复用已有文档，防止重复向量化污染
    from sqlalchemy import select

    dup_stmt = select(DocModel).where(
        DocModel.file_size == len(file_bytes),
        DocModel.original_file_name == original_file_name,
        DocModel.knowledge_scope_code == scope_code,
        DocModel.tenant_id == effective_tenant,
        DocModel.status == 1,
    )
    existing_doc = (await db.execute(dup_stmt)).scalars().first()
    if existing_doc and existing_doc.index_status == DocumentIndexStatusEnum.BUILD_SUCCESS.value:
        logger.info("identical document already exists, reusing", doc_id=existing_doc.doc_id)
        return {
            "docId": existing_doc.doc_id,
            "taskId": existing_doc.last_index_task_id or "",
            "status": "already_exists",
            "message": f"文档《{existing_doc.document_name}》在当前知识域下已完成构建，自动复用。",
            "parseStatus": existing_doc.parse_status,
            "strategyStatus": existing_doc.strategy_status,
            "indexStatus": existing_doc.index_status,
        }

    doc_id = next_id_str()
    doc_internal_id = next_id_int()

    stored_info = await upload_original_file(
        doc_id,
        original_file_name,
        file_bytes,
        file.content_type or "application/octet-stream",
        tenant_id=effective_tenant,
    )

    task_id_val = next_id_str()
    doc = DocModel(
        id=doc_internal_id,
        tenant_id=effective_tenant,
        doc_id=doc_id,
        document_name=title or original_file_name,
        original_file_name=original_file_name,
        file_type=file_type_code,
        mime_type=file.content_type or "application/octet-stream",
        file_size=len(file_bytes),
        storage_type=DocumentStorageTypeEnum.MINIO.value,
        bucket_name=stored_info.bucket_name,
        object_name=stored_info.object_name,
        object_url=stored_info.object_url,
        parse_status=DocumentParseStatusEnum.PARSING.value,
        strategy_status=DocumentStrategyStatusEnum.WAIT_RECOMMEND.value,
        index_status=DocumentIndexStatusEnum.WAIT_BUILD.value,
        char_count=0,
        token_count=0,
        knowledge_scope_code=scope_code,
        knowledge_scope_name=scope.scope_name if scope else "",
        business_category=None,
        document_tags=tags,
        status=BusinessStatus.YES.value,
    )
    op_id = safe_int(operator_id, default=None)
    task = DocumentTask(
        id=next_id(),
        task_id=task_id_val,
        doc_id=doc_id,
        task_type=str(DocumentTaskTypeEnum.PARSE_ROUTE.value),
        stage=str(DocumentTaskStageEnum.FILE_UPLOAD.value),
        status=DocumentTaskStatusEnum.NEW.value,
    )
    db.add(doc)
    db.add(task)
    await db.flush()

    from app.document.services.document_async_service import save_log

    await save_log(
        db,
        str(task.id),
        doc_internal_id,
        stage_type=DocumentTaskStageEnum.FILE_UPLOAD.value,
        event_type=DocumentTaskEventTypeEnum.COMPLETE.value,
        log_level=DocumentLogLevelEnum.INFO.value,
        operator_type=DocumentOperatorTypeEnum.USER.value
        if op_id
        else DocumentOperatorTypeEnum.SYSTEM.value,
        operator_id=operator_id or "system",
        content="文件上传完成，已进入解析与策略推荐队列。",
        detail={"originalFileName": original_file_name, "fileSize": len(file_bytes)},
    )
    task.status = DocumentTaskStatusEnum.SUCCESS.value
    await db.commit()

    try:
        trigger_document_pipeline(doc_id, stored_info.object_name)
    except Exception as e:
        # 补偿：MinIO 对象与 MySQL 行都已落地，但任务没进队列 —— 必须收敛成可重试的失败态，
        # 否则文档永远停在 PARSING（僵尸行）且 retry 拒绝它。
        logger.error("document pipeline trigger failed", doc_id=doc_id, error=str(e), exc_info=True)
        doc.parse_status = DocumentParseStatusEnum.PARSE_FAILED.value
        doc.pipeline_stage = DocumentPipelineStageEnum.FAILED.value
        doc.parse_error_msg = f"解析任务提交失败：{e}"
        await db.commit()
        raise PipelineRAGFrameException(
            BaseCode.SYSTEM_ERROR, "文档已保存，但解析任务提交失败，请稍后重试"
        ) from e

    return {
        "docId": doc_id,
        "taskId": task_id_val,
        "status": "pending",
        "parseStatus": doc.parse_status,
        "strategyStatus": doc.strategy_status,
        "indexStatus": doc.index_status,
    }


async def delete_document(db: AsyncSession, doc_id: str, tenant_id: str | None = None) -> None:
    if tenant_id is None:
        doc_row = await DocumentRepository.get_by_doc_id(db, doc_id)
    else:
        doc_row = await DocumentRepository.get_by_doc_id(db, doc_id, tenant_id=tenant_id)
    if not doc_row:
        raise ArgumentException("文档不存在")
    doc_internal_id = doc_row.id

    active_count = await DocumentRepository.get_active_task_count(db, doc_id)
    if active_count > 0:
        raise ArgumentException("当前文档存在进行中的任务，请等待任务结束后再删除。")

    # 2. Delete MinIO objects by specific names (objectName + parseTextPath)
    obj_names_to_delete = []
    if doc_row.object_name:
        obj_names_to_delete.append(doc_row.object_name)
    if doc_row.parse_text_path:
        obj_names_to_delete.append(doc_row.parse_text_path)
    if obj_names_to_delete:
        try:
            await delete_objects(obj_names_to_delete)
        except Exception as e:
            logger.warning("failed to delete minio objects", doc_id=doc_id, error=str(e))

    # 3. Delete PGVector
    from app.document.vectorizer import VectorizerService

    try:
        await VectorizerService().delete_doc(db, doc_id)
    except Exception as e:
        logger.warning("failed to delete pgvector", doc_id=doc_id, error=str(e))

    # 4. Delete ES keyword index + Neo4j
    from app.document.indexer import DocumentIndexer

    try:
        await DocumentIndexer().delete_doc(doc_id)
    except Exception as e:
        logger.warning("failed to delete es/neo4j", doc_id=doc_id, error=str(e))

    # 5. Delete ES navigation index
    from app.document.navigation_indexer import NavigationIndexer

    try:
        await NavigationIndexer().delete_doc(doc_id)
    except Exception as e:
        logger.warning("failed to delete navigation index", doc_id=doc_id, error=str(e))

    # 6. Delete ES knowledge route index
    from app.orchestrator.route_es_repository import ElasticsearchKnowledgeRouteIndexService

    try:
        await ElasticsearchKnowledgeRouteIndexService().delete_document_route(doc_id)
    except Exception as e:
        logger.warning("failed to delete route index", doc_id=doc_id, error=str(e))

    # 7. Delete DB records in cascade order
    try:
        await DocumentRepository.delete_profile_by_doc_id(db, doc_internal_id)
        await KnowledgeRepository.delete_topic_relations_by_doc_id(db, doc_internal_id)
        await DocumentRepository.delete_parent_blocks_by_doc_id(db, doc_internal_id)
        await DocumentRepository.delete_chunks_by_doc_id(db, doc_internal_id)
        await DocumentRepository.delete_structure_nodes_by_doc_id(db, doc_internal_id)
        await DocumentRepository.delete_task_logs_by_doc_id(db, doc_internal_id)
        await DocumentRepository.delete_strategy_steps_by_doc_id(db, doc_internal_id)
        await DocumentRepository.delete_tasks_by_doc_id(db, doc_id)
        await DocumentRepository.delete_super_tasks_by_doc_id(db, doc_internal_id)
        await DocumentRepository.delete_strategy_plans_by_doc_id(db, doc_internal_id)
        await DocumentRepository.delete_by_doc_id(db, doc_id)
        await db.commit()
    except Exception as e:
        await db.rollback()
        logger.error(
            "failed to cascade delete document db records, transaction rolled back",
            doc_id=doc_id,
            error=str(e),
            exc_info=True,
        )
        raise


async def create_index_task(
    db: AsyncSession, doc: Document, task_type: int | None = None, trigger_source: int = 2
) -> int:
    """创建索引构建任务记录，返回 task_id"""
    from app.common.enums import DocumentTaskStatusEnum, DocumentTaskTypeEnum
    from app.db.models.document import PipelineRAGDocumentTask as SuperTask
    from app.document.services.document_async_service import submit_pipeline

    task_id_val = next_id()
    task_record = SuperTask(
        id=next_id(),
        document_id=doc.id,
        plan_id=doc.current_plan_id,
        task_type=task_type or DocumentTaskTypeEnum.BUILD_INDEX.value,
        task_status=DocumentTaskStatusEnum.NEW.value,
        trigger_source=trigger_source,
        retry_count=0,
        start_time=utc_now_naive(),
        status=1,
    )
    db.add(task_record)
    await db.flush()
    await db.commit()

    if doc.object_name:
        await submit_pipeline(doc.doc_id, doc.object_name)

    return task_id_val


async def get_strategy_plan_by_doc_id(db: AsyncSession, doc_id: str) -> dict | None:
    plan = await DocumentRepository.get_strategy_plan_by_doc_id(db, doc_id)
    if not plan:
        return None
    pipeline_stages = []
    if plan.strategy_snapshot:
        import json

        try:
            snapshot = json.loads(plan.strategy_snapshot)
            pipeline_stages = snapshot if isinstance(snapshot, list) else []
        except json.JSONDecodeError:
            pipeline_stages = []
    return {
        "pipeline_stages": pipeline_stages,
        "plan_status": plan.plan_status,
        "recommend_reason": plan.recommend_reason,
    }


def is_failed_document(doc: Document) -> bool:
    """是否处于可重试的失败态（失败态与 pipeline_stage 解耦，cleanup/retry 同口径）"""
    return (
        doc.parse_status == DocumentParseStatusEnum.PARSE_FAILED.value
        or doc.index_status == DocumentIndexStatusEnum.BUILD_FAILED.value
        or doc.pipeline_stage == DocumentPipelineStageEnum.FAILED.value
    )


def is_stale_building_document(doc: Document, *, now: datetime | None = None) -> bool:
    """BUILDING 僵死判定：超过 STALE_TASK_HOURS 无更新 ⇒ 允许 retry 自救。

    index_status=BUILDING 是"已受理、流水线尚未回写终态"的中间态。worker 崩溃或队列
    丢消息时会永久停在 BUILDING，而 retry 只接受失败态 ⇒ 文档无法自救（B4-1）。
    阈值复用 cleanup 的 STALE_TASK_HOURS（2h），不新造超时口径；没有 updated_at
    证据时不判僵死，避免误伤刚提交的构建。
    """
    if doc.index_status != DocumentIndexStatusEnum.BUILDING.value:
        return False
    updated_at = getattr(doc, "updated_at", None)
    if not isinstance(updated_at, datetime):
        return False
    return (now or utc_now_naive()) - updated_at > timedelta(hours=STALE_TASK_HOURS)


async def mark_index_build_failed(db: AsyncSession, doc: Document, error: object) -> None:
    """索引构建提交失败兜底：把断头的 BUILDING 收敛成可重试的 BUILD_FAILED。

    调用方（POST /manage/document/index/build）在置 BUILDING 之后建任务/投递流水线
    任一步抛错都必须回写失败态，否则 UI 永久显示「构建中」且 retry 拒绝该文档。
    错误详情暂存 parse_error_msg：Document 表没有独立的 index_error_msg 列，
    新增列需要改 Document 模型并重建表（见 B4-1 报告）。
    """
    doc.index_status = DocumentIndexStatusEnum.BUILD_FAILED.value
    doc.parse_error_msg = f"索引构建任务提交失败：{error}"
    logger.error("index build submit failed", doc_id=doc.doc_id, error=str(error))
    try:
        await db.commit()
    except Exception:
        # 回写失败不能再盖掉调用链上的原始异常，只能留痕
        logger.error("index build failure persist failed", doc_id=doc.doc_id, exc_info=True)


async def retry_document(db: AsyncSession, doc_id: str, tenant_id: str | None = None) -> dict:
    if tenant_id is None:
        doc = await DocumentRepository.get_by_doc_id(db, doc_id)
    else:
        doc = await DocumentRepository.get_by_doc_id(db, doc_id, tenant_id=tenant_id)
    if not doc:
        raise ValueError("Document not found")
    # B4-1：除明确失败态外，停在 BUILDING 超过 STALE_TASK_HOURS 的僵死文档也可重试
    if not is_failed_document(doc) and not is_stale_building_document(doc):
        raise ValueError("Document is not in a failed state")
    if not doc.object_name:
        raise ValueError("Document source file not found, please re-upload")

    doc.parse_status = DocumentParseStatusEnum.PARSING.value
    doc.index_status = DocumentIndexStatusEnum.WAIT_BUILD.value
    doc.pipeline_stage = DocumentPipelineStageEnum.INIT.value
    doc.parse_error_msg = None
    await db.commit()

    try:
        trigger_document_pipeline(doc_id, doc.object_name)
    except Exception as e:
        logger.error("document retry trigger failed", doc_id=doc_id, error=str(e), exc_info=True)
        doc.parse_status = DocumentParseStatusEnum.PARSE_FAILED.value
        doc.pipeline_stage = DocumentPipelineStageEnum.FAILED.value
        doc.parse_error_msg = f"解析任务提交失败：{e}"
        await db.commit()
        raise PipelineRAGFrameException(
            BaseCode.SYSTEM_ERROR, "文档解析任务提交失败，请稍后重试"
        ) from e

    logger.info("document retry triggered", doc_id=doc_id)
    return {"docId": doc_id, "status": "retry_triggered"}
