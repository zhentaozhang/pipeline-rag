"""聊天端认证 API 与请求身份中间件。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import bcrypt
import jwt
import structlog
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin_auth import (
    create_access_token,
    decode_access_token,
    identity_from_payload,
    is_token_revoked,
)
from app.api.deps import get_identity
from app.api.schemas.response import ApiResponse
from app.common.exceptions import AuthException
from app.common.tenant import SYSTEM_IDENTITY, Identity, reset_identity, set_identity
from app.config import get_settings
from app.db.session import get_db

logger = structlog.get_logger(__name__)
settings = get_settings()

router = APIRouter()

CHAT_AUTH_PREFIX = "/api/chat"
AUTH_ME_PATH = "/api/auth/me"


class ChatLoginRequest(BaseModel):
    tenant_code: str = Field(..., alias="tenantCode", min_length=1, max_length=64)
    username: str = Field(..., min_length=1, max_length=128)
    password: str = Field(..., min_length=1, max_length=256)
    model_config = {"populate_by_name": True}


class ChatTokenResponse(BaseModel):
    tenantId: str
    tenantName: str
    userId: str
    username: str
    displayName: str
    role: str
    token: str
    tokenType: str = "bearer"
    tokenExpireMinutes: int


def _unauthorized(message: str) -> JSONResponse:
    return JSONResponse(status_code=401, content=ApiResponse.fail(message, 401))


def _extract_bearer(request: Request) -> str:
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return ""
    return auth_header.removeprefix("Bearer ").strip()


@router.post(
    "/login",
    summary="聊天用户登录",
    description="按租户编码 + 用户名密码登录，返回聊天端 JWT。",
)
async def chat_login(request: ChatLoginRequest, db: AsyncSession = Depends(get_db)) -> dict:
    """POST /api/auth/login"""
    from app.db.repositories.auth_repository import AuthRepository

    tenant_code = request.tenant_code.strip()
    tenant = await AuthRepository.get_active_tenant(db, tenant_code)
    if tenant is None:
        raise AuthException("租户或账号密码不正确")

    user = await AuthRepository.get_active_app_user(db, tenant.code, request.username.strip())

    password_valid = False
    try:
        if user and user.password_hash:
            password_valid = bcrypt.checkpw(
                request.password.encode("utf-8"), user.password_hash.encode("utf-8")
            )
    except (ValueError, TypeError):
        password_valid = False

    if user is None or not password_valid:
        raise AuthException("租户或账号密码不正确")

    role = "end_user"
    token = create_access_token(
        user.external_id,
        tenant_id=tenant.code,
        user_id=str(user.id),
        role=role,
        token_type="chat",
        audience=settings.jwt.chat_audience,
    )
    return ApiResponse.ok(
        data=ChatTokenResponse(
            tenantId=tenant.code,
            tenantName=tenant.name,
            userId=str(user.id),
            username=user.external_id,
            displayName=user.display_name or user.external_id,
            role=role,
            token=token,
            tokenExpireMinutes=settings.jwt.expire_minutes,
        ).model_dump()
    )


@router.get("/me", summary="当前聊天用户身份")
async def chat_me(identity: Identity = Depends(get_identity)) -> dict:
    """GET /api/auth/me"""
    return ApiResponse.ok(
        data={
            "tenantId": identity.tenant_id,
            "userId": identity.user_id,
            "displayName": identity.display_name or identity.user_id,
            "role": identity.role,
            "authenticated": identity.authenticated,
        }
    )


def _is_protected_path(path: str) -> bool:
    return path == AUTH_ME_PATH or path.startswith(CHAT_AUTH_PREFIX)


async def identity_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """多租户开启时，为 /api/chat/** 与 /api/auth/me 建立身份上下文。

    关闭时直接放行；请求级身份由 app/common/tenant.py 的系统身份兜底，
    保证现有单租户部署行为不变。
    """
    if not settings.security.multi_tenant_enabled:
        return await call_next(request)
    if request.method in ("OPTIONS", "HEAD") or not _is_protected_path(request.url.path):
        return await call_next(request)

    token = _extract_bearer(request)
    if not token:
        return _unauthorized("未认证或登录已过期，请重新登录")

    # 服务间调用：APP_API_KEY 仍可作为可信系统身份
    api_key = getattr(settings.app, "api_key", "")
    if api_key and token == api_key:
        identity = SYSTEM_IDENTITY
        request.state.identity = identity
        ctx_token = set_identity(identity)
        try:
            return await call_next(request)
        finally:
            reset_identity(ctx_token)

    try:
        payload = decode_access_token(
            token,
            audience=settings.jwt.chat_audience,
            token_type="chat",
            require_type=True,
            require_audience=True,
        )
        jti = payload.get("jti")
        if jti and await is_token_revoked(jti):
            return _unauthorized("会话已退出，请重新登录")
        identity = identity_from_payload(payload)
        if not identity.tenant_id:
            return _unauthorized("登录凭证缺少租户信息，请重新登录")
    except jwt.ExpiredSignatureError:
        return _unauthorized("登录已过期，请重新登录")
    except jwt.InvalidTokenError:
        return _unauthorized("认证信息无效，请重新登录")

    request.state.identity = identity
    ctx_token = set_identity(identity)
    try:
        return await call_next(request)
    finally:
        reset_identity(ctx_token)
