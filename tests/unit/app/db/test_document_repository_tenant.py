from __future__ import annotations

import pytest

from app.db.repositories.document_repository import DocumentRepository


class _Result:
    def scalars(self):
        return self

    def all(self):
        return []


class _DB:
    def __init__(self):
        self.scalar_stmt = None
        self.execute_stmt = None

    async def scalar(self, stmt):
        self.scalar_stmt = stmt
        return 0

    async def execute(self, stmt):
        self.execute_stmt = stmt
        return _Result()


@pytest.mark.asyncio
async def test_list_documents_filters_tenant():
    db = _DB()
    await DocumentRepository.list_documents(
        db, page=1, size=20, scope_code=None, keyword=None, tenant_id="acme"
    )
    assert any("tenant_id" in key for key in db.scalar_stmt.compile().params)
    assert any("tenant_id" in key for key in db.execute_stmt.compile().params)


@pytest.mark.asyncio
async def test_list_documents_without_tenant_keeps_legacy_query():
    db = _DB()
    await DocumentRepository.list_documents(db, page=1, size=20)
    assert not any("tenant_id" in key for key in db.scalar_stmt.compile().params)


@pytest.mark.asyncio
async def test_get_by_doc_id_filters_tenant():
    db = _DB()
    await DocumentRepository.get_by_doc_id(db, "d1", tenant_id="acme")
    assert any("tenant_id" in key for key in db.scalar_stmt.compile().params)
