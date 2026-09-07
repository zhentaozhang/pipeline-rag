"""降级路由候选：租户隔离 + 描述子缓存。

降级路径此前无条件全表扫所有租户的已索引文档，既是跨租户泄漏，也是首 token 前的
固定成本。这里锁住两点：SQL 必须带 tenant_id，重复查询不再打库。
"""

from types import SimpleNamespace

import pytest

from app.orchestrator.fallback_router import FallbackRouter, clear_fallback_cache


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _FakeSession:
    rows: list = []
    execute_calls = 0
    last_stmt = None

    def __init__(self, engine):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, stmt):
        type(self).execute_calls += 1
        type(self).last_stmt = stmt
        return _FakeResult(list(type(self).rows))


def _row(doc_id=1, name="部署手册", tenant="t1"):
    return SimpleNamespace(
        id=doc_id,
        document_name=name,
        last_index_task_id="task-1",
        knowledge_scope_code="A",
        knowledge_scope_name="域A",
        business_category="cat",
        document_tags="tag",
        tenant_id=tenant,
    )


@pytest.fixture(autouse=True)
def _patch_db(monkeypatch):
    clear_fallback_cache()
    _FakeSession.rows = [_row()]
    _FakeSession.execute_calls = 0
    _FakeSession.last_stmt = None
    monkeypatch.setattr("sqlalchemy.ext.asyncio.AsyncSession", _FakeSession)
    monkeypatch.setattr("app.db.session.get_engine", lambda: object())
    yield
    clear_fallback_cache()


class TestTenantIsolation:
    @pytest.mark.asyncio
    async def test_query_filters_by_tenant(self):
        await FallbackRouter.fallback_documents("部署手册", "", 5, tenant_id="t1")
        params = _FakeSession.last_stmt.compile().params
        assert "t1" in params.values()

    @pytest.mark.asyncio
    async def test_blank_tenant_falls_back_to_default(self):
        await FallbackRouter.fallback_documents("部署手册", "", 5, tenant_id="  ")
        params = _FakeSession.last_stmt.compile().params
        assert "default" in params.values()

    @pytest.mark.asyncio
    async def test_select_auto_candidates_threads_tenant(self):
        await FallbackRouter.select_auto_candidates(None, "部署手册", "", tenant_id="t2")
        params = _FakeSession.last_stmt.compile().params
        assert "t2" in params.values()


class TestDescriptorCache:
    @pytest.mark.asyncio
    async def test_repeated_query_hits_cache(self):
        await FallbackRouter.fallback_documents("部署手册", "", 5, tenant_id="t1")
        await FallbackRouter.fallback_documents("部署手册", "", 5, tenant_id="t1")
        assert _FakeSession.execute_calls == 1

    @pytest.mark.asyncio
    async def test_different_tenants_do_not_share_entries(self):
        await FallbackRouter.fallback_documents("部署手册", "", 5, tenant_id="t1")
        await FallbackRouter.fallback_documents("部署手册", "", 5, tenant_id="t2")
        assert _FakeSession.execute_calls == 2

    @pytest.mark.asyncio
    async def test_clear_forces_reload(self):
        await FallbackRouter.fallback_documents("部署手册", "", 5, tenant_id="t1")
        clear_fallback_cache()
        await FallbackRouter.fallback_documents("部署手册", "", 5, tenant_id="t1")
        assert _FakeSession.execute_calls == 2


class TestCandidateMapping:
    @pytest.mark.asyncio
    async def test_returns_candidate_from_descriptor(self):
        out = await FallbackRouter.fallback_documents("部署手册", "", 5, tenant_id="t1")
        assert [c.document_id for c in out] == ["1"]
        assert out[0].last_index_task_id == "task-1"
