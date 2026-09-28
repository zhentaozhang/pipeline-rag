"""管理员认证 API — /admin/auth/*  +  /manage/** 全局中间件"""

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

import jwt
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas.admin_auth_schema import LoginRequest, TokenResponse
from app.api.schemas.response import ApiEnvelope, ApiResponse
from app.common.exceptions import AuthException, PipelineRAGFrameException
from app.common.password import verify_password
from app.config import get_settings
from app.db.session import get_db

router: APIRouter = APIRouter()
settings = get_settings()

bearer_scheme = HTTPBearer()

JWT_DENYLIST_PREFIX = "pipeline_rag:jwt_denylist:"

if TYPE_CHECKING:
    from app.common.tenant import Identity


def _signing_key() -> str:
    """取 JWT 签名密钥；未配置时 fail-closed。

    `JWT secret_key` 的默认值已改为空串（见 app/config/security.py）。空密钥下
    HS256 等价于"无签名"——任何人都能自己签一个 platform_admin 令牌，因此这里
    必须拒绝，而不是静默用一个空 key 继续跑。
    """
    key = settings.jwt.secret_key
    if not key or not key.strip():
        raise AuthException("JWT 签名密钥未配置，管理端登录不可用（请设置 JWT_SECRET_KEY）")
    return key


def create_access_token(
    username: str,
    *,
    tenant_id: str | None = None,
    user_id: str | None = None,
    role: str = "platform_admin",
    token_type: str = "admin",
    audience: str | None = None,
    display_name: str | None = None,
) -> str:
    """签发 JWT。

    管理端与聊天端共用签名密钥，但通过 typ/aud 区分用途，防止两种 token 互相冒用。
    tenant_id 使用租户编码（与 conversation/document 表的 tenant_id 一致）。
    """
    now = datetime.now(UTC)
    expire = now + timedelta(minutes=settings.jwt.expire_minutes)
    payload = {
        "sub": username,
        "uid": user_id or username,
        "tid": tenant_id,
        "role": role,
        "name": display_name,
        "typ": token_type,
        "aud": audience or settings.jwt.admin_audience,
        "exp": expire,
        "iat": now,
        "jti": uuid.uuid4().hex,
    }
    return jwt.encode(payload, _signing_key(), algorithm=settings.jwt.algorithm)


def decode_access_token(
    token: str,
    *,
    audience: str | None = None,
    token_type: str | None = None,
    require_type: bool = False,
    require_audience: bool = False,
) -> dict:
    """校验并解析 JWT。

    兼容升级前签发的历史 token：它们没有 typ/aud，默认按管理端 token 处理。
    聊天端校验必须传 require_type=True，历史管理 token 不会被聊天接口接受。
    """
    payload = jwt.decode(
        token,
        _signing_key(),
        algorithms=[settings.jwt.algorithm],
        options={"verify_aud": False},
    )
    actual_type = payload.get("typ")
    if token_type is not None:
        if require_type and actual_type != token_type:
            raise jwt.InvalidTokenError("unexpected token type")
        if actual_type is not None and actual_type != token_type:
            raise jwt.InvalidTokenError("unexpected token type")

    actual_aud = payload.get("aud")
    if audience is not None:
        if require_audience and actual_aud != audience:
            raise jwt.InvalidTokenError("unexpected token audience")
        if actual_aud is not None and actual_aud != audience:
            raise jwt.InvalidTokenError("unexpected token audience")
    return payload


def identity_from_payload(payload: dict) -> "Identity":
    """把 JWT payload 转为请求身份。"""
    from app.common.tenant import PLATFORM_ADMIN, SYSTEM_IDENTITY, Identity

    token_type = payload.get("typ")
    if token_type == "chat":
        return Identity(
            tenant_id=str(payload.get("tid") or ""),
            user_id=str(payload.get("uid") or payload.get("sub") or ""),
            role=str(payload.get("role") or "end_user"),
            display_name=str(payload.get("name") or "") or None,
            source="jwt",
            authenticated=True,
        )
    return (
        Identity(
            tenant_id=str(payload.get("tid") or ""),
            user_id=str(payload.get("sub") or ""),
            role=str(payload.get("role") or PLATFORM_ADMIN),
            source="jwt-admin",
            authenticated=True,
        )
        if payload.get("sub")
        else SYSTEM_IDENTITY
    )


