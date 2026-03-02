"""会话/轮次仓储。

存在的理由：`app/api/chat_session_exchange.py` 与 `app/api/chat_session_gap.py` 原本在
端点函数体内 `from app.db.models.conversation import ConversationExchange` 然后直接
`select(Model)`，这既破了 pyproject 里 `app.db.models` 的 banned-api 约定（API 层不直连
ORM），也让端点测试必须构造真实 session。把查询收到这里之后，端点只依赖仓储的方法签名。
"""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.conversation import ConversationExchange, ConversationSession


class ConversationRepository:
    @staticmethod
    async def get_exchange(
        db: AsyncSession, exchange_id: int, conversation_id: str
    ) -> ConversationExchange | None:
        """按 (轮次 id, 会话 id) 取轮次；两个条件同时校验，避免跨会话读取"""
        stmt = select(ConversationExchange).where(
            ConversationExchange.id == exchange_id,
            ConversationExchange.conversation_id == conversation_id,
        )
        return (await db.execute(stmt)).scalar_one_or_none()

    @staticmethod
    async def get_owned_conversation_ids(db: AsyncSession, tenant_id: str, user_id: str):
        """租户 + 用户双重过滤后的会话 id 子查询，用于给聚合查询加可见性约束"""
        return select(ConversationSession.conversation_id).where(
            ConversationSession.tenant_id == tenant_id,
            ConversationSession.user_id == user_id,
        )

    @staticmethod
    async def count_sessions(db: AsyncSession, tenant_id: str | None = None) -> int:
        stmt = select(func.count()).select_from(ConversationSession)
        if tenant_id:
            stmt = stmt.where(ConversationSession.tenant_id == tenant_id)
        return (await db.scalar(stmt)) or 0
