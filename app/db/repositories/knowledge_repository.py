"""知识域与主题读写的仓储。"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.knowledge import KnowledgeScope, TopicDocumentRelation


class KnowledgeRepository:
    @staticmethod
    async def get_scope_by_code(
        db: AsyncSession, scope_code: str, tenant_id: str | None = None
    ) -> KnowledgeScope | None:
        stmt = select(KnowledgeScope).where(KnowledgeScope.scope_code == scope_code)
        if tenant_id:
            stmt = stmt.where(KnowledgeScope.tenant_id == tenant_id)
        return (await db.execute(stmt)).scalar_one_or_none()

    @staticmethod
    async def delete_topic_relations_by_doc_id(db: AsyncSession, doc_id: int) -> None:
        from sqlalchemy import delete

        await db.execute(
            delete(TopicDocumentRelation).where(TopicDocumentRelation.document_id == doc_id)
        )
