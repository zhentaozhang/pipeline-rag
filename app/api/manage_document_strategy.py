"""管理 API — /manage/document/strategy/* (切块策略 + 索引构建)"""

from typing import Any

import structlog
from fastapi import APIRouter, Body, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin_auth import get_current_user
from app.api.deps import get_identity
from app.api.schemas.manage_document_schema import (
    StrategyConfirmRequest,
    StrategyPipelineVO,
    StrategyPlanResponse,
    StrategyPlanStepVO,
    StrategyPlanVO,
)
from app.api.schemas.response import ApiEnvelope, ApiResponse
from app.common.enums import (
    DocumentChunkSourceTypeEnum,
    DocumentStrategyRoleEnum,
)
from app.common.exceptions import BaseCode, PipelineRAGFrameException
from app.common.tenant import Identity
from app.common.utils import safe_int
from app.db.repositories.document_repository import DocumentRepository
from app.db.session import get_db

logger = structlog.get_logger(__name__)

router: APIRouter = APIRouter()

_SOURCE_TYPE_NAMES = {
    DocumentChunkSourceTypeEnum.ORIGINAL: "结构切分",
    DocumentChunkSourceTypeEnum.ENRICHED: "语义切分",
    3: "递归切分",
    4: "LLM 切分",
}
_STRATEGY_ROLE_NAMES = {
    DocumentStrategyRoleEnum.PRIMARY: "主要策略",
    DocumentStrategyRoleEnum.FALLBACK: "兜底策略",
    DocumentStrategyRoleEnum.OPTIMIZE: "优化策略",
    DocumentStrategyRoleEnum.ENHANCE: "增强策略",
}


@router.post(
    "/document/strategy/recommend",
    summary="推荐切块策略",
    response_model=ApiEnvelope[Any],
)
async def recommend_strategy(
    doc_id: str = Body(..., alias="documentId", embed=True),
    db: AsyncSession = Depends(get_db),
    _: str = Depends(get_current_user),
    identity: Identity = Depends(get_identity),
) -> dict[str, Any]:
    from app.document.services.document_strategy_service import recommend_strategy
    from app.manage.service.document_access import assert_document_access

    await assert_document_access(db, doc_id, identity)
    await recommend_strategy(db, doc_id)
    return ApiResponse.ok(message="strategy recommended")


@router.post(
    "/document/strategy/plan/query",
    summary="查询策略计划",
    response_model=ApiEnvelope[Any],
)
async def query_strategy_plan(
    document_id: str = Body(..., alias="documentId", embed=True),
    db: AsyncSession = Depends(get_db),
    _: str = Depends(get_current_user),
    identity: Identity = Depends(get_identity),
) -> dict[str, Any]:
    from app.document.services.document_strategy_service import query_strategy_plan
    from app.manage.service.document_access import assert_document_access

    await assert_document_access(db, document_id, identity)
    plan = await query_strategy_plan(db, document_id)
    if not plan:
        doc = await DocumentRepository.get_by_doc_id(db, document_id)
        return ApiResponse.ok(
            data=StrategyPlanResponse(
                plan_ready=False,
                document_id=document_id,
                parse_status=str(doc.parse_status) if doc else None,
            ).model_dump(by_alias=True)
        )

    def _to_step_vo(s: dict[str, Any]) -> StrategyPlanStepVO:
        st = s.get("strategy_type", 0)
        sr = s.get("strategy_role", 0)
        return StrategyPlanStepVO(
            plan_step_id=str(s.get("id", "")),
            step_no=s.get("step_no", 0),
            strategy_type=st,
            strategy_role=sr,
            strategy_name=_SOURCE_TYPE_NAMES.get(st, ""),
            strategy_role_name=_STRATEGY_ROLE_NAMES.get(sr, ""),
            recommend_reason=s.get("recommend_reason"),
        )

    plan_vo = StrategyPlanVO(
        plan_id=str(plan["plan"].get("id", "")),
        plan_status=plan["plan"].get("plan_status", 0),
        recommend_reason=plan["plan"].get("recommend_reason"),
        parent_pipeline=StrategyPipelineVO(
            steps=[_to_step_vo(s) for s in plan.get("parent_steps", [])],
        ),
        child_pipeline=StrategyPipelineVO(
            steps=[_to_step_vo(s) for s in plan.get("child_steps", [])],
        ),
    )
    resp = StrategyPlanResponse(plan_ready=True, document_id=document_id, plan=plan_vo)
    return ApiResponse.ok(data=resp.model_dump(by_alias=True))


