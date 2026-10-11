"""管理 API — /manage/knowledge/document/profile/* + /manage/knowledge/route/trace/*"""

from typing import Any

import structlog
from fastapi import APIRouter, BackgroundTasks, Body, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin_auth import get_current_user
from app.api.deps import get_identity
from app.api.schemas.manage_document_schema import (
    DocumentProfileVO,
    ProfileBatchRegenerateRequest,
)
from app.api.schemas.manage_observability_schema import (
    RouteTraceItemVO,
    RouteTracePageRequest,
    RouteTracePageResponse,
)
from app.api.schemas.response import ApiEnvelope, ApiResponse
from app.common.pagination import normalize_page, total_pages
from app.common.tenant import Identity
from app.db.repositories.document_repository import DocumentRepository
from app.db.repositories.routing_repository import RoutingRepository
from app.db.session import get_db

logger = structlog.get_logger(__name__)

router: APIRouter = APIRouter()


@router.post(
    "/knowledge/document/profile/detail",
    summary="文档画像详情",
    description="查询文档的 AI 画像详情，包括文档摘要、核心主题、示例问题、文档类型、图图谱支持标记等。",
    response_model=ApiEnvelope[Any],
)
async def query_profile_detail(
    doc_id: str = Body(..., alias="documentId", embed=True),
    db: AsyncSession = Depends(get_db),
    _: str = Depends(get_current_user),
    identity: Identity = Depends(get_identity),
) -> dict:
    """POST /manage/knowledge/document/profile/detail — 查询文档画像详情"""
    from app.document.services.document_profile_service import get_document_profile
    from app.manage.service.document_access import assert_document_access

    await assert_document_access(db, doc_id, identity)
    profile = await get_document_profile(db, doc_id)

    if not profile:
        return ApiResponse.ok(data=None)

    vo = DocumentProfileVO(
        document_summary=profile.document_summary,
        core_topics=profile.core_topics,
        example_questions=profile.example_questions,
        profile_status=profile.profile_status,
        document_type=profile.document_type,
        profile_source=profile.profile_source,
        supports_graph_outline=str(profile.supports_graph_outline or 0),
        supports_item_lookup=str(profile.supports_item_lookup or 0),
        supports_graph_assist=str(profile.supports_graph_assist or 0),
    )
    return ApiResponse.ok(data=vo.model_dump(by_alias=True))


@router.post(
    "/knowledge/document/profile/regenerate",
    summary="重新生成文档画像",
    description="根据已解析的文档文本，重新调用 LLM 生成文档摘要、核心主题和示例问题。",
    response_model=ApiEnvelope[Any],
)
async def regenerate_profile(
    doc_id: str = Body(..., alias="documentId", embed=True),
    db: AsyncSession = Depends(get_db),
    _: str = Depends(get_current_user),
    identity: Identity = Depends(get_identity),
) -> dict:
    """POST /manage/knowledge/document/profile/regenerate — 重新生成文档画像"""
    from app.document.services.document_profile_service import generate_profile
    from app.infra.minio import download_parsed_text
    from app.manage.service.document_access import assert_document_access

    await assert_document_access(db, doc_id, identity)
    try:
        # 与写入侧（document.tasks._parse）共用同一对象键规则，含历史键回退
        text = await download_parsed_text(doc_id)
    except Exception as e:
        logger.error("failed to download parsed text from minio", doc_id=doc_id, error=str(e))
        return ApiResponse.fail(f"Failed to fetch parsed document text: {e}")

    if not text:
        return ApiResponse.fail("Document text is empty")

    text_str = text.decode("utf-8") if isinstance(text, bytes) else text
    await generate_profile(db, doc_id, text_str)
    return ApiResponse.ok(message="profile regeneration started")


@router.post(
    "/knowledge/document/profile/batch/regenerate",
    summary="批量重新生成文档画像",
    description="后台批量重新生成文档的 AI 画像（摘要、核心主题、示例问题等），通过 BackgroundTasks 异步执行。",
    response_model=ApiEnvelope[Any],
)
async def batch_regenerate_profile(
    req: "ProfileBatchRegenerateRequest",
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    _: str = Depends(get_current_user),
    identity: Identity = Depends(get_identity),
) -> dict:
    """POST /manage/knowledge/document/profile/batch/regenerate"""
    from app.db.session import get_session_factory
    from app.document.services.document_profile_service import generate_profile
    from app.infra.minio import download_parsed_text
    from app.manage.service.document_access import assert_document_access

    for doc_id in req.document_ids:
        await assert_document_access(db, doc_id, identity)

    async def _regenerate_task(doc_ids: list[str]):
        session_factory = get_session_factory()
        assert session_factory is not None
        async with session_factory() as session:
            for doc_id in doc_ids:
                doc = await DocumentRepository.get_by_doc_id(session, doc_id)
                if doc:
                    try:
                        text = await download_parsed_text(doc_id)
                        if text:
                            text_str = text.decode("utf-8") if isinstance(text, bytes) else text
                            await generate_profile(session, doc_id, text_str)
                    except Exception as e:
                        logger.error("batch profile error", doc_id=doc_id, error=str(e))

    background_tasks.add_task(_regenerate_task, req.document_ids)
    return ApiResponse.ok(message="batch regeneration started in background")


@router.post(
    "/knowledge/route/trace/page/query",
    summary="路由溯源分页查询",
    description="分页查询知识路由溯源记录，可按 conversationId、mode、routeStatus 筛选。用于调试对话的编排决策过程。",
    response_model=ApiEnvelope[Any],
)
async def get_route_trace_page_post(
    req: "RouteTracePageRequest",
    db: AsyncSession = Depends(get_db),
    _: str = Depends(get_current_user),
) -> dict:
    """POST /manage/knowledge/route/trace/page/query"""
    page_params = normalize_page(req.page_no, req.page_size)
    page, size = page_params.page_no, page_params.page_size

    traces, total = await RoutingRepository.query_traces(
        db, page, size, req.conversation_id, req.mode, req.route_status
    )

    items = [
        RouteTraceItemVO(
            conversation_id=t.conversation_id,
            exchange_id=t.exchange_id,
            question=t.question,
            rewrite_question=t.rewrite_question,
            mode=t.mode,
            confidence=float(t.confidence) if t.confidence is not None else 0.0,
            route_status=str(t.route_status),
            created_at=t.created_at.isoformat() if t.created_at else None,
        )
        for t in traces
    ]
    resp = RouteTracePageResponse(
        records=items,
        total=total or 0,
        page_no=page,
        page_size=size,
        total_pages=total_pages(total, size),
    )
    return ApiResponse.ok(data=resp.model_dump(by_alias=True))
