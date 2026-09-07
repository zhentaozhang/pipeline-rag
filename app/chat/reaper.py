"""僵尸轮次回收器：把「RUNNING 且创建时间早于阈值」的轮次判定为 FAILED。

阈值 MEMORY_STUCK_TURN_TIMEOUT_MINUTES 默认 30 分钟；缘由见
docs/engineering-notes.md「app/chat/reaper.py」。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.enums import ChatTurnStatus

logger = structlog.get_logger(__name__)

_REAP_ERROR_MESSAGE = "turn reaped: no finalize within timeout"


async def reap_stuck_turns(
    db: AsyncSession,
    *,
    older_than_minutes: int = 30,
    now: datetime | None = None,
) -> int:
    """把超时仍处于 RUNNING 的轮次标记为 FAILED，返回被回收的行数。

    只做状态收敛，不删除任何数据：用户仍能看到问题与已产出的部分答案。
    """
    from app.db.models.conversation import ConversationExchange

    reference = now or datetime.now(UTC).replace(tzinfo=None)
    cutoff = reference - timedelta(minutes=max(older_than_minutes, 1))

    result = await db.execute(
        update(ConversationExchange)
        .where(
            ConversationExchange.turn_status == ChatTurnStatus.RUNNING,
            ConversationExchange.created_at < cutoff,
        )
        .values(turn_status=ChatTurnStatus.FAILED, error_message=_REAP_ERROR_MESSAGE)
    )
    await db.commit()

    # update() 的执行结果是 CursorResult，但 AsyncSession.execute 标注为 Result，用 getattr 取 rowcount
    reaped = int(getattr(result, "rowcount", 0) or 0)
    if reaped:
        logger.warning(
            "stuck turns reaped",
            reaped=reaped,
            older_than_minutes=older_than_minutes,
            cutoff=cutoff.isoformat(),
        )
    return reaped
