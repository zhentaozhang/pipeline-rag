from __future__ import annotations

import pytest

from app.chat.access import (
    assert_session_access,
    assert_stream_session_access,
    get_owned_session,
    require_owned_session,
)
from app.common.exceptions import PipelineRAGFrameException
from app.common.tenant import Identity
from app.config import get_settings
from app.db.models.conversation import ConversationSession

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


def _session(tenant="t1", owner="u1") -> ConversationSession:
    return ConversationSession(
        id=1,
        conversation_id="c1",
        tenant_id=tenant,
        user_id=owner,
        title="t",
        created_at=None,
    )


def _identity(tenant="t1", user="u1", role="end_user") -> Identity:
    return Identity(tenant_id=tenant, user_id=user, role=role, authenticated=True)


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(settings.security, "multi_tenant_enabled", True)
    yield


@pytest.fixture
def disabled(monkeypatch):
    monkeypatch.setattr(settings.security, "multi_tenant_enabled", False)
    yield


@pytest.mark.asyncio
async def test_disabled_allows_any_owner(disabled):
    assert await get_owned_session(_DB(_session()), "c1", _identity(tenant="t9", user="u9"))


@pytest.mark.asyncio
async def test_enabled_allows_matching_owner(enabled):
    assert await get_owned_session(_DB(_session()), "c1", _identity())


@pytest.mark.asyncio
async def test_enabled_rejects_cross_tenant(enabled):
    assert await get_owned_session(_DB(_session()), "c1", _identity(tenant="t2")) is None


@pytest.mark.asyncio
async def test_enabled_rejects_cross_user(enabled):
    assert await get_owned_session(_DB(_session()), "c1", _identity(user="u2")) is None


@pytest.mark.asyncio
async def test_enabled_unowned_hidden_from_end_user(enabled):
    assert await get_owned_session(_DB(_session(owner=None)), "c1", _identity()) is None


@pytest.mark.asyncio
async def test_enabled_unowned_visible_to_platform_admin(enabled):
    admin = _identity(user="admin", role="platform_admin")
    assert await get_owned_session(_DB(_session(owner=None)), "c1", admin)


@pytest.mark.asyncio
async def test_require_raises_404(enabled):
    with pytest.raises(PipelineRAGFrameException) as exc:
        await require_owned_session(_DB(_session()), "c1", _identity(tenant="t2"))
    assert exc.value.code == 404


@pytest.mark.asyncio
async def test_assert_is_noop_when_disabled(disabled):
    # 未开启多租户时不做存在性校验，保持历史行为
    await assert_session_access(None, "c1", _identity())  # type: ignore[arg-type]


class _Factory:
    def __init__(self, row):
        self._row = row

    def __call__(self):
        return self

    async def __aenter__(self):
        return _DB(self._row)

    async def __aexit__(self, *_exc):
        return False


@pytest.mark.asyncio
async def test_stream_access_allows_missing_session(enabled, monkeypatch):
    import app.db.session as db_session

    monkeypatch.setattr(db_session, "get_session_factory", lambda: _Factory(None))
    await assert_stream_session_access("new-cid", _identity())


@pytest.mark.asyncio
async def test_stream_access_rejects_other_owner(enabled, monkeypatch):
    import app.db.session as db_session

    monkeypatch.setattr(db_session, "get_session_factory", lambda: _Factory(_session()))
    with pytest.raises(PipelineRAGFrameException):
        await assert_stream_session_access("c1", _identity(user="u2"))


@pytest.mark.asyncio
async def test_stream_access_allows_owner(enabled, monkeypatch):
    import app.db.session as db_session

    monkeypatch.setattr(db_session, "get_session_factory", lambda: _Factory(_session()))
    await assert_stream_session_access("c1", _identity())
