"""会话访问控制。

所有会话级接口（读写、停止、记忆、反馈）都必须经过这里，禁止各自实现
"传了 user_id 才校验"的宽松逻辑。
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.exceptions import PipelineRAGFrameException
from app.common.tenant import Identity, tenant_isolation_enabled
from app.config import get_settings
from app.db.models.conversation import ConversationSession

settings = get_settings()


def _not_found() -> PipelineRAGFrameException:
    # 统一"不存在/无权限"，避免通过错误信息枚举会话
    return PipelineRAGFrameException(404, "会话不存在或无权访问")


def _is_owned(session: ConversationSession, identity: Identity) -> bool:
    if (session.tenant_id or "default") != identity.tenant_id:
        return False
    owner = (session.user_id or "").strip()
    if not owner:
        # 历史无主会话：默认只允许平台管理员访问，终端用户不可见
        return bool(
            identity.is_platform_admin
            and settings.security.legacy_unowned_sessions_visible_to_platform_admin
        )
    return owner == identity.user_id


async def _load_session(db: AsyncSession, conversation_id: str) -> ConversationSession | None:
    return (
        await db.execute(
            select(ConversationSession).where(
                ConversationSession.conversation_id == conversation_id
            )
        )
    ).scalar_one_or_none()


async def get_owned_session(
    db: AsyncSession, conversation_id: str, identity: Identity
) -> ConversationSession | None:
    """返回当前身份可访问的会话；无权/不存在统一返回 None。"""
    if db is None or not isinstance(identity, Identity):
        return None
    session = await _load_session(db, conversation_id)
    if session is None:
        return None
    if not tenant_isolation_enabled():
        return session
    return session if _is_owned(session, identity) else None


async def assert_stream_session_access(conversation_id: str, identity: Identity) -> None:
    """流式入口的提前校验：已存在的会话必须属于当前身份；新会话放行。

    必须在重放 Redis SSE 缓冲之前调用，否则知道 conversationId 的人可以在
    service 层的归属校验之前读到别人的事件。
    """
    if not tenant_isolation_enabled() or not isinstance(identity, Identity):
        return
    from app.db.session import get_session_factory

    factory = get_session_factory()
    if factory is None:
        raise PipelineRAGFrameException(503, "会话存储未初始化，请稍后重试")
    async with factory() as db:
        session = await _load_session(db, conversation_id)
        if session is not None and not _is_owned(session, identity):
            raise _not_found()


async def require_owned_session(
    db: AsyncSession, conversation_id: str, identity: Identity
) -> ConversationSession:
    session = await get_owned_session(db, conversation_id, identity)
    if session is None:
        raise _not_found()
    return session


async def assert_session_access(db: AsyncSession, conversation_id: str, identity: Identity) -> None:
    """未开启多租户时保持历史行为（不做额外存在性校验）；开启后严格校验。"""
    if not tenant_isolation_enabled() or db is None or not isinstance(identity, Identity):
        return
    await require_owned_session(db, conversation_id, identity)
