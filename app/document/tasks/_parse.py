"""Celery 任务：解析原始文档为结构化文本。"""

import structlog

from app.celery_app import celery_app, run_async
from app.common.enums import (
    DocumentPipelineStageEnum,
    DocumentTaskStageEnum,
    DocumentTaskStatusEnum,
)
from app.db.models.document import Document as DocModel
from app.document.tasks._base import (
    _get_mysql_session,
    _record_task,
    _save_log,
    _task_failed,
    _update_pipeline_stage,
    _update_task_status,
)

logger = structlog.get_logger(__name__)


@celery_app.task(
    bind=True,
    name="document.parse",
    max_retries=3,
    default_retry_delay=10,
)
def task_parse_document(self, doc_id: str, file_path: str) -> dict:
    """Step 1: 解析文档 → 提取纯文本 + 元信息 + 策略推荐"""
    from app.common.enums import (
        DocumentLogLevelEnum,
        DocumentOperatorTypeEnum,
        DocumentParseStatusEnum,
        DocumentStrategyStatusEnum,
        DocumentTaskEventTypeEnum,
    )
    from app.document.parser import DocumentParser

    logger.info("task parse started", doc_id=doc_id, task_id=self.request.id)
    _record_task(doc_id, "parse", self.request.id, DocumentTaskStatusEnum.RUNNING.value)
    _save_log(
        doc_id,
        self.request.id,
        DocumentTaskStageEnum.CONTENT_PARSE.value,
        DocumentTaskEventTypeEnum.START.value,
        DocumentLogLevelEnum.INFO.value,
        DocumentOperatorTypeEnum.SYSTEM.value,
        "system",
        "开始解析文档内容。",
        {"doc_id": doc_id, "file_path": file_path},
    )

    try:
        # 从 MinIO 下载文件到临时目录，因为 DocumentParser 需要本地路径
        # 若 file_path 本身就是本地有效文件，则直接解析，避免 MinIO 报错
        async def _download_and_parse():
            import os
            import tempfile

            if os.path.exists(file_path) and os.path.isfile(file_path):
                parser = DocumentParser()
                return await parser.parse(file_path)

            from app.infra.minio import download_bytes

            file_bytes = await download_bytes(file_path)
            suffix = os.path.splitext(file_path)[1] or ".tmp"
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
                tmp.write(file_bytes)
                tmp_path = tmp.name
            try:
                parser = DocumentParser()
                return await parser.parse(tmp_path)
            finally:
                os.unlink(tmp_path)

        async def _execute_full_parse():
            result = await _download_and_parse()
            if not result.text or not result.text.strip():
                raise ValueError(f"文档《{doc_id}》解析内容为空，未提取到有效文本")

            import os
            import tempfile

            from app.infra.minio import parsed_text_object_name, upload_file

            # 对象键统一由 parsed_text_object_name 生成：历史上这里写死
            # f"{doc_id}/parsed.txt"，让 MINIO_PARSED_TEXT_PREFIX 设了不生效，
            # 解析文本落在 bucket 根而不是 rag/parsed-text/ 下。
            text_path = parsed_text_object_name(doc_id)
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".txt", delete=False, encoding="utf-8"
            ) as tmp:
                tmp.write(result.text)
                tmp_path = tmp.name
            try:
                await upload_file(text_path, tmp_path, "text/plain")
            finally:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
            logger.info("parsed text saved to storage", doc_id=doc_id, path=text_path)

            structure_node_count = 0
            from sqlalchemy import update

            from app.document.services.document_structure_node_service import save_nodes

            async with _get_mysql_session() as session, session.begin():
                if result.nodes:
                    await save_nodes(session, doc_id, self.request.id, result.nodes)
                    structure_node_count = len(result.nodes)

                stmt = (
                    update(DocModel)
                    .where(DocModel.doc_id == doc_id)
                    .values(
                        parse_status=DocumentParseStatusEnum.PARSE_SUCCESS.value,
                        strategy_status=DocumentStrategyStatusEnum.RECOMMENDED.value,
                        char_count=result.char_count,
                        token_count=result.token_count,
                        structure_level=result.structure_level,
                        content_quality_level=result.content_quality_level,
                        parse_text_path=text_path,
                        parse_error_msg=None,
                        last_parse_task_id=self.request.id,
                        structure_node_count=structure_node_count,
                    )
                )
                await session.execute(stmt)

            return result, structure_node_count

        result, structure_node_count = run_async(_execute_full_parse())

        _save_log(
            doc_id,
            self.request.id,
            DocumentTaskStageEnum.CONTENT_PARSE.value,
            DocumentTaskEventTypeEnum.COMPLETE.value,
            DocumentLogLevelEnum.INFO.value,
            DocumentOperatorTypeEnum.SYSTEM.value,
            "system",
            "文档解析完成。",
            {"char_count": len(result.text), "structure_node_count": structure_node_count},
        )

        _update_task_status(self.request.id, DocumentTaskStatusEnum.SUCCESS.value)
        _update_pipeline_stage(doc_id, DocumentPipelineStageEnum.PARSED.value)
    except Exception as e:
        _task_failed(self, doc_id, DocumentTaskStageEnum.CONTENT_PARSE.value, "文档解析失败。", e)
        return {"doc_id": doc_id}

    # 策略推荐 + 自动确认（可选后处理，失败不影响主流程）
    from app.document.services.document_async_service import save_log as _save_log_fn

    async def _recommend_and_confirm_strategy():
        doc_internal_id: int | None = None
        try:
            from sqlalchemy import select as sa_select

            from app.db.models.document import DocumentStrategyPlan
            from app.document.services.document_strategy_service import (
                confirm_strategy,
                recommend_strategy,
            )

            async with _get_mysql_session() as session, session.begin():
                await recommend_strategy(session, doc_id)
            async with _get_mysql_session() as session, session.begin():
                doc_row = await session.execute(
                    sa_select(DocModel.id).where(DocModel.doc_id == doc_id)
                )
                doc_internal_id = doc_row.scalar_one_or_none()
                if doc_internal_id:
                    plan_row = await session.execute(
                        sa_select(DocumentStrategyPlan.id)
                        .where(DocumentStrategyPlan.document_id == doc_internal_id)
                        .order_by(DocumentStrategyPlan.id.desc())
                        .limit(1)
                    )
                    plan_id = plan_row.scalar_one_or_none()
                    if plan_id:
                        await confirm_strategy(session, doc_id, plan_id, 0)
            async with _get_mysql_session() as db:
                await _save_log_fn(
                    db,
                    self.request.id,
                    doc_internal_id or 0,
                    DocumentTaskStageEnum.STRATEGY_ROUTE.value,
                    DocumentTaskEventTypeEnum.RECOMMEND_STRATEGY.value,
                    DocumentLogLevelEnum.INFO.value,
                    DocumentOperatorTypeEnum.SYSTEM.value,
                    "system",
                    "系统已生成并自动确认推荐策略。",
                    {"doc_id": doc_id},
                )
                await db.commit()
        except Exception as e:
            logger.error("strategy recommendation failed", error=str(e), exc_info=True)

    run_async(_recommend_and_confirm_strategy())

    return {
        "doc_id": doc_id,
        "text": result.text,
        "metadata": result.metadata,
        "file_type": result.file_type,
    }
