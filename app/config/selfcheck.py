"""启动自检：把「配错了要跑挂才发现」的配置在启动时就判掉。

结论分 fatal（组合必然让功能不可用）与 warning（违背设计耦合但还能跑）两类，判据见
docs/engineering-notes.md「app/config/selfcheck.py」。"""

from __future__ import annotations

import re
from dataclasses import dataclass

import structlog

logger = structlog.get_logger(__name__)

# SSE 断线续传缓冲 TTL（app/api/chat_stream.py 的 _BUFFER_TTL_S=180）：
# 僵尸轮次阈值低于它，会把"客户端刚断线、正在续传"的轮次误判成卡死。
_SSE_BUFFER_TTL_SECONDS = 180

_ES_INDEX_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_\-.]*$")


class SettingsSelfCheckError(RuntimeError):
    """启动自检发现致命配置组合。"""


@dataclass(frozen=True)
class CheckResult:
    fatal: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    def raise_if_fatal(self) -> None:
        if self.fatal:
            raise SettingsSelfCheckError("配置自检未通过：" + "；".join(self.fatal))


def _check_es_index_name(env_name: str, value: str) -> str | None:
    if not value:
        return f"{env_name} 为空（ES 索引名不能为空；留空应回落到 es.index_prefix 派生）"
    if len(value) > 255:
        return f"{env_name} 过长（{len(value)} > 255 字符）"
    if not _ES_INDEX_NAME_RE.match(value):
        # ES 硬性要求：小写、不能以 _ - 开头、不能含空格与特殊字符
        return (
            f"{env_name}={value!r} 不是合法的 ES 索引名（必须小写、不能以 _ 或 - 开头、不能含空格）"
        )
    return None


# ── 安全默认值（T19-1）────────────────────────────────────────────────────────
# 背景：security.py 的默认 JWT secret / admin 口令只做 warnings.warn，且仅在
# "精确等于哨兵值"时告警；`.env.example` 里的 change-me-jwt-secret-key 与代码哨兵
# 不同，连 warning 都不触发。而 app/main.py 启动时就用该口令创建 admin 账号。
# 于是"照抄 .env.example 上线"会成为一条静默路径：能启动、能用、全网可登。
#
# 这里把判定前移到启动自检：生产环境用占位凭据 → fatal（起不来）；非生产 → 告警。
_MIN_SECRET_LENGTH = 32

_INSECURE_SECRET_MARKERS = (
    "change-me",
    "change_me",
    "changeme",
    "changeit",
    "replace-me",
    "replace_me",
    "your-secret",
    "your_secret",
    "your-key",
    "your_key",
    "placeholder",
    "example",
    "default",
    "pipeline-rag-admin-token-secret",
)

_INSECURE_PASSWORDS = frozenset(
    {
        "admin",
        "admin123",
        "admin123456",
        "password",
        "passwd",
        "123456",
        "12345678",
        "changeme",
        "change-me",
        "p@ssw0rd",
    }
)


def _looks_placeholder_secret(value: str) -> bool:
    lowered = (value or "").strip().lower()
    if not lowered:
        return True
    return any(marker in lowered for marker in _INSECURE_SECRET_MARKERS)


def _check_security_defaults(settings: object, fatal: list[str], warnings: list[str]) -> None:
    """生产环境禁止沿用占位凭据；非生产环境降级为告警。

    只在配置分组存在时检查：既有自检用例（构造 chunk/es/redis/... 的 SimpleNamespace）
    不应因为缺少 app/jwt/llm 而新增结论。
    """
    app_cfg = getattr(settings, "app", None)
    jwt = getattr(settings, "jwt", None)
    llm = getattr(settings, "llm", None)
    if app_cfg is None and jwt is None and llm is None:
        return

    is_production = str(getattr(app_cfg, "env", "development") or "development").lower() == (
        "production"
    )
    bucket = fatal if is_production else warnings

    if jwt is not None:
        secret = str(getattr(jwt, "secret_key", "") or "")
        if not secret.strip():
            bucket.append(
                "JWT_SECRET_KEY 为空：HS256 空密钥等价于无签名（任何人都能伪造 "
                "platform_admin 令牌），管理端登录会被拒绝"
            )
        elif _looks_placeholder_secret(secret):
            bucket.append(
                "JWT_SECRET_KEY 仍是默认/占位值（照抄 .env.example 即可被伪造任意用户令牌），"
                "请设置 32 字符以上的随机值"
            )
        elif len(secret.strip()) < _MIN_SECRET_LENGTH:
            bucket.append(
                f"JWT_SECRET_KEY 长度不足（{len(secret.strip())} < {_MIN_SECRET_LENGTH}），"
                "HS256 短密钥可被离线暴力破解"
            )

        password = str(getattr(jwt, "admin_password", "") or "")
        if not password.strip():
            bucket.append(
                "JWT_ADMIN_PASSWORD 为空：启动时不会自动创建 admin 账号，"
                "首次部署需显式配置口令（或用 scripts/create_app_user.py 建号）"
            )
        elif password.strip().lower() in _INSECURE_PASSWORDS:
            bucket.append(
                "JWT_ADMIN_PASSWORD 仍是默认口令（启动时会用它创建/沿用 admin 账号），"
                "请通过环境变量设置强口令"
            )

    if llm is not None and hasattr(llm, "api_key") and not str(llm.api_key or "").strip():
        bucket.append("LLM_API_KEY 为空：模型调用会在首个请求处以 401 失败，请在启动前配置")


