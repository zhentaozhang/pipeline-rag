from __future__ import annotations

from types import SimpleNamespace

import bcrypt
import jwt
import pytest
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from app.api import auth as auth_api
from app.api.admin_auth import create_access_token, decode_access_token, identity_from_payload
from app.api.auth import chat_login, chat_me, identity_middleware
from app.api.schemas.auth_schema import ChatLoginRequest
from app.common.tenant import SYSTEM_IDENTITY, Identity
from app.config import get_settings

settings = get_settings()


def _request(path: str, token: str | None = None) -> Request:
    headers = []
    if token:
        headers.append((b"authorization", f"Bearer {token}".encode()))
    scope = {"type": "http", "method": "POST", "path": path, "headers": headers}
    return Request(scope)


async def _ok(request: Request) -> PlainTextResponse:
    return PlainTextResponse("ok")


@pytest.fixture
def enable_multitenant(monkeypatch):
    monkeypatch.setattr(settings.security, "multi_tenant_enabled", True)
    yield


@pytest.fixture(autouse=True)
def _no_revoked(monkeypatch):
    async def _false(_jti: str) -> bool:
        return False

    monkeypatch.setattr(auth_api, "is_token_revoked", _false)


def _chat_token(tenant: str = "t1", user: str = "u1") -> str:
    return create_access_token(
        "alice",
        tenant_id=tenant,
        user_id=user,
        role="end_user",
        token_type="chat",
        audience=settings.jwt.chat_audience,
    )


def test_chat_token_claims_roundtrip():
    token = _chat_token("tenant-a", "42")
    payload = decode_access_token(
        token,
        audience=settings.jwt.chat_audience,
        token_type="chat",
        require_type=True,
        require_audience=True,
    )
    identity = identity_from_payload(payload)
    assert identity.tenant_id == "tenant-a"
    assert identity.user_id == "42"
    assert identity.role == "end_user"
    assert identity.authenticated is True


def test_admin_token_rejected_for_chat():
    token = create_access_token("admin")
    with pytest.raises(jwt.InvalidTokenError):
        decode_access_token(
            token,
            audience=settings.jwt.chat_audience,
            token_type="chat",
            require_type=True,
            require_audience=True,
        )


@pytest.mark.asyncio
async def test_middleware_disabled_passes_through(monkeypatch):
    monkeypatch.setattr(settings.security, "multi_tenant_enabled", False)
    response = await identity_middleware(_request("/api/chat/stream"), _ok)
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_middleware_requires_token_when_enabled(enable_multitenant):
    response = await identity_middleware(_request("/api/chat/stream"), _ok)
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_middleware_accepts_chat_token(enable_multitenant):
    request = _request("/api/chat/stream", _chat_token())
    response = await identity_middleware(request, _ok)
    assert response.status_code == 200
    assert request.state.identity.tenant_id == "t1"


@pytest.mark.asyncio
async def test_middleware_rejects_admin_token(enable_multitenant):
    response = await identity_middleware(
        _request("/api/chat/stream", create_access_token("admin")), _ok
    )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_middleware_accepts_api_key_as_system(enable_multitenant, monkeypatch):
    monkeypatch.setattr(settings.app, "api_key", "svc-key")
    request = _request("/api/chat/stream", "svc-key")
    response = await identity_middleware(request, _ok)
    assert response.status_code == 200
    assert request.state.identity == SYSTEM_IDENTITY


@pytest.mark.asyncio
async def test_chat_login_returns_tenant_scoped_token(monkeypatch):
    from app.db.repositories.auth_repository import AuthRepository

    tenant = SimpleNamespace(code="acme", name="Acme")
    password_hash = bcrypt.hashpw(b"secret", bcrypt.gensalt()).decode()
    user = SimpleNamespace(
        id=42,
        external_id="alice",
        display_name="Alice",
        password_hash=password_hash,
    )

    async def _tenant(_db, _code):
        return tenant

    async def _user(_db, _tenant_code, _username):
        return user

    monkeypatch.setattr(AuthRepository, "get_active_tenant", _tenant)
    monkeypatch.setattr(AuthRepository, "get_active_app_user", _user)

    result = await chat_login(
        ChatLoginRequest(tenantCode="acme", username="alice", password="secret"), db=None
    )
    data = result["data"]
    assert data["tenantId"] == "acme"
    assert data["userId"] == "42"
    payload = decode_access_token(
        data["token"],
        audience=settings.jwt.chat_audience,
        token_type="chat",
        require_type=True,
        require_audience=True,
    )
    assert payload["tid"] == "acme"
    assert payload["uid"] == "42"


@pytest.mark.asyncio
async def test_chat_login_rejects_wrong_password(monkeypatch):
    from app.common.exceptions import AuthException
    from app.db.repositories.auth_repository import AuthRepository

    tenant = SimpleNamespace(code="acme", name="Acme")
    password_hash = bcrypt.hashpw(b"secret", bcrypt.gensalt()).decode()
    user = SimpleNamespace(
        id=42,
        external_id="alice",
        display_name="Alice",
        password_hash=password_hash,
    )

    async def _tenant(_db, _code):
        return tenant

    async def _user(_db, _tenant_code, _username):
        return user

    monkeypatch.setattr(AuthRepository, "get_active_tenant", _tenant)
    monkeypatch.setattr(AuthRepository, "get_active_app_user", _user)

    with pytest.raises(AuthException):
        await chat_login(
            ChatLoginRequest(tenantCode="acme", username="alice", password="bad"), db=None
        )


@pytest.mark.asyncio
async def test_chat_me_returns_identity():
    identity = Identity(
        tenant_id="t1", user_id="u1", role="end_user", display_name="Alice", authenticated=True
    )
    result = await chat_me(identity=identity)
    assert result["data"]["tenantId"] == "t1"
    assert result["data"]["userId"] == "u1"
    assert result["data"]["authenticated"] is True
