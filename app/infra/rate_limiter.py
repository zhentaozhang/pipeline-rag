"""Redis 滑动窗口限流器 + FastAPI ASGI 中间件。

基于 Lua 脚本原子执行 ZREMRANGEBYSCORE → ZCARD → ZADD + PEXPIRE；客户端识别顺序为
JWT user → API Key hash → IP。"""

import hashlib
import time
from collections.abc import Awaitable, Callable

import structlog
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.config import get_settings
from app.infra.metrics import RATE_LIMIT_HITS_TOTAL
from app.infra.redis_lease import get_redis, is_redis_ready

logger = structlog.get_logger(__name__)

RATE_LIMIT_KEY_PREFIX = "pipeline_rag:ratelimit"

_SLIDING_WINDOW_SCRIPT = """
redis.replicate_commands()
local key = KEYS[1]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local cutoff = now - window
redis.call('ZREMRANGEBYSCORE', key, 0, cutoff)
local count = redis.call('ZCARD', key)
if count >= limit then
    return {0, 0}
end
local seq = redis.call('INCR', key .. ':seq')
local member = tostring(now) .. ':' .. tostring(seq)
redis.call('ZADD', key, now, member)
redis.call('PEXPIRE', key, window * 1000 + 1000)
redis.call('PEXPIRE', key .. ':seq', window * 1000 + 1000)
return {1, limit - count - 1}
"""


def _identity_from_jwt(auth: str) -> str | None:
    """尝试从 Bearer token 解析出限流身份；失败返回 None（降级到下一维度）。

    只吞"解析失败"（签名不对 / 过期 / 不是本系统签的 token）——这些是正常的
    未认证请求，应当降级到 API Key/IP 维度。密钥未配置则不再静默：
    `_signing_key` 语义在这里等价于"没有可校验的密钥"，此时也无从识别用户，
    降级是正确行为，但打一条 debug 便于排查"为什么所有请求都按 IP 限流"。
    """
    if not auth.startswith("Bearer "):
        return None
    try:
        import jwt

        settings = get_settings()
        if not settings.jwt.secret_key.strip():
            logger.debug("rate_limit.identity: jwt secret unset, falling back to ip")
            return None
        payload = jwt.decode(
            auth.removeprefix("Bearer "),
            settings.jwt.secret_key,
            algorithms=[settings.jwt.algorithm],
        )
    except Exception as exc:
        logger.debug("rate_limit.identity: jwt decode failed, falling back", error=str(exc))
        return None
    username = payload.get("sub", "")
    if not username:
        return None
    tenant = payload.get("tid")
    # 管理端历史 token 没有 tid，保持原限流键；聊天 token 按租户隔离
    return f"user:{tenant}:{username}" if tenant else f"user:{username}"


def _client_identity(request: Request) -> str:
    """多维度客户端识别：JWT → API Key → IP"""
    identity = _identity_from_jwt(request.headers.get("Authorization", ""))
    if identity is not None:
        return identity

    api_key = request.headers.get("X-API-Key", "")
    if api_key:
        # sha256 而非 md5：md5 在 FIPS 模式下不可用，且同长度下抗碰撞更强。
        # 这里只需要"稳定且不可反查"的短键，sha256 前 32 hex 足够。
        return f"apikey:{hashlib.sha256(api_key.encode()).hexdigest()[:32]}"

    forwarded = request.headers.get("X-Forwarded-For")
    ip = "unknown"
    if forwarded and get_settings().rate_limit.trust_proxy_count > 0:
        # 仅信任配置层数的反代：从右侧数第 trust_proxy_count+1 个地址为真实客户端
        ips = [p.strip() for p in forwarded.split(",")]
        idx = len(ips) - get_settings().rate_limit.trust_proxy_count - 1
        ip = ips[idx] if idx >= 0 and ips[idx] else forwarded.split(",")[0].strip()
    elif request.client:
        ip = request.client.host

    device_id = (
        request.headers.get("X-Device-Id")
        or request.headers.get("X-Visitor-Id")
        or request.headers.get("X-Client-Fingerprint")
        or ""
    ).strip()
    if device_id:
        import re

        clean_device = re.sub(r"[^a-zA-Z0-9_\-]", "", device_id)[:64]
        if clean_device:
            return f"{ip}:dev:{clean_device}"

    return ip


FAIL_OPEN_ON_REDIS_ERROR = True


async def check_rate_limit(key: str, limit: int, window_seconds: int) -> tuple[bool, int, int]:
    """Redis 滑动窗口限流检查，返回 (allowed, remaining, window_end)。

    Redis 抛错时按 FAIL_OPEN_ON_REDIS_ERROR 处理（默认 fail-open）并计入
    RATE_LIMIT_HITS_TOTAL{group="__redis_error__"}；历史坑见
    docs/engineering-notes.md「app/infra/rate_limiter.py」。
    """
    if not is_redis_ready():
        return True, limit, int(time.time() + window_seconds)
    now = time.time()
    try:
        client = get_redis()
        result = await client.eval(_SLIDING_WINDOW_SCRIPT, 1, key, now, window_seconds, limit)
    except Exception as exc:
        RATE_LIMIT_HITS_TOTAL.labels(group="__redis_error__").inc()
        logger.error("rate_limit.backend_error", error=str(exc), fail_open=FAIL_OPEN_ON_REDIS_ERROR)
        if FAIL_OPEN_ON_REDIS_ERROR:
            return True, limit, int(time.time() + window_seconds)
        return False, 0, int(time.time() + window_seconds)
    allowed = bool(result[0])
    remaining = int(result[1])
    window_end = int(now + window_seconds)
    return allowed, remaining, window_end


def _route_group(path: str) -> str | None:
    if path.startswith("/api/chat/"):
        return "chat"
    if path.startswith("/admin/auth/") or path.startswith("/api/auth/"):
        return "auth"
    if path.startswith("/manage/"):
        return "manage"
    return None


async def rate_limit_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    settings = get_settings()
    if not settings.rate_limit.enabled:
        return await call_next(request)

    group = _route_group(request.url.path)
    if group is None:
        return await call_next(request)

    limit = getattr(settings.rate_limit, f"{group}_calls", None)
    window = getattr(settings.rate_limit, f"{group}_window_seconds", None)
    if limit is None or window is None:
        return await call_next(request)

    identity = _client_identity(request)
    key = f"{RATE_LIMIT_KEY_PREFIX}:{group}:{identity}"

    allowed, remaining, reset_at = await check_rate_limit(key, limit, window)
    if not allowed:
        RATE_LIMIT_HITS_TOTAL.labels(group=group).inc()
        logger.warning("rate_limit_exceeded", group=group, identity=identity, limit=limit)
        retry_after = max(1, reset_at - int(time.time()))
        return JSONResponse(
            status_code=429,
            content={"code": 429, "message": "请求过于频繁，请稍后再试", "data": None},
            headers={"Retry-After": str(retry_after)},
        )

    response = await call_next(request)
    response.headers["X-RateLimit-Limit"] = str(limit)
    response.headers["X-RateLimit-Remaining"] = str(remaining)
    response.headers["X-RateLimit-Reset"] = str(reset_at)
    return response