@router.post(
    "/document/strategy/confirm",
    summary="确认切块策略",
    response_model=ApiEnvelope[Any],
)
async def confirm_strategy(
    req: "StrategyConfirmRequest",
    db: AsyncSession = Depends(get_db),
    _: str = Depends(get_current_user),
    identity: Identity = Depends(get_identity),
) -> dict[str, Any]:
    from app.document.services.document_strategy_service import confirm_strategy, normalize_steps
    from app.manage.service.document_access import assert_document_access

    await assert_document_access(db, req.document_id, identity)
    user_id = safe_int(req.operator_id, default=1)

    parent_types = [int(s.get("strategyType", 0)) for s in req.parent_steps]
    child_types = [int(s.get("strategyType", 0)) for s in req.child_steps]
    if parent_types or child_types:
        await normalize_steps(db, req.document_id, int(req.base_plan_id), parent_types, child_types)

    await confirm_strategy(db, req.document_id, int(req.base_plan_id), user_id or 1)
    return ApiResponse.ok(message="strategy confirmed")


@router.post(
    "/document/index/build",
    summary="构建文档索引",
    description="提交文档索引构建任务，触发 Celery 异步流水线重新执行 Chunking → Vectorize → Index 全流程。",
    response_model=ApiEnvelope[Any],
)
async def reindex_document(
    document_id: str = Body(..., alias="documentId", embed=True),
    db: AsyncSession = Depends(get_db),
    _: str = Depends(get_current_user),
    identity: Identity = Depends(get_identity),
) -> dict[str, Any]:
    """POST /manage/document/index/build"""

    from app.chat.response_cache import invalidate_cache
    from app.manage.service.document_access import assert_document_access
    from app.manage.service.document_service import create_index_task, mark_index_build_failed

    await assert_document_access(db, document_id, identity)
    doc = await DocumentRepository.get_by_doc_id(db, document_id)
    if not doc:
        return ApiResponse.fail("Document not found")

    from app.common.enums import DocumentIndexStatusEnum

    doc.index_status = DocumentIndexStatusEnum.BUILDING.value

    # B4-1：BUILDING 是"已受理"中间态。建任务 / 投递 Celery 这一段失败必须回写
    # BUILD_FAILED + error_msg，否则文档永久停在「构建中」，而 retry_document 只接受
    # 失败态 ⇒ 用户无法自救。
    try:
        task_id = await create_index_task(db, doc)
    except Exception as e:
        # 失败事务（可能是 flush/commit 失败）先回滚，再单独提交失败态
        try:
            await db.rollback()
        except Exception:
            logger.error("build index rollback failed", doc_id=document_id, exc_info=True)
        await mark_index_build_failed(db, doc, e)
        raise PipelineRAGFrameException(
            BaseCode.SYSTEM_ERROR, "索引构建任务提交失败，请稍后重试"
        ) from e

    # 缓存失效失败只降级告警：任务已落库且已投递，流水线会回写真实终态（BUILD_SUCCESS /
    # BUILD_FAILED），此处把状态写成构建失败是对用户撒谎。
    try:
        await invalidate_cache(str(document_id))
        if doc.id:
            await invalidate_cache(str(doc.id))
    except Exception as e:
        logger.warning("build index cache invalidate failed", doc_id=document_id, error=str(e))

    logger.info("build index submitted", doc_id=document_id, task_id=task_id)

    return ApiResponse.ok(message="重新索引任务已提交", data={"taskId": str(task_id)})
