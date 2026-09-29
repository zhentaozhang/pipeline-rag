from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.chat.access import (
    get_owned_session,
    require_owned_session,
)
from app.common.exceptions import PipelineRAGFrameException
from app.common.tenant import Identity, set_current_identity
from app.config import get_settings
from app.db.models.conversation import ConversationSession
from app.document.governance import DocumentGovernanceService
from app.mcp.skills.enterprise_business import (
    get_employee_profile,
    query_leave_balance,
    query_reimbursement_status,
)
from app.orchestrator.intent_detector import looks_like_business_query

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


def _session(tenant="xinenhua_group", owner="emp_001") -> ConversationSession:
    return ConversationSession(
        id=101,
        conversation_id="conv_101",
        tenant_id=tenant,
        user_id=owner,
        title="差旅咨询",
        created_at=None,
    )


def _identity(tenant="xinenhua_group", user="emp_001", role="end_user") -> Identity:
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
    db = _DB(_session(tenant="xinenhua_group", owner="emp_001"))
    ident = _identity(tenant="xinenhua_group", user="emp_002", role="end_user")

    with pytest.raises(PipelineRAGFrameException) as exc_info:
        await require_owned_session(db, "conv_101", ident)
    assert exc_info.value.code == 404


@pytest.mark.asyncio
async def test_session_ownership_enforcement():
    """Verify session can only be accessed by its true owner in the same tenant."""
    db = _DB(_session(tenant="xinenhua_group", owner="emp_001"))
    owner_ident = _identity(tenant="xinenhua_group", user="emp_001", role="end_user")
    s = await require_owned_session(db, "conv_101", owner_ident)
    assert s is not None
    assert s.conversation_id == "conv_101"

    # Other user in the same tenant cannot access
    other_ident = _identity(tenant="xinenhua_group", user="emp_002", role="end_user")
    with pytest.raises(PipelineRAGFrameException) as exc_info:
        await require_owned_session(db, "conv_101", other_ident)
    assert exc_info.value.code == 404


@pytest.mark.asyncio
async def test_business_skill_idor_prevention():
    """Verify business skills check Identity ContextVar and reject IDOR."""
    # 1. Normal query for self (or current identity)
    set_current_identity(Identity(tenant_id="xinenhua_group", user_id="emp_001", role="end_user"))
    balance_res = await query_leave_balance.ainvoke({"employee_id": ""})
    assert "员工考勤休假信息" in balance_res
    assert "剩余年假" in balance_res

    # 2. Horizontal Privilege Escalation attempt: emp_001 queries emp_002
    idor_res = await query_leave_balance.ainvoke({"employee_id": "emp_002"})
    assert "权限受限" in idor_res
    assert "信息安全与数据保密规范" in idor_res

    # 3. Reimbursement claim ownership verification
    status_res = await query_reimbursement_status.ainvoke({"form_no": "BX20260218001"})
    assert "BX20260218001" in status_res
    assert "报销事由" in status_res

    # 4. Personnel profile query IDOR rejection
    profile_idor = await get_employee_profile.ainvoke({"employee_id": "emp_002"})
    assert "权限受限" in profile_idor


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
        tenant_id = "xinenhua_group"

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


def test_query_rewrite_business_intent_detection():
    """Verify intent detector recognizes business queries for fast 0ms routing."""
    # Business data queries
    assert looks_like_business_query("我还有几天年假？") is True
    assert looks_like_business_query("查一下我上周提交的报销进度") is True
    assert looks_like_business_query("查询我的个人档案和职级") is True

    # Policy / Institutional RAG queries
    assert looks_like_business_query("经理级去上海出差住宿标准是多少？") is False
    assert looks_like_business_query("园区停车收费标准") is False
    assert looks_like_business_query("采购招标流程是什么？") is False