def _check_tenant_mode(settings: object, warnings: list[str]) -> None:
    """生产环境把"单租户模式"的真实暴露面说到明面上（只告警，不判死）。

    关闭 ``SECURITY_MULTI_TENANT_ENABLED`` 后，``identity_middleware`` 直接放行，
    ``/api/chat/**`` 不再要求 JWT；``app/chat/access.py`` 的归属校验整体短路，
    任何拿到 conversationId 的调用方都能读写该会话（历史问答、引用、记忆、停止）。
    conversationId 是 uuid4 hex 不可枚举，因此这不是"能扫全网"，而是
    "泄露一个 id 就等于泄露一整段对话"，属于必须让运维知道、但由部署形态决定的事。
    """
    app_cfg = getattr(settings, "app", None)
    security = getattr(settings, "security", None)
    if security is None:
        return
    if str(getattr(app_cfg, "env", "development") or "development").lower() != "production":
        return

    isolation_on = bool(getattr(security, "multi_tenant_enabled", True))
    if not isolation_on:
        warnings.append(
            "SECURITY_MULTI_TENANT_ENABLED=false（生产）：/api/chat/** 不做身份认证，"
            "会话归属校验整体跳过；任何拿到 conversationId 的调用方都能读写该会话。"
            "内网单租户部署请确认网络边界，否则请开启多租户并签发 chat JWT"
        )
    if isolation_on and bool(
        getattr(security, "legacy_unowned_sessions_visible_to_platform_admin", False)
    ):
        warnings.append(
            "SECURITY_LEGACY_UNOWNED_SESSIONS_VISIBLE_TO_PLATFORM_ADMIN=true（生产）："
            "user_id 为空的历史会话对平台管理员开放，迁移完成前请确认无遗留无主会话"
        )


def check_settings(settings: object) -> CheckResult:
    """对启动期配置做一致性自检，返回 fatal / warnings 两类结论。"""
    fatal: list[str] = []
    warnings: list[str] = []

    chunk = getattr(settings, "chunk", None)
    if chunk is not None:
        max_chars = int(getattr(chunk, "recursive_max_chars", 0) or 0)
        overlap = int(getattr(chunk, "recursive_overlap_chars", 0) or 0)
        if max_chars <= 0:
            fatal.append("CHUNK_RECURSIVE_MAX_CHARS 必须为正数")
        if overlap >= max_chars > 0:
            fatal.append(
                "CHUNK_RECURSIVE_OVERLAP_CHARS 必须小于 CHUNK_RECURSIVE_MAX_CHARS"
                f"（当前 overlap={overlap} >= size={max_chars}，递归切分无法前进）"
            )
        sem_min = int(getattr(chunk, "semantic_min_chars", 0) or 0)
        sem_max = int(getattr(chunk, "semantic_max_chars", 0) or 0)
        if sem_min > sem_max:
            fatal.append(
                "CHUNK_SEMANTIC_MIN_CHARS 不能大于 CHUNK_SEMANTIC_MAX_CHARS"
                f"（当前 min={sem_min} > max={sem_max}）"
            )

    es = getattr(settings, "es", None)
    if es is not None:
        for env_name, attr in (
            ("ES_KEYWORD_INDEX_NAME", "keyword_index_name"),
            ("ES_NAVIGATION_INDEX_NAME", "navigation_index_name"),
            ("ES_ROUTE_INDEX_NAME", "route_index_name"),
        ):
            problem = _check_es_index_name(env_name, str(getattr(es, attr, "") or ""))
            if problem:
                fatal.append(problem)

    redis = getattr(settings, "redis", None)
    if redis is not None:
        ttl = int(getattr(redis, "lease_ttl_seconds", 0) or 0)
        renew = int(getattr(redis, "renew_interval_seconds", 0) or 0)
        if ttl <= 0:
            fatal.append("REDIS_LEASE_TTL_SECONDS 必须为正数")
        elif renew >= ttl:
            fatal.append(
                "REDIS_RENEW_INTERVAL_SECONDS 必须小于 REDIS_LEASE_TTL_SECONDS"
                f"（当前 renew={renew} >= ttl={ttl}，锁会在自己手里过期）"
            )

    memory = getattr(settings, "memory", None)
    if memory is not None:
        stuck_minutes = int(getattr(memory, "stuck_turn_timeout_minutes", 0) or 0)
        if stuck_minutes <= 0:
            fatal.append("MEMORY_STUCK_TURN_TIMEOUT_MINUTES 必须为正数")
        elif stuck_minutes * 60 <= _SSE_BUFFER_TTL_SECONDS:
            warnings.append(
                "MEMORY_STUCK_TURN_TIMEOUT_MINUTES 太小"
                f"（{stuck_minutes} 分钟 <= SSE 断线续传缓冲 {_SSE_BUFFER_TTL_SECONDS}s 秒），"
                "可能把正在续传的轮次误判为卡死"
            )

    rate_limit = getattr(settings, "rate_limit", None)
    if rate_limit is not None:
        for group in ("chat", "auth", "manage"):
            calls = int(getattr(rate_limit, f"{group}_calls", 0) or 0)
            window = int(getattr(rate_limit, f"{group}_window_seconds", 0) or 0)
            if calls <= 0 or window <= 0:
                warnings.append(
                    f"RATE_LIMIT_{group.upper()}_CALLS/WINDOW_SECONDS 非正数，该组限流实际不生效"
                    f"（calls={calls}, window={window}）"
                )

    _check_security_defaults(settings, fatal, warnings)
    _check_tenant_mode(settings, warnings)

    for item in fatal:
        logger.error("settings self-check failed", problem=item)
    for item in warnings:
        logger.warning("settings self-check warning", problem=item)

    return CheckResult(fatal=tuple(fatal), warnings=tuple(warnings))
