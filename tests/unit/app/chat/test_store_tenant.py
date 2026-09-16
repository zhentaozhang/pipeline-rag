from __future__ import annotations

import pytest

from app.chat.store import ConversationArchiveStore
from app.common.exceptions import PipelineRAGFrameException
from app.common.tenant import Identity
from app.config import get_settings
from app.db.models.conversation import ConversationSession

settings = get_settings()


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None

    def scalars(self):
        return self


class _DB:
    def __init__(self, rows=None):
        self._rows = list(rows or [])
        self.added: list = []
        self.flushed = 0

    async def execute(self, _stmt):
        return _Result(self._rows)

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        self.flushed += 1


def _session(tenant="t1", owner="u1") -> ConversationSession:
    return ConversationSession(
        id=1,
        conversation_id="c1",
        tenant_id=tenant,
        user_id=owner,
        title="old",
        created_at=None,
    )


def _identity(tenant="t1", user="u1", role="end_user") -> Identity:
    return Identity(tenant_id=tenant, user_id=user, role=role, authenticated=True)


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(settings.security, "multi_tenant_enabled", True)
    yield


@pytest.mark.asyncio
async def test_new_session_uses_identity_tenant_and_user(enabled):
    db = _DB()
    session, created = await ConversationArchiveStore(db).find_or_create_session(
        "c1", "q", identity=_identity()
    )
    assert created is True
    assert session.tenant_id == "t1"
    assert session.user_id == "u1"


@pytest.mark.asyncio
async def test_existing_session_same_owner_ok(enabled):
    db = _DB([_session()])
    session, created = await ConversationArchiveStore(db).find_or_create_session(
        "c1", "q", identity=_identity()
    )
    assert created is False
    assert session.user_id == "u1"


@pytest.mark.asyncio
async def test_existing_session_cross_user_rejected(enabled):
    db = _DB([_session()])
    with pytest.raises(PipelineRAGFrameException) as exc:
        await ConversationArchiveStore(db).find_or_create_session(
            "c1", "q", identity=_identity(user="u2")
        )
    assert exc.value.code == 404


@pytest.mark.asyncio
async def test_existing_session_cross_tenant_rejected(enabled):
    db = _DB([_session()])
    with pytest.raises(PipelineRAGFrameException):
        await ConversationArchiveStore(db).find_or_create_session(
            "c1", "q", identity=_identity(tenant="t2")
        )


@pytest.mark.asyncio
async def test_unowned_session_not_claimed_by_end_user(enabled):
    db = _DB([_session(owner=None)])
    with pytest.raises(PipelineRAGFrameException):
        await ConversationArchiveStore(db).find_or_create_session("c1", "q", identity=_identity())


@pytest.mark.asyncio
async def test_unowned_session_visible_to_platform_admin(enabled):
    db = _DB([_session(owner=None)])
    admin = _identity(user="admin", role="platform_admin")
    session, _ = await ConversationArchiveStore(db).find_or_create_session(
        "c1", "q", identity=admin
    )
    assert session.user_id is None


@pytest.mark.asyncio
async def test_disabled_keeps_legacy_backfill(monkeypatch):
    monkeypatch.setattr(settings.security, "multi_tenant_enabled", False)
    db = _DB([_session(owner=None)])
    session, _ = await ConversationArchiveStore(db).find_or_create_session(
        "c1", "q", user_id="legacy-user"
    )
    assert session.user_id == "legacy-user"