async def _get_safe_redis():
    try:
        from app.infra.redis_lease import get_redis

        return get_redis()
    except Exception:  # Redis 不可用时返回 None，鉴权由调用方降级处理
        return None


async def is_token_revoked(jti: str | None) -> bool:
    """检查 Token 是否已在分布式黑名单中"""
    if not jti:
        return False
    try:
        r = await _get_safe_redis()
        if r is None:
            if getattr(settings.jwt, "deny_on_redis_error", False):
                import structlog as _slog

                _slog.get_logger(__name__).error(
                    "redis unavailable, fail-closed token revocation check", jti=jti
                )
                return True
            return False
        exists = await r.exists(f"{JWT_DENYLIST_PREFIX}{jti}")
        return bool(exists)
    except Exception as e:  # Redis 不可用时按无黑名单处理，仍走 JWT 本体校验
        import structlog as _slog

        _slog.get_logger(__name__).error(
            "failed to check token revocation in redis", error=str(e), jti=jti
        )
        return bool(getattr(settings.jwt, "deny_on_redis_error", False))


async def revoke_token(token: str) -> None:
    """将 Token 加入 Redis 黑名单，自动设置与 Token 剩余生存期相同的 TTL"""
    try:
        r = await _get_safe_redis()
        if r is None:
            return

        payload = jwt.decode(
            token,
            _signing_key(),
            algorithms=[settings.jwt.algorithm],
            options={"verify_exp": False},
        )
        jti = payload.get("jti")
        if not jti:
            import hashlib

            jti = hashlib.md5(token.encode()).hexdigest()

        exp = payload.get("exp")
        now = datetime.now(UTC).timestamp()
        ttl = max(1, int(exp - now)) if exp else settings.jwt.expire_minutes * 60
        await r.setex(f"{JWT_DENYLIST_PREFIX}{jti}", ttl, "1")
    except Exception as e:  # 吊销失败不影响登录响应，令牌到期自然失效
        import structlog as _slog

        _slog.get_logger(__name__).warning("failed to revoke token in redis", error=str(e))


async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
    # 注解必须是 `Request` 本体（不能用 `Request | None`），否则 FastAPI 不再把
    # 它当请求对象注入、转而当成查询参数，路由注册时直接报 FastAPIError。
    # 默认值用 cast 而不是 `# type: ignore[assignment]`：类型上仍是 Request，
    # 运行期是 None —— 单测直调时不必构造完整 ASGI scope。
    request: Request = cast("Request", None),
) -> str:
    """JWT 认证依赖，返回当前用户名（第三轮 #8：通过即记录管理操作审计）"""
    token = credentials.credentials
    try:
        payload = decode_access_token(
            token,
            audience=settings.jwt.admin_audience,
            token_type="admin",
        )
        username: str = payload.get("sub", "")
        if not username:
            raise AuthException("后台登录无效，请重新登录")

        jti = payload.get("jti")
        if not jti:
            import hashlib

            jti = hashlib.md5(token.encode()).hexdigest()

        if await is_token_revoked(jti):
            raise AuthException("用户已登出，请重新登录")

        _record_audit(username, request)
        return username
    except jwt.ExpiredSignatureError as e:
        raise AuthException("后台登录已过期，请重新登录") from e
    except jwt.InvalidTokenError as e:
        raise AuthException("后台登录无效，请重新登录") from e


