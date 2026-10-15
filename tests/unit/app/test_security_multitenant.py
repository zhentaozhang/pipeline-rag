from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.chat.access import (
    get_owned_session,
    require_owned_session,
)
from app.common.exceptions import PipelineRAGFrameException
from app.common.tenant import Identity
from app.config import get_settings
from app.db.models.conversation import ConversationSession
from app.document.governance import DocumentGovernanceService

settings = get_settings()


class _Result:
    def __init__(self, row):
        self._row = row

    def scalar_one_or_none(self):
        return self._row


class _DB:
    def __init__(self, row):
        self._row = row

    async def execute(self, _stmt):
        return _Result(self._row)


def _session(tenant="demo_tenant", owner="emp_001") -> ConversationSession:
    return ConversationSession(
        id=101,
        conversation_id="conv_101",
        tenant_id=tenant,
        user_id=owner,
        title="差旅咨询",
        created_at=None,
    )


def _identity(tenant="demo_tenant", user="emp_001", role="end_user") -> Identity:
    return Identity(tenant_id=tenant, user_id=user, role=role, authenticated=True)


@pytest.fixture(autouse=True)
def enable_multi_tenant(monkeypatch):
    monkeypatch.setattr(settings.security, "multi_tenant_enabled", True)
    yield


@pytest.mark.asyncio
async def test_cross_tenant_access_raises_404():
    """Verify cross-tenant access returns None and require_owned_session raises 404."""
    db = _DB(_session(tenant="tenant_a", owner="emp_001"))
    ident = _identity(tenant="tenant_b", user="emp_001")

    session = await get_owned_session(db, "conv_101", ident)
    assert session is None

    with pytest.raises(PipelineRAGFrameException) as exc_info:
        await require_owned_session(db, "conv_101", ident)
    assert exc_info.value.code == 404


@pytest.mark.asyncio
async def test_cross_user_access_same_tenant_raises_404():
    """Verify regular user cannot access another user's session even in same tenant."""
    db = _DB(_session(tenant="demo_tenant", owner="emp_001"))
    ident = _identity(tenant="demo_tenant", user="emp_002", role="end_user")

    with pytest.raises(PipelineRAGFrameException) as exc_info:
        await require_owned_session(db, "conv_101", ident)
    assert exc_info.value.code == 404


@pytest.mark.asyncio
async def test_session_ownership_enforcement():
    """Verify session can only be accessed by its true owner in the same tenant."""
    db = _DB(_session(tenant="demo_tenant", owner="emp_001"))
    owner_ident = _identity(tenant="demo_tenant", user="emp_001", role="end_user")
    s = await require_owned_session(db, "conv_101", owner_ident)
    assert s is not None
    assert s.conversation_id == "conv_101"

    # Other user in the same tenant cannot access
    other_ident = _identity(tenant="demo_tenant", user="emp_002", role="end_user")
    with pytest.raises(PipelineRAGFrameException) as exc_info:
        await require_owned_session(db, "conv_101", other_ident)
    assert exc_info.value.code == 404


@pytest.mark.asyncio
async def test_document_governance_retires_and_purges_cache():
    """Verify document retirement marks status=deprecated and invokes cache invalidation."""
    with (
        patch("app.document.governance._pg_transaction") as mock_pg_ctx,
        patch("app.document.governance.get_es") as mock_get_es,
        patch("app.document.governance.invalidate_cache") as mock_inv,
    ):
        # Setup mock pg transaction
        mock_conn = AsyncMock()
        mock_conn.execute.return_value = "UPDATE 15"
        mock_pg_ctx.return_value.__aenter__.return_value = mock_conn

        # Setup mock ES
        mock_es = MagicMock()
        mock_es.update_by_query = AsyncMock(return_value={"updated": 15})
        mock_get_es.return_value = mock_es

        # Setup mock invalidate_cache
        mock_inv.return_value = 4

        doc_id = "doc_travel_2022"
        tenant_id = "demo_tenant"

        result = await DocumentGovernanceService.retire_document(
            doc_id=doc_id,
            tenant_id=tenant_id,
            reason="Updated to 2026 edition",
        )

        assert result["doc_id"] == doc_id
        assert result["status"] == "deprecated"
        assert result["pg_chunks_updated"] == 15
        assert result["es_chunks_updated"] == 15
        assert result["cache_keys_invalidated"] == 4
        mock_inv.assert_called_once()
