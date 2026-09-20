"""管理端文档归属校验。"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.common.exceptions import PipelineRAGFrameException
from app.common.tenant import Identity, tenant_isolation_enabled
from app.db.repositories.document_repository import DocumentRepository


async def assert_document_access(db: AsyncSession, doc_id: str, identity: Identity) -> None:
    """多租户开启时校验文档属于当前租户；关闭时保持历史行为。"""
    if not tenant_isolation_enabled() or db is None or not isinstance(identity, Identity):
        return
    doc = await DocumentRepository.get_by_doc_id(db, doc_id, tenant_id=identity.tenant_id)
    if doc is None:
        raise PipelineRAGFrameException(404, "文档不存在或无权访问")