def _record_audit(username: str, request) -> None:
    """管理操作审计（第三轮 #8）：操作者/方法/路径/来源 → 结构化日志，可检索与合规追溯"""
    import structlog as _slog

    _slog.get_logger(__name__).info(
        "admin operation audit",
        operator=username,
        event_name="manage_request",
        method=getattr(request, "method", ""),
        path=getattr(request, "url", None) and getattr(request.url, "path", ""),
        client=getattr(request, "client", None) and getattr(request.client, "host", ""),
    )


@router.post(
    "/login",
    summary="管理员登录",
    description="使用用户名和密码登录，返回 JWT Token。Token 有效期由 JWT_EXPIRE_MINUTES 配置控制。",
    response_model=ApiEnvelope[Any],
)
async def login(request: LoginRequest, db: AsyncSession = Depends(get_db)) -> dict:
    """POST /admin/auth/login"""
    from app.manage.service.admin_auth_service import get_admin_user

    user = await get_admin_user(db, request.username)

    pw_valid = False
    if user and getattr(user, "password", None):
        # 校验失败（哈希格式非法 / 超长口令）由 verify_password 收敛成 False；
        # 历史上这里 catch 住 ValueError 再打 warning，但 bcrypt 5.0 起超长口令
        # 抛的正是 ValueError，打日志会把"口令错了"和"哈希坏了"混成一件事。
        pw_valid = verify_password(request.password, user.password)

    if not user or not pw_valid:
        # 返回 HTTP 200 + ApiResponse body
        raise PipelineRAGFrameException(401, "账号或密码不正确")

    if not getattr(user, "is_active", True):
        raise PipelineRAGFrameException(403, "账户已被禁用")

    role = getattr(user, "role", None) or "platform_admin"
    tenant_id = getattr(user, "tenant_id", None)
    token = create_access_token(
        user.username,
        tenant_id=tenant_id,
        user_id=str(getattr(user, "id", "") or user.username),
        role=role,
        token_type="admin",
    )
    return ApiResponse.ok(
        data=TokenResponse(
            username=user.username,
            token=token,
            tokenExpireMinutes=settings.jwt.expire_minutes,
            tenantId=tenant_id,
            role=role,
        ).model_dump()
    )


@router.post(
    "/logout",
    summary="管理员登出",
    description="注销当前 JWT Token，并加入分布式黑名单，防止多实例或并发重用。",
    response_model=ApiEnvelope[Any],
)
async def logout(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(HTTPBearer(auto_error=False)),
) -> dict:
    """POST /admin/auth/logout（加入 Redis 黑名单）"""
    token = None
    if credentials:
        token = credentials.credentials
    elif request:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header.removeprefix("Bearer ")

    if token:
        await revoke_token(token)

    return ApiResponse.ok(message="登出成功")


@router.get(
    "/me",
    summary="当前用户信息",
    description="获取当前已登录管理员用户信息。需在请求头中携带有效的 Bearer Token。",
    response_model=ApiEnvelope[Any],
)
async def get_me(current_user: str = Depends(get_current_user)) -> dict:
    """GET /admin/auth/me — 获取当前用户信息"""
    return ApiResponse.ok(data={"username": current_user})


# ── 全局中间件（自动拦截 /manage/**）────────────────────────────────────────

MANAGE_PREFIX = "/manage/"


