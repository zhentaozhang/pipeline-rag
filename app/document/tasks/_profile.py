"""Celery 任务：生成文档画像（摘要、标签、适用问题）。"""

from typing import Any

import structlog

from app.celery_app import celery_app, run_async
from app.common.enums import DocumentPipelineStageEnum, DocumentTaskStatusEnum
from app.document.tasks._base import (
    _get_mysql_session,
    _record_task,
    _update_pipeline_stage,
    _update_task_status,
)

logger = structlog.get_logger(__name__)


@celery_app.task(
    bind=True,
    name="document.profile",
    max_retries=2,
    default_retry_delay=10,
)
def task_generate_profile(self, index_result: dict, doc_id: str) -> dict:
    """Step 5: 流水线结束自动生成文档画像"""
    logger.info("task profile started", doc_id=doc_id, task_id=self.request.id)
    _record_task(doc_id, "profile", self.request.id, DocumentTaskStatusEnum.RUNNING.value)

    async def _do_generate() -> dict[str, Any]:
        from app.document.services.document_profile_service import generate_profile
        from app.infra.pg import init_pg

        await init_pg()
        try:
            # 统一走 download_parsed_text：按 MINIO_PARSED_TEXT_PREFIX 取，
            # 未命中回退历史无前缀键（线上已有一批老对象）。
            from app.infra.minio import download_parsed_text

            text_bytes = await download_parsed_text(doc_id)
            if not text_bytes:
                logger.warning("no parsed text available for profile", doc_id=doc_id)
                return {"doc_id": doc_id, "profile_status": "skipped"}

            async with _get_mysql_session() as db:
                await generate_profile(db, doc_id, text_bytes.decode("utf-8", errors="replace"))

            logger.info("profile generation completed", doc_id=doc_id)
            return {"doc_id": doc_id, "profile_status": "completed"}
        except Exception as e:
            logger.error("profile generation failed", doc_id=doc_id, error=str(e), exc_info=True)
            return {"doc_id": doc_id, "profile_status": "failed", "error": str(e)}

    try:
        result = run_async(_do_generate())
        if result.get("profile_status") == "failed":
            _update_task_status(
                self.request.id, DocumentTaskStatusEnum.FAILED.value, result.get("error")
            )
        else:
            _update_task_status(self.request.id, DocumentTaskStatusEnum.SUCCESS.value)
            _update_pipeline_stage(doc_id, DocumentPipelineStageEnum.PROFILED.value)
        return result
    except Exception as e:
        _update_task_status(self.request.id, DocumentTaskStatusEnum.FAILED.value, str(e))
        self.retry(exc=e)
        return {}
