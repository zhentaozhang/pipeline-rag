"""JWT 认证逻辑测试：签发、校验、过期、中间件拦截。"""

import pytest
from starlette.requests import Request

from app.api.admin_auth import (
    auth_middleware_for_manage,
    create_access_token,
    decode_access_token,
    get_current_user,
)
from app.common.exceptions import AuthException
from app.config import get_settings


def _make_request(path: str, auth_header: str | None = None) -> Request:
    headers = []
    if auth_header:
        headers.append((b"authorization", auth_header.encode()))
    scope = {"type": "http", "method": "POST", "path": path, "headers": headers}
    return Request(scope)


def test_signing_key_missing_fails_closed(monkeypatch):
    """空密钥必须拒绝签发，而不是用一个空 key 继续签（HS256 空密钥等于无签名）。"""
    import app.api.admin_auth as auth_mod

    monkeypatch.setattr(auth_mod.settings.jwt, "secret_key", "   ")
    with pytest.raises(AuthException):
        create_access_token("admin")


def test_create_access_token_roundtrip():
    token = create_access_token("admin")
    payload = decode_access_token(token, audience=get_settings().jwt.admin_audience)
    assert payload["sub"] == "admin"
    assert payload["typ"] == "admin"
    assert "exp" in payload and "iat" in payload


@pytest.mark.asyncio
async def test_get_current_user_valid_token():
    token = create_access_token("admin")

    class _Creds:
        credentials = token

    username = await get_current_user(_Creds())
    assert username == "admin"


@pytest.mark.asyncio
async def test_get_current_user_invalid_token():
    class _Creds:
        credentials = "not-a-token"

    with pytest.raises(AuthException):
        await get_current_user(_Creds())


@pytest.mark.asyncio
async def test_manage_middleware_rejects_missing_token():
    async def call_next(request):
        raise AssertionError("不应放行")

    resp = await auth_middleware_for_manage(_make_request("/manage/document/list"), None)
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_manage_middleware_passes_through_non_manage_paths():
    async def call_next(request):
        from fastapi.responses import JSONResponse

        return JSONResponse({"ok": True})

    resp = await auth_middleware_for_manage(_make_request("/api/chat/stream"), call_next)
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_manage_middleware_rejects_revoked_token(monkeypatch):

    token = create_access_token("admin")

    # Mock is_token_revoked to return True
    async def _mock_is_revoked(jti):
        return True

    monkeypatch.setattr("app.api.admin_auth.is_token_revoked", _mock_is_revoked)

    resp = await auth_middleware_for_manage(
        _make_request("/manage/document/list", auth_header=f"Bearer {token}"), None
    )
    assert resp.status_code == 401
    assert "登出" in resp.body.decode("utf-8")


@pytest.mark.asyncio
async def test_is_token_revoked_fail_closed(monkeypatch):
    import app.api.admin_auth as auth_mod
    from app.api.admin_auth import is_token_revoked

    # When Redis raises an exception and deny_on_redis_error is True -> returns True
    monkeypatch.setattr(auth_mod.settings.jwt, "deny_on_redis_error", True)

    async def _failing_redis():
        raise ConnectionError("redis down")

    monkeypatch.setattr(auth_mod, "_get_safe_redis", _failing_redis)
    assert await is_token_revoked("some-jti") is True

    # When deny_on_redis_error is False -> returns False
    monkeypatch.setattr(auth_mod.settings.jwt, "deny_on_redis_error", False)
    assert await is_token_revoked("some-jti") is False


@pytest.mark.asyncio
async def test_login_with_malformed_password_hash(monkeypatch):
    import types

    from app.api.admin_auth import login
    from app.api.schemas.admin_auth_schema import LoginRequest
    from app.common.exceptions import PipelineRAGFrameException

    fake_user = types.SimpleNamespace(
        username="admin", password="plain_or_corrupted_hash", is_active=True
    )

    async def _get_admin_user(db, username):
        return fake_user

    monkeypatch.setattr("app.manage.service.admin_auth_service.get_admin_user", _get_admin_user)

    with pytest.raises(PipelineRAGFrameException) as exc_info:
        await login(LoginRequest(username="admin", password="password123"), db=None)

    assert exc_info.value.code == 401
    assert "账号或密码不正确" in str(exc_info.value.message)