async def auth_middleware_for_manage(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """FastAPI 中间件：自动拦截 /manage/** 请求，无需每个路由重复声明 Depends"""
    if request.url.path.startswith(MANAGE_PREFIX) and request.method not in ("OPTIONS", "HEAD"):
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return JSONResponse(
                status_code=401, content=ApiResponse.fail("缺失或无效的 Authorization header", 401)
            )
        token = auth_header.removeprefix("Bearer ")
        try:
            payload = decode_access_token(
                token,
                audience=settings.jwt.admin_audience,
                token_type="admin",
            )
            username = payload.get("sub", "")
            if not username:
                return JSONResponse(
                    status_code=401, content=ApiResponse.fail("后台登录无效，请重新登录", 401)
                )

            jti = payload.get("jti")
            if not jti:
                import hashlib

                jti = hashlib.md5(token.encode()).hexdigest()

            if await is_token_revoked(jti):
                return JSONResponse(
                    status_code=401, content=ApiResponse.fail("用户已登出，请重新登录", 401)
                )

            request.state.current_user = username
            request.state.identity = identity_from_payload(payload)
        except jwt.ExpiredSignatureError:  # 匿名访问不写身份，交给端点自己的鉴权依赖拦截
            return JSONResponse(
                status_code=401, content=ApiResponse.fail("后台登录已过期，请重新登录", 401)
            )
        except jwt.InvalidTokenError:  # JWT 校验失败统一返回 401，异常内容不外泄
            return JSONResponse(
                status_code=401, content=ApiResponse.fail("后台登录无效，请重新登录", 401)
            )
    response = await call_next(request)
    return response


# ── 聊天 API 认证中间件 ──────────────────────────────────────────────────────

CHAT_PREFIX = "/api/chat"


async def chat_auth_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """FastAPI 中间件：APP_API_KEY 非空时拦截 /api/chat/** 请求。

    多租户开启后由 identity_middleware 负责 JWT 校验，这里直接放行，
    否则用户 JWT 会被静态 API Key 比较误杀。
    """
    if settings.security.multi_tenant_enabled:
        return await call_next(request)
    api_key = getattr(settings.app, "api_key", "")
    if not api_key:
        return await call_next(request)

    if request.url.path.startswith(CHAT_PREFIX) and request.method not in ("OPTIONS", "HEAD"):
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer ") or auth_header.removeprefix("Bearer ") != api_key:
            return JSONResponse(
                status_code=401,
                content=ApiResponse.fail("缺失或无效的 API Key", 401),
            )
    return await call_next(request)


# ── 预览模式中间件 ──────────────────────────────────────────────────────────

PREVIEW_BLOCKED_PATHS = frozenset(
    {
        "/api/chat/stream",
        "/api/chat/session/stop",
        "/api/chat/session/reset",
        "/api/chat/session/summary/rebuild",
        "/manage/document/upload",
        "/manage/document/upload/archive",
        "/manage/document/upload/batch",
        "/manage/document/delete",
        "/manage/document/retry",
        "/manage/document/cache/purge",
        "/manage/document/strategy/confirm",
        "/manage/document/index/build",
        "/manage/graph/blacklist",
        "/manage/knowledge/scope/save",
        "/manage/knowledge/scope/delete",
        "/manage/knowledge/scope/topic/bind",
        "/manage/knowledge/topic/save",
        "/manage/knowledge/topic/delete",
        "/manage/knowledge/document/profile/regenerate",
        "/manage/knowledge/document/profile/batch/regenerate",
        "/manage/knowledge/topic/document/save",
        "/manage/knowledge/topic/document/remove",
        "/manage/evaluation/dataset/run",
        "/manage/evaluation/dataset/experiment",
        "/manage/evaluation/dataset/delete",
    }
)


async def preview_mode_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """FastAPI 中间件：线上只读展示模式，拦截写操作"""
    preview_settings = getattr(settings, "preview", None)
    if not preview_settings or not preview_settings.enabled:
        return await call_next(request)

    if request.method == "OPTIONS":
        return await call_next(request)

    from urllib.parse import unquote

    path = unquote(request.url.path)
    # 规范化路径：移除重复斜杠和相对路径段，防止 /manage//upload 或 /manage/./upload 绕过
    normalized = "/" + "/".join(seg for seg in path.split("/") if seg not in ("", "."))
    if normalized not in PREVIEW_BLOCKED_PATHS:
        return await call_next(request)

    message = preview_settings.message
    if path == "/api/chat/stream":
        import json

        from fastapi.responses import Response

        sse_error = f"data: {json.dumps({'error': message})}\n\n"
        return Response(
            content=sse_error,
            status_code=200,
            media_type="text/event-stream;charset=UTF-8",
        )
    return JSONResponse(
        status_code=200,
        content=ApiResponse.fail(message),
    )
