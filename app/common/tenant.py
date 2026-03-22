"""租户/用户上下文。

身份只允许由服务端签发的 JWT 解析得到。深层的工具调用（如 Agent 的 rag_search）
无法直接拿到请求对象，因此这里用 contextvars 传递；入口在请求/流式生成开始时
显式建立上下文，结束后必须重置。
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass

DEFAULT_TENANT = "default"
SYSTEM_USER = "system"
PLATFORM_ADMIN = "platform_admin"


@dataclass(frozen=True, slots=True)
class Identity:
    """一次请求的身份快照。"""

    tenant_id: str = DEFAULT_TENANT
    user_id: str = SYSTEM_USER
    role: str = PLATFORM_ADMIN
    display_name: str | None = None
    source: str = "system"
    authenticated: bool = False

    @property
    def is_platform_admin(self) -> bool:
        return self.role == PLATFORM_ADMIN


SYSTEM_IDENTITY = Identity()


_identity_ctx: ContextVar[Identity | None] = ContextVar("pipeline_rag_identity", default=None)


def get_current_identity() -> Identity:
    """返回当前上下文身份；未建立上下文时返回系统身份（仅用于兼容单租户模式）。"""
    return _identity_ctx.get() or SYSTEM_IDENTITY


@contextmanager
def identity_scope(identity: Identity):
    """在代码块内绑定身份，退出时恢复原值。"""
    token = _identity_ctx.set(identity)
    try:
        yield identity
    finally:
        _identity_ctx.reset(token)


def reset_identity(token: Token[Identity | None]) -> None:
    _identity_ctx.reset(token)


def set_identity(identity: Identity) -> Token[Identity | None]:
    return _identity_ctx.set(identity)


set_current_identity = set_identity


def tenant_isolation_enabled() -> bool:
    from app.config import get_settings

    return bool(get_settings().security.multi_tenant_enabled)
