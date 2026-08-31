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


async def get_owned_session(
    db: AsyncSession, conversation_id: str, identity: Identity
) -> ConversationSession | None:
    """返回当前身份可访问的会话；无权/不存在统一返回 None。"""
    session = (
        await db.execute(
            select(ConversationSession).where(
                ConversationSession.conversation_id == conversation_id
            )
        )
    ).scalar_one_or_none()
    if session is None:
        return None

    if not tenant_isolation_enabled():
        return session

    if (session.tenant_id or "default") != identity.tenant_id:
        return None

    owner = (session.user_id or "").strip()
    if not owner:
        # 历史无主会话：默认只允许平台管理员访问，终端用户不可见
        if (
            identity.is_platform_admin
            and settings.security.legacy_unowned_sessions_visible_to_platform_admin
        ):
            return session
        return None

    if owner != identity.user_id:
        return None
    return session


async def require_owned_session(
    db: AsyncSession, conversation_id: str, identity: Identity
) -> ConversationSession:
    session = await get_owned_session(db, conversation_id, identity)
    if session is None:
        raise _not_found()
    return session


async def assert_session_access(db: AsyncSession, conversation_id: str, identity: Identity) -> None:
    """未开启多租户时保持历史行为（不做额外存在性校验）；开启后严格校验。"""
    if not tenant_isolation_enabled():
        return
    await require_owned_session(db, conversation_id, identity)
