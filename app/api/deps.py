"""FastAPI 身份依赖。"""

from __future__ import annotations

from fastapi import Request

from app.common.exceptions import AuthException
from app.common.tenant import SYSTEM_IDENTITY, Identity
from app.config import get_settings

settings = get_settings()


async def get_identity(request: Request) -> Identity:
    """返回当前请求身份。

    - 多租户开关关闭：返回系统身份，保持单租户部署的原有行为。
    - 开关开启：中间件必须已经写入身份；缺失一律 401，绝不回退到 default。
    """
    identity: Identity | None = getattr(request.state, "identity", None)
    if identity is not None:
        return identity
    if not settings.security.multi_tenant_enabled:
        return SYSTEM_IDENTITY
    raise AuthException("未认证或登录已过期，请重新登录")


async def get_authenticated_identity(request: Request) -> Identity:
    identity = await get_identity(request)
    if not identity.authenticated:
        raise AuthException("未认证或登录已过期，请重新登录")
    return identity
